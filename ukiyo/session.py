"""The GPU session: one rental, reused across runs, always stopped.

IDLE -> RENTING -> PROVISIONING -> BOOTSTRAPPING -> READY <-> RUNNING -> STOPPING -> SETTLING -> IDLE

Three stops, all existing mechanisms: the server-side cap (budgetMinor), the
idle timer and shutdown hook here, and reconciliation on startup.
"""
import asyncio
import copy
import json
import os
import time
import uuid
from pathlib import Path

from . import creds, preflight, remote
from .api import ApiError, UkiyoApi

LIVE_RENTAL = ("PROVISIONING", "ACTIVE", "TERMINATING")
RUN_DONE = ("DONE", "FAILED", "CANCELLED")
REFUSED = (400, 402, 409, 422)          # answers that prove a rent request created nothing
RETRYING = "Ukiyo has not confirmed the rental yet. Still trying; the request is kept."
FILE_KEYS = ("idempotencyKey", "request", "rentalId", "deploymentId", "budgetMinor", "hourlyPriceMinor",
             "startedAt", "stopRequested")


class SessionError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def session_path():
    return creds.directory() / "comfyui-session.json"


def _positive(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


class Session:
    def __init__(self, *, node_modules, input_exists, input_path, output_dir, publish=lambda: None, test_remote=None,
                 pack_of=lambda module: None, model_file=lambda input_name, value: None):
        self.node_modules, self.input_exists, self.input_path = node_modules, input_exists, input_path
        self.pack_of, self.model_file = pack_of, model_file
        self.output_dir, self.publish, self.test_remote = output_dir, publish, test_remote
        self.poll_seconds, self.job_seconds, self.watch_seconds = 3, 2, 15
        self.state, self.message, self.found, self.last = "IDLE", None, None, None
        self.record = None                 # what is saved in the session file
        self.idle_minutes, self.gpu_model = 10, None
        self.charged_minor, self.last_activity = 0, time.time()
        self.runs, self.other_rentals = [], []
        self.comfy = self.tunnel = self.access = None        # the SSH key lives in memory only
        self.staged, self.synced, self.uploaded = set(), {}, set()   # what this rental already holds
        self.python_path, self.pack_notes = None, []
        self._lock, self._stage_lock = asyncio.Lock(), asyncio.Lock()
        self._bring_up = self._watch = self._stopping = None
        self._run_tasks = {}

    def check(self, output, workflow):
        check = preflight.check(output, workflow, self.node_modules, self.input_exists, self.pack_of, self.model_file)
        # What Run on Ukiyo would still have to upload, so the panel can say so before anything is sent.
        check["uploadBytes"] = sum(item["size"] for item in self._new_uploads(check))
        return check

    def _new_uploads(self, check):
        return [u for u in check["uploads"] if (u["directory"], u["name"], u["size"]) not in self.uploaded]

    # ---------- what the panel sees ----------
    def view(self):
        record = self.record or {}
        return {"state": self.state, "message": self.message, "found": self.found, "last": self.last,
                "gpuModel": self.gpu_model, "hourlyPriceMinor": record.get("hourlyPriceMinor"),
                "budgetMinor": record.get("budgetMinor"), "idleMinutes": self.idle_minutes,
                "startedAt": record.get("startedAt"), "chargedMinor": self.charged_minor}

    def run_views(self):
        return [{k: run[k] for k in ("runId", "phase", "startedAt", "endedAt", "message", "outputs")} for run in self.runs[:20]]

    def _set(self, state, message=None):
        self.state, self.message = state, message
        self.publish()

    # ---------- the session file: 0600, written atomically, never a token or key ----------
    def _save(self):
        creds.ensure_directory()
        temp = session_path().with_name(f"comfyui-session.{uuid.uuid4().hex}.tmp")
        fd = creds.open_private(temp, os.O_WRONLY, create=True)
        try:
            creds.write_all(fd, (json.dumps({k: self.record.get(k) for k in FILE_KEYS}) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temp, session_path())

    def _save_if_possible(self):
        """Update the file once a rental may exist. The key and request were saved before the rent
        request (that first save must succeed); from then on a disk problem never blocks renting,
        stopping or settling, because the saved key can always find the rental again."""
        try:
            self._save()
        except OSError:
            pass

    def _clear(self):
        self.record = None
        try:
            os.unlink(session_path())
        except FileNotFoundError:
            pass

    @staticmethod
    def _load():
        try:
            fd = creds.open_private(session_path(), os.O_RDONLY)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) and data.get("idempotencyKey") else None

    def _api(self):
        cred = creds.load()
        if cred is None:
            raise SessionError(401, "NOT_CONNECTED", "Create or connect a Ukiyo account first")
        return UkiyoApi(token=cred.token)

    # ---------- start ----------
    async def start(self, body, can_rent):
        async with self._lock:
            if self.state != "IDLE" or self.found or self.record or self._load():
                raise SessionError(409, "SESSION_EXISTS", "A GPU session already exists")
            if not can_rent:
                raise SessionError(403, "CANNOT_RENT", "This account cannot rent from ComfyUI")
            request = {"gpuModel": body.get("gpuModel"), "gpuCount": body.get("gpuCount"),
                       "maxHourlyPriceMinor": body.get("maxHourlyPriceMinor"), "budgetMinor": body.get("budgetMinor")}
            idle = body.get("idleMinutes")
            if (not isinstance(request["gpuModel"], str) or not request["gpuModel"]
                    or not all(_positive(request[k]) for k in ("gpuCount", "maxHourlyPriceMinor", "budgetMinor"))):
                raise SessionError(400, "INVALID_SESSION", "Choose a GPU and a session cap above $0.00")
            if not _positive(idle):
                raise SessionError(400, "INVALID_SESSION", "Idle stop must be at least 1 minute")
            api = self._api()
            # The key and the request are on disk BEFORE anything is sent.
            self.record = {"idempotencyKey": str(uuid.uuid4()), "request": request, "rentalId": None,
                           "deploymentId": None, "budgetMinor": request["budgetMinor"],
                           "hourlyPriceMinor": request["maxHourlyPriceMinor"], "startedAt": int(time.time() * 1000),
                           "stopRequested": False}
            try:
                self._save()
            except OSError:
                self.record = None                          # nothing was sent, so nothing is left behind
                raise
            self.idle_minutes, self.gpu_model, self.charged_minor = idle, request["gpuModel"], 0
            self.last, self.staged, self.last_activity = None, set(), time.time()
            self.synced, self.uploaded = {}, set()
            self._set("RENTING")
            self._bring_up = asyncio.create_task(self._guard(self._rent_and_prepare(api)))
        return self.view()

    async def _guard(self, work):
        """Any failure after RENTING ends in a stop, never in a forgotten rental."""
        try:
            await work
        except asyncio.CancelledError:
            raise
        except Exception as error:
            reason = getattr(error, "message", None) or str(error) or type(error).__name__
            asyncio.create_task(self.stop("error: " + reason))

    async def _rent(self, api):
        request = self.record["request"]
        while True:
            try:
                return await api.rent(self.record["idempotencyKey"], gpu_model=request["gpuModel"],
                                      gpu_count=request["gpuCount"], budget_minor=request["budgetMinor"],
                                      max_hourly_price_minor=request["maxHourlyPriceMinor"])
            except ApiError as error:
                # Ukiyo looks up the key before it applies its rental rules, so only a refusal by those
                # rules proves that this key never created a rental. Anything else (a lost answer, a
                # server error, a rate limit, a login problem) proves nothing: the saved request is kept
                # and the same key and body are sent again.
                if error.status in REFUSED:
                    raise
                if self.message != RETRYING:
                    self.message = RETRYING
                    self.publish()
                await asyncio.sleep(self.poll_seconds)      # same key, same body: at most one rental

    def _adopt(self, rental):
        deployment = rental.get("deployment") or {}
        # Ukiyo may not name the deployment until the GPU exists, so every read refreshes what is known
        # and nothing already known is ever replaced by an empty value.
        self.record.update(rentalId=rental.get("rentalId") or self.record.get("rentalId"),
                           deploymentId=rental.get("deploymentId") or deployment.get("id") or self.record.get("deploymentId"),
                           hourlyPriceMinor=rental.get("hourlyPriceMinor") or self.record["hourlyPriceMinor"])
        self.charged_minor = rental.get("chargedMinor") or self.charged_minor or 0
        self._save_if_possible()

    async def _rent_and_prepare(self, api):
        try:
            rental = await self._rent(api)
        except ApiError as error:
            self._clear()                                   # refused: no rental exists, so there is no charge to report
            self.last = {"reason": error.message}
            self._set("IDLE")
            return
        self._adopt(rental)
        self._set("PROVISIONING")
        while rental.get("status") != "ACTIVE":
            if rental.get("status") in ("FAILED", "TERMINATED", "TERMINATING"):
                # Ended before it started. Settle like any other stop: the charge is final only when Ukiyo says so.
                text = "The GPU could not be started." if rental.get("status") == "FAILED" else "The GPU stopped while it was starting."
                asyncio.create_task(self.stop(text, already_ending=True))
                return
            await asyncio.sleep(self.poll_seconds)
            rental = await api.rental(self.record["rentalId"])
            self._adopt(rental)
        await self._connect(api, rental)

    async def _connect(self, api, rental):
        self._adopt(rental)
        self._set("BOOTSTRAPPING")
        if not self.test_remote and not self.record.get("deploymentId"):
            raise SessionError(502, "NO_DEPLOYMENT", "Ukiyo reported the GPU as active without naming it")
        if self.test_remote:
            self.comfy = remote.RemoteComfy(self.test_remote)
        else:
            access = await api.reveal(self.record["deploymentId"])     # memory only
            self.access = {**access, "deploymentId": self.record["deploymentId"]}
            self.tunnel = await remote.open_tunnel(self.access)
            self.python_path = rental.get("pythonPath") or "/venv/main/bin/python"
            await remote.bootstrap(self.access, self.python_path)
            self.comfy = remote.RemoteComfy(self.tunnel.base_url)
        await self.comfy.system_stats()
        self.last_activity = time.time()
        self._set("READY")
        self._watch = asyncio.create_task(self._watchdog())

    # ---------- run ----------
    async def run(self, output, workflow):
        if self.state not in ("READY", "RUNNING"):
            raise SessionError(409, "NO_SESSION", "Start a GPU session first")
        run = {"runId": str(uuid.uuid4()), "phase": "CHECKING", "startedAt": int(time.time() * 1000), "endedAt": None,
               "message": None, "outputs": [], "promptId": None}
        self.runs.insert(0, run)
        self.last_activity = time.time()
        self._set("RUNNING")
        self._run_tasks[run["runId"]] = asyncio.create_task(self._execute(run, output, workflow))
        return run["runId"]

    def _phase(self, run, phase, message=None):
        run["phase"], run["message"] = phase, message
        if phase in RUN_DONE:
            run["endedAt"] = int(time.time() * 1000)
        self.publish()

    async def _execute(self, run, output, workflow):
        try:
            await self._pipeline(run, output, workflow)
        except asyncio.CancelledError:
            if run["phase"] not in RUN_DONE:
                self._phase(run, "CANCELLED")
        except Exception as error:
            # Something broke while the GPU was being paid for (models, upload, connection, saving).
            # The session is stopped, as for any error after renting; it is never left running unattended.
            reason = getattr(error, "message", None) or str(error) or type(error).__name__
            self._phase(run, "FAILED", reason)
            asyncio.create_task(self.stop("Stopped after an error: " + reason))
        finally:
            self._run_tasks.pop(run["runId"], None)
            self.last_activity = time.time()
            if self.state == "RUNNING" and not self._run_tasks:
                self._set("READY")

    async def _pipeline(self, run, output, workflow):
        check = self.check(output, workflow)
        if not check["ok"]:
            return self._phase(run, "FAILED", "; ".join(p["detail"] for p in check["problems"]))
        if check["models"] and not self.test_remote:
            async with self._stage_lock:
                # The whole set goes to the rental every time: it sizes all of it against the 40 GB limit
                # and downloads only the files that are missing.
                if any((m["directory"], m["name"]) not in self.staged for m in check["models"]):
                    self._phase(run, "DOWNLOADING MODELS")
                await remote.stage_models(self.access, check["models"])
                self.staged.update((m["directory"], m["name"]) for m in check["models"])
        # Every run passes through this lock before it may use the rental's ComfyUI. Installing custom
        # nodes restarts that ComfyUI while holding the lock, so no run can slip in before the restart.
        async with self._stage_lock:
            problem = await self._copy(run, check) if self.access and (check["packs"] or check["uploads"]) else None
            if problem:
                return self._phase(run, "FAILED", problem)
            run["prepared"] = True
        prompt = copy.deepcopy(output)
        for item in check["inputs"]:                       # upload local images; rename in the copy only
            prompt[item["node"]]["inputs"][item["input"]] = await self.comfy.upload_image(self.input_path(item["value"]))
        prompt_id = run["promptId"] = str(uuid.uuid4())
        self._phase(run, "QUEUED")
        try:
            answer = await self.comfy.submit(prompt, prompt_id)
        except Exception:
            # The answer was lost. If the job exists, carry on; if not, submit once more.
            answer = {"ok": True} if await self.comfy.job(prompt_id) else await self.comfy.submit(prompt, prompt_id)
        if not answer.get("ok"):
            return self._phase(run, "FAILED", "ComfyUI on the GPU refused the workflow: " + json.dumps(answer)[:600])
        while True:
            job = await self.comfy.job(prompt_id)
            status = (job or {}).get("status")
            if status == "in_progress" and run["phase"] != "RUNNING":
                self._phase(run, "RUNNING")
            if status in ("completed", "failed", "cancelled"):
                break
            self.last_activity = time.time()
            await asyncio.sleep(self.job_seconds)
        if status != "completed":
            return self._phase(run, "CANCELLED" if status == "cancelled" else "FAILED",
                               None if status == "cancelled" else "The workflow failed on the GPU.")
        self._phase(run, "SAVING")
        for node in (job.get("outputs") or {}).values():
            for group in node.values() if isinstance(node, dict) else []:
                for item in group if isinstance(group, list) else []:
                    if isinstance(item, dict) and item.get("filename") and item.get("type", "output") == "output":
                        saved = await self.comfy.download(item, self.output_dir)
                        relative = Path(saved).relative_to(Path(self.output_dir))
                        run["outputs"].append({"filename": relative.name, "type": "output",
                                               "subfolder": "" if str(relative.parent) == "." else relative.parent.as_posix()})
        self._phase(run, "DONE")

    async def _copy(self, run, check):
        """Copy the workflow's custom node packs and local models to the rental. Returns a message
        when the workflow cannot run there (the session stays up), or None."""
        if check["packs"]:
            if await asyncio.to_thread(remote.pending_packs, check["packs"], self.synced):
                # New packs mean the rental's ComfyUI restarts, which would end a run that is under way.
                if any(r is not run and r.get("prepared") and r["phase"] not in RUN_DONE for r in self.runs):
                    return "This workflow needs custom nodes installed on the GPU. Run it again when the current run has finished."
                self._phase(run, "INSTALLING NODES")
            notes = await remote.sync_packs(self.access, self.python_path, check["packs"], self.synced)
            self.pack_notes = notes or self.pack_notes
            loaded = await self.comfy.node_names()
            missing = [name for pack in check["packs"] for name in pack["nodes"] if name not in loaded]
            if missing:
                return ("The GPU could not load these custom nodes: " + ", ".join(missing) + ". "
                        + " ".join(self.pack_notes))[:2000].strip()
        todo = self._new_uploads(check)
        if todo:
            total, shown = sum(item["size"] for item in todo), 0.0
            unit, label = (1024 ** 3, "GB") if total >= 1024 ** 3 else (1024 ** 2, "MB")
            text = lambda sent: f"{sent / unit:.1f} of {total / unit:.1f} {label}. Upload time is billed."
            self._phase(run, "UPLOADING MODELS", text(0))

            def progress(sent, _total):
                nonlocal shown
                self.last_activity = time.time()
                if time.time() - shown >= 2:
                    shown = time.time()
                    self._phase(run, "UPLOADING MODELS", text(sent))

            try:
                await remote.upload_models(self.access, todo, progress)
            except remote.RemoteError as error:
                if error.code == "MODELS_TOO_LARGE":
                    return error.message
                raise
            self.uploaded.update((item["directory"], item["name"], item["size"]) for item in todo)
        return None

    async def cancel(self, run_id):
        run = next((r for r in self.runs if r["runId"] == run_id), None)
        if run is None or run["phase"] in RUN_DONE:
            return False
        if run["promptId"] and self.comfy:
            try:
                await self.comfy.cancel(run["promptId"])
            except Exception:
                pass
        task = self._run_tasks.get(run_id)
        if task:
            task.cancel()
        return True

    # ---------- watchdog ----------
    async def _watchdog(self):
        while self.state in ("READY", "RUNNING"):
            await asyncio.sleep(self.watch_seconds)
            if self.state not in ("READY", "RUNNING"):
                return
            try:
                rental = await self._api().rental(self.record["rentalId"])
            except Exception:
                rental = None                               # a failed read never stops a healthy session...
            if rental is not None:
                self.charged_minor = rental.get("chargedMinor") or self.charged_minor
                if rental.get("status") in ("TERMINATING", "TERMINATED", "FAILED"):
                    reason = (rental.get("deployment") or {}).get("terminationReason")
                    text = "Cap reached: the session stopped itself." if reason == "order_limit_reached" else "The session was ended by Ukiyo."
                    asyncio.create_task(self.stop(text, already_ending=True))
                    return
            # ...and never postpones the idle stop either: that deadline is checked on every pass.
            if not self._run_tasks and time.time() - self.last_activity >= self.idle_minutes * 60:
                asyncio.create_task(self.stop(f"Stopped after {self.idle_minutes} idle minutes."))
                return
            if self.tunnel and not self.tunnel.alive():
                try:
                    self.tunnel = await remote.open_tunnel(self.access)
                    self.comfy = remote.RemoteComfy(self.tunnel.base_url)
                except Exception:
                    pass
            self.publish()

    # ---------- stop ----------
    async def stop(self, reason="Stopped.", already_ending=False):
        if self._stopping and not self._stopping.done():
            return await asyncio.shield(self._stopping)
        if self.record is None and self.found is None:
            return self.view()
        self._stopping = asyncio.ensure_future(self._stop(reason, already_ending))
        return await asyncio.shield(self._stopping)

    async def _stop(self, reason, already_ending):
        if self.record is None:                             # a rental found at startup
            self.record = dict(self.found)
        self.found = None
        self.record["stopRequested"] = True                 # saved first: a crash now still ends in a stop
        self._save_if_possible()                            # a full or broken disk must not get in the way of the stop
        self._set("STOPPING", reason)
        for task in [self._bring_up, self._watch, *self._run_tasks.values()]:
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()
        for run in self.runs:
            if run["phase"] not in RUN_DONE and run["promptId"] and self.comfy:
                try:
                    await self.comfy.cancel(run["promptId"])
                except Exception:
                    pass
        try:
            if self.tunnel:
                await self.tunnel.close()
        except Exception:
            pass                                            # tidying up must never get in the way of the stop
        self.tunnel = self.comfy = self.access = None
        api = self._api()
        if not self.record.get("rentalId"):
            # Stopped while the rent request was in flight. The same key and body find that rental, if any.
            try:
                self._adopt(await self._rent(api))
            except ApiError:
                return self._finish({"reason": reason})     # Ukiyo refused it outright: no rental, no charge to report
        rental = None
        while not already_ending:                           # terminate until accepted
            try:
                await api.terminate(self.record["rentalId"])
                break
            except ApiError as error:
                if error.status == 404:
                    break
                await asyncio.sleep(self.poll_seconds)
        while True:                                         # to TERMINATED, then until the charge is final
            try:
                rental = await api.rental(self.record["rentalId"])
            except ApiError:
                rental = rental or {}
            self.charged_minor = rental.get("chargedMinor") or self.charged_minor
            if rental.get("status") in ("TERMINATED", "FAILED") and self.state != "SETTLING":
                self._set("SETTLING", reason)
            if rental.get("status") in ("TERMINATED", "FAILED") and rental.get("chargeFinal"):
                break
            await asyncio.sleep(self.poll_seconds)
        return self._finish({"chargedMinor": rental.get("chargedMinor") or 0, "chargeFinal": True, "reason": reason})

    def _finish(self, last):
        self._clear()
        self.last, self.charged_minor = last, 0
        self._set("IDLE")
        return self.view()

    # ---------- startup, reconnect, shutdown ----------
    async def startup(self):
        """Reconcile with what is on disk and on the account. A saved session is never dropped and never
        overwritten; a rental is never stopped here except to finish a stop the customer already asked for."""
        saved = self._load()
        if saved:
            self.found = saved                               # from this moment no new session can start
            self.gpu_model = (saved.get("request") or {}).get("gpuModel")
            if saved.get("stopRequested"):
                asyncio.create_task(self.stop("Finishing a stop that was already under way."))
        try:
            api = self._api()
            live = [d for d in await api.deployments() if d.get("status") in LIVE_RENTAL]
            mine = saved.get("rentalId") if saved else None
            self.other_rentals = [{"rentalId": d.get("rentalId") or d.get("id"), "status": d.get("status"),
                                   "gpuModel": (d.get("hardwareSnapshot") or {}).get("acceleratorModel")}
                                  for d in live if (d.get("rentalId") or d.get("id")) != mine]
            if saved and mine and not saved.get("stopRequested"):
                rental = await api.rental(mine)
                self.charged_minor = rental.get("chargedMinor") or 0
                if rental.get("status") not in ("PROVISIONING", "ACTIVE"):
                    # It ended while ComfyUI was closed (cap, or Ukiyo). Settle it; nothing is left to stop.
                    asyncio.create_task(self.stop("The earlier session had already ended.", already_ending=True))
        except Exception:
            pass                                            # Ukiyo unreachable: the banner stays, Reconnect or Stop retry
        self.publish()

    async def reconnect(self):
        async with self._lock:
            if not self.found or self.state != "IDLE":
                raise SessionError(409, "NOTHING_TO_RECONNECT", "There is no earlier session to reconnect to")
            api = self._api()
            self.record, self.found = dict(self.found), None
            self.staged, self.last_activity = set(), time.time()
            self.synced, self.uploaded = {}, set()
            self._set("PROVISIONING")

            async def resume():
                if not self.record.get("rentalId"):          # ComfyUI closed mid-rent: the saved key finds the rental
                    self._adopt(await self._rent(api))
                rental = await api.rental(self.record["rentalId"])
                while rental.get("status") == "PROVISIONING":
                    await asyncio.sleep(self.poll_seconds)
                    rental = await api.rental(self.record["rentalId"])
                if rental.get("status") != "ACTIVE":
                    raise SessionError(502, "RENTAL_ENDED", "The earlier session has ended")
                await self._connect(api, rental)

            self._bring_up = asyncio.create_task(self._guard(resume()))
        return self.view()

    async def shutdown(self):
        """ComfyUI is closing: stop the session, best effort."""
        if self.record is not None and self.state != "IDLE":
            try:
                await asyncio.wait_for(self.stop("Stopped because ComfyUI was closed."), 20)
            except Exception:
                pass
