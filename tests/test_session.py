"""Step 8 tests: the session against the fake Ukiyo API and comfy-guest (port 8189)."""
import asyncio
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from ukiyo import creds, session as session_module
from ukiyo.session import Session, SessionError

from fake_ukiyo import FAKE_PRIVATE_KEY, FakeUkiyo

GUEST = "http://127.0.0.1:8189"
MODULES = json.loads((Path(__file__).parent / "fixtures" / "node_modules.json").read_text())
START = {"gpuModel": "RTX4090", "gpuCount": 1, "maxHourlyPriceMinor": 76, "budgetMinor": 100, "idleMinutes": 10}


def setUpModule():
    subprocess.run(["bash", str(Path(__file__).with_name("dev_servers.sh")), "start", "guest"],
                   check=True, capture_output=True, timeout=240)


def graph(batch=1, size=64, prefix="ukiyo_session"):
    return {"1": {"class_type": "EmptyImage", "inputs": {"width": size, "height": size, "batch_size": batch, "color": 255}},
            "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": prefix}}}


SLOW = dict(batch=48, size=1536, prefix="ukiyo_slow")


class SessionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeUkiyo()
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.home.name, "UKIYO_API_URL": await self.fake.start()})
        env.start()
        self.addCleanup(env.stop)
        self.addAsyncCleanup(self.fake.stop)
        self.account = self.fake.add_account(balance_minor=500)
        creds.save_new(creds.Credential(creds.api_origin(), self.account["token"], self.account["keyId"]))
        self.out = Path(self.home.name) / "output"
        self.session = self.new_session()
        self.file = Path(self.home.name) / ".ukiyo" / "comfyui-session.json"

    def new_session(self):
        s = Session(node_modules=MODULES, input_exists=lambda value: False, input_path=str,
                    output_dir=str(self.out), test_remote=GUEST)
        s.poll_seconds, s.job_seconds, s.watch_seconds = 0.03, 0.05, 0.05
        self.addAsyncCleanup(self.quiet, s)
        return s

    async def quiet(self, s):
        for task in [s._bring_up, s._watch, s._stopping, *s._run_tasks.values()]:
            if task and not task.done():
                task.cancel()
        await asyncio.sleep(0)

    async def until(self, test, seconds=30, s=None):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if test():
                return
            await asyncio.sleep(0.02)
        self.fail(f"timed out; state={(s or self.session).state} message={(s or self.session).message}")

    async def state(self, name, s=None, seconds=30):
        s = s or self.session
        await self.until(lambda: s.state == name, seconds, s)

    async def ready(self, body=START):
        await self.session.start(body, True)
        await self.state("PROVISIONING")
        self.fake.advance(31)
        await self.state("READY")

    async def finish_stop(self):
        await self.state("STOPPING") if self.session.state not in ("SETTLING", "IDLE") else None
        # Advance the fake's clock only once it has accepted the terminate request.
        await self.until(lambda: next(iter(self.fake.rentals.values()))["terminateAt"] is not None)
        self.fake.advance(6)
        await self.state("SETTLING")
        self.assertIsNone(self.session.last)             # no final charge before chargeFinal
        self.fake.advance(61)
        await self.state("IDLE")

    def rental(self):
        return self.fake._view(next(iter(self.fake.rentals.values())))

    async def run_done(self, run_id, seconds=60):
        run = next(r for r in self.session.runs if r["runId"] == run_id)
        await self.until(lambda: run["phase"] in ("DONE", "FAILED", "CANCELLED"), seconds)
        return run

    # ---- the whole path ----
    async def test_full_path_through_every_state(self):
        seen = []
        self.session.publish = lambda: seen.append(self.session.state)
        await self.ready()
        self.fake.advance(600)
        run = await self.run_done(await self.session.run(graph(), {"nodes": []}))
        self.assertEqual((run["phase"], len(run["outputs"])), ("DONE", 1))
        saved = self.out / run["outputs"][0]["subfolder"] / run["outputs"][0]["filename"]
        self.assertEqual(saved.read_bytes()[:4], b"\x89PNG")
        await self.state("READY")
        second = await self.run_done(await self.session.run(graph(prefix="ukiyo_second"), {"nodes": []}))
        self.assertEqual(second["phase"], "DONE")
        self.assertEqual(len(self.fake.rentals), 1)      # the second run reused the rental
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.finish_stop()
        self.assertEqual(self.session.last["chargeFinal"], True)
        self.assertEqual(self.session.last["chargedMinor"], self.rental()["chargedMinor"])
        self.assertGreater(self.session.last["chargedMinor"], 0)
        self.assertEqual(self.rental()["status"], "TERMINATED")
        self.assertFalse(self.file.exists())
        order = [s for i, s in enumerate(seen) if i == 0 or seen[i - 1] != s]
        self.assertEqual(order, ["RENTING", "PROVISIONING", "BOOTSTRAPPING", "READY", "RUNNING", "READY",
                                 "RUNNING", "READY", "STOPPING", "SETTLING", "IDLE"])

    async def test_session_file_is_private_and_holds_no_secret(self):
        await self.ready()
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        text = self.file.read_text()
        self.assertEqual(sorted(json.loads(text)), sorted(session_module.FILE_KEYS))
        self.assertNotIn(self.account["token"], text)
        self.assertNotIn("PRIVATE KEY", text)
        self.assertEqual(json.loads(text)["rentalId"], self.rental()["rentalId"])
        self.assertNotIn(self.account["token"], json.dumps(self.session.view()))
        self.assertEqual([p.name for p in self.file.parent.iterdir() if p.suffix == ".tmp"], [])

    async def test_deployment_named_only_once_active_is_picked_up(self):
        self.fake.name_deployment_late = True
        await self.session.start(START, True)
        await self.state("PROVISIONING")
        self.assertIsNone(json.loads(self.file.read_text())["deploymentId"])
        self.fake.advance(31)
        await self.state("READY")
        real_id = next(iter(self.fake.rentals.values()))["deploymentId"]
        self.assertEqual(self.session.record["deploymentId"], real_id)
        self.assertEqual(json.loads(self.file.read_text())["deploymentId"], real_id)
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.finish_stop()

    async def test_stop_while_the_deployment_is_still_unnamed(self):
        self.fake.name_deployment_late = True
        await self.session.start(START, True)
        await self.state("PROVISIONING")
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.finish_stop()
        self.assertEqual((self.fake.counts["terminate"], self.rental()["status"]), (1, "TERMINATED"))

    # ---- start ----
    async def test_two_quick_starts_make_one_rental(self):
        results = await asyncio.gather(self.session.start(START, True), self.session.start(START, True), return_exceptions=True)
        self.assertEqual(sorted(type(r).__name__ for r in results), ["SessionError", "dict"])
        await self.state("PROVISIONING")
        self.assertEqual(len(self.fake.rentals), 1)
        with self.assertRaises(SessionError):
            await self.session.start(START, True)

    async def test_dropped_rent_response_is_retried_with_the_same_key_and_body(self):
        self.fake.drop_next("rent")
        await self.session.start(START, True)
        await self.state("PROVISIONING")
        self.assertEqual(len(self.fake.rentals), 1)
        keys = self.fake.keys_received("rent")
        self.assertEqual((len(keys), len(set(keys))), (2, 1))
        self.assertEqual(self.fake.bodies["rent"][0], self.fake.bodies["rent"][1])
        self.assertEqual(json.loads(self.file.read_text())["idempotencyKey"], keys[0])
        self.assertEqual(sorted(self.fake.bodies["rent"][0]), ["budgetMinor", "gpuCount", "gpuModel", "maxHourlyPriceMinor"])

    async def test_lost_rent_answer_then_server_errors_never_forgets_the_request(self):
        self.fake.drop_next("rent")                      # accepted, answer lost
        await self.session.start(START, True)
        await self.until(lambda: self.fake.rentals)
        for status in (503, 500, 429, 408, 401, 403, 404):
            self.fake.fail_next("rent", status, "TRY_LATER")
            await self.until(lambda: "rent" not in self.fake._fail)
            self.assertEqual(self.session.state, "RENTING")
            self.assertTrue(self.file.exists())
            with self.assertRaises(SessionError):
                await self.new_session().start(START, True)      # no second session meanwhile
        await self.state("PROVISIONING")
        self.assertEqual((len(self.fake.rentals), len(set(self.fake.keys_received("rent")))), (1, 1))

    async def test_stop_with_unknown_rental_and_server_errors_still_terminates(self):
        self.fake.drop_next("rent")
        await self.session.start(START, True)
        await self.until(lambda: self.fake.rentals)
        self.fake.fail_next("rent", 503, "TRY_LATER")
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.state("STOPPING")
        self.assertIsNone(self.session.last)
        await self.finish_stop()
        self.assertEqual((self.fake.counts["terminate"], self.rental()["status"]), (1, "TERMINATED"))
        self.assertEqual(self.session.last["chargeFinal"], True)

    async def test_login_failure_on_the_repeated_rent_keeps_ownership(self):
        self.fake.drop_next("rent")                      # accepted, answer lost
        await self.session.start(START, True)
        await self.until(lambda: self.fake.rentals)
        token = self.account["token"]
        del self.fake.accounts[token]                    # the login stops working: real 401s from the fake
        await self.until(lambda: self.fake.counts.get("rent", 0) >= 4)
        self.assertEqual(self.session.state, "RENTING")
        self.assertIn("request is kept", self.session.message)
        self.assertTrue(self.file.exists())
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.state("STOPPING")
        await asyncio.sleep(0.2)
        self.assertTrue(json.loads(self.file.read_text())["stopRequested"])   # still owned, stop still wanted
        self.assertIsNone(self.session.last)
        self.fake.accounts[token] = self.account         # the login works again
        await self.finish_stop()
        self.assertEqual((self.fake.counts["terminate"], self.rental()["status"]), (1, "TERMINATED"))

    async def test_stop_when_ukiyo_refused_the_rent_claims_no_charge(self):
        self.fake.fail_next("rent", 503, "TRY_LATER")
        await self.session.start({**START, "maxHourlyPriceMinor": 1}, True)   # will be refused with 422 once reached
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.until(lambda: self.session.state == "IDLE" and self.session.last)
        self.assertNotIn("chargeFinal", self.session.last)
        self.assertEqual(self.fake.rentals, {})

    async def test_start_without_a_budget_is_refused_locally_with_zero_requests(self):
        for change in ({"budgetMinor": None}, {"budgetMinor": 0}, {"budgetMinor": -5}, {"budgetMinor": "100"},
                       {"budgetMinor": True}, {"maxHourlyPriceMinor": None}, {"gpuCount": 0}, {"gpuModel": ""},
                       {"idleMinutes": 0}):
            body = {**START, **change}
            with self.assertRaises(SessionError, msg=change):
                await self.session.start(body, True)
        body = dict(START)
        del body["budgetMinor"]
        with self.assertRaises(SessionError):
            await self.session.start(body, True)
        with self.assertRaises(SessionError):
            await self.session.start(START, False)       # an account that cannot rent
        self.assertEqual(self.fake.counts, {})
        self.assertFalse(self.file.exists())
        self.assertEqual(self.session.state, "IDLE")

    async def test_refused_rent_returns_to_idle_with_nothing_created(self):
        await self.session.start({**START, "maxHourlyPriceMinor": 1}, True)
        await self.until(lambda: self.session.state == "IDLE" and self.session.last)
        self.assertIn("No eligible", self.session.last["reason"])
        self.assertNotIn("chargeFinal", self.session.last)   # no rental existed, so no charge is claimed
        self.assertEqual(self.fake.rentals, {})
        self.assertFalse(self.file.exists())

    async def test_provisioning_failure_returns_to_idle_at_zero_charge(self):
        self.fake.fail_provisioning = True
        await self.session.start(START, True)
        await self.state("PROVISIONING")
        self.fake.advance(31)                            # FAILED now, but Ukiyo has not marked the charge final
        await self.state("SETTLING")
        self.assertEqual(self.rental()["chargeFinal"], False)
        self.assertIsNone(self.session.last)             # so nothing is shown as final
        self.assertTrue(self.file.exists())
        self.fake.advance(61)
        await self.until(lambda: self.session.state == "IDLE" and self.session.last)
        self.assertEqual((self.session.last["chargedMinor"], self.session.last["chargeFinal"]), (0, True))
        self.assertIn("could not be started", self.session.last["reason"])
        self.assertFalse(self.file.exists())

    # ---- stop ----
    async def test_stop_during_provisioning(self):
        await self.session.start(START, True)
        await self.state("PROVISIONING")
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.state("STOPPING")
        self.assertTrue(json.loads(self.file.read_text())["stopRequested"])
        await self.finish_stop()
        self.assertEqual(self.rental()["status"], "TERMINATED")
        self.assertEqual(self.session.last["chargedMinor"], 0)

    async def test_stop_during_a_run(self):
        await self.ready()
        run_id = await self.session.run(graph(**SLOW), {"nodes": []})
        run = next(r for r in self.session.runs if r["runId"] == run_id)
        await self.until(lambda: run["promptId"] is not None)
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.finish_stop()
        self.assertEqual(run["phase"], "CANCELLED")
        self.assertEqual(self.rental()["status"], "TERMINATED")

    async def test_terminate_is_retried_until_accepted(self):
        await self.ready()
        self.fake.fail_next("terminate", 503, "UNAVAILABLE")
        self.fake.drop_next("terminate")
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.finish_stop()
        self.assertGreaterEqual(self.fake.counts["terminate"], 2)
        self.assertEqual(self.rental()["status"], "TERMINATED")

    async def test_tunnel_cleanup_failure_still_terminates(self):
        await self.ready()

        class BrokenTunnel:
            def alive(self):
                return True

            async def close(self):
                raise OSError("cannot close")

        self.session.tunnel = BrokenTunnel()
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.finish_stop()
        self.assertEqual(self.fake.counts["terminate"], 1)
        self.assertEqual(self.rental()["status"], "TERMINATED")

    # ---- watchdog ----
    async def test_idle_stop_fires_after_the_set_minutes_but_not_during_a_run(self):
        await self.ready({**START, "idleMinutes": 10})
        self.session.last_activity = time.time() - 9 * 60
        await asyncio.sleep(0.3)
        self.assertEqual(self.session.state, "READY")    # nine minutes: not yet
        run_id = await self.session.run(graph(**SLOW), {"nodes": []})
        run = next(r for r in self.session.runs if r["runId"] == run_id)
        await self.until(lambda: run["promptId"] is not None)
        self.session.last_activity = time.time() - 11 * 60
        await asyncio.sleep(0.3)
        self.assertEqual(self.session.state, "RUNNING")  # never during a run
        await self.session.cancel(run_id)
        await self.state("READY")
        self.session.last_activity = time.time() - 11 * 60
        await self.state("STOPPING")
        self.assertIn("idle", self.session.message)
        await self.finish_stop()

    async def test_cap_termination_is_shown_as_cap_reached(self):
        await self.ready({**START, "budgetMinor": 19})
        seen = []
        self.session.publish = lambda: seen.append((self.session.state, self.session.message))
        self.fake.advance(3600)                          # the fake ends the rental at its cap, already settled
        await self.until(lambda: self.session.state == "IDLE" and self.session.last)
        self.assertIn(("STOPPING", "Cap reached: the session stopped itself."), seen)
        self.assertNotIn("terminate", self.fake.counts)  # the server stopped it; we did not
        self.assertEqual((self.session.last["chargedMinor"], self.session.last["chargeFinal"]), (19, True))
        self.assertIn("Cap reached", self.session.last["reason"])
        self.assertFalse(self.file.exists())

    # ---- restart ----
    async def test_restart_with_a_live_rental_offers_reconnect(self):
        await self.ready()
        await self.quiet(self.session)                   # ComfyUI was killed: nothing was stopped
        again = self.new_session()
        await again.startup()
        self.assertEqual((again.state, again.found["rentalId"]), ("IDLE", self.rental()["rentalId"]))
        with self.assertRaises(SessionError):
            await again.start(START, True)               # no second rental while one is found
        await again.reconnect()
        await self.state("READY", again)
        self.assertEqual(len(self.fake.rentals), 1)
        self.session = again
        asyncio.create_task(again.stop("Stopped by you."))
        await self.finish_stop()

    async def test_restart_after_a_requested_stop_resumes_stopping(self):
        await self.ready()
        record = json.loads(self.file.read_text())
        record["stopRequested"] = True
        self.file.write_text(json.dumps(record))
        await self.quiet(self.session)
        again = self.new_session()
        await again.startup()
        self.session = again
        await self.until(lambda: again.state in ("STOPPING", "SETTLING"))
        await self.finish_stop()
        self.assertEqual(self.rental()["status"], "TERMINATED")

    async def test_requested_stop_without_a_rental_id_survives_restart(self):
        # The rent was accepted but its answer was lost; Stop was pressed; ComfyUI died before the id was known.
        self.fake.drop_next("rent")
        await self.session.start(START, True)
        await self.until(lambda: self.fake.rentals)
        record = json.loads(self.file.read_text())
        self.assertIsNone(record["rentalId"])
        record["stopRequested"] = True
        await self.quiet(self.session)
        self.file.write_text(json.dumps(record))
        again = self.new_session()
        await again.startup()
        self.session = again
        await self.finish_stop()
        self.assertEqual((len(self.fake.rentals), self.rental()["status"]), (1, "TERMINATED"))
        self.assertEqual(len(set(self.fake.keys_received("rent"))), 1)
        self.assertFalse(self.file.exists())

    async def test_closed_mid_rent_then_reconnect_finds_the_same_rental(self):
        self.fake.drop_next("rent")
        await self.session.start(START, True)
        await self.until(lambda: self.fake.rentals)
        await self.quiet(self.session)
        again = self.new_session()
        await again.startup()
        self.assertIsNone(again.found["rentalId"])
        await again.reconnect()
        self.fake.advance(31)
        await self.state("READY", again)
        self.assertEqual(len(self.fake.rentals), 1)

    async def test_unreachable_ukiyo_at_startup_never_allows_a_second_session(self):
        await self.ready()
        await self.quiet(self.session)
        before = self.file.read_text()
        again = self.new_session()
        with mock.patch.dict(os.environ, {"UKIYO_API_URL": "http://127.0.0.1:9"}):
            pass
        real = again._api
        again._api = mock.Mock(side_effect=OSError("network down"))
        await again.startup()
        again._api = real
        self.assertIsNotNone(again.found)                # the banner is up even though Ukiyo could not be reached
        with self.assertRaises(SessionError):
            await again.start(START, True)
        self.assertEqual((self.file.read_text(), len(self.fake.rentals)), (before, 1))
        fresh = self.new_session()                       # even a session object that never ran startup()
        with self.assertRaises(SessionError):
            await fresh.start(START, True)
        await again.reconnect()                          # connectivity is back: Reconnect works
        await self.state("READY", again)

    async def test_session_that_ended_while_closed_is_settled_not_stopped(self):
        await self.ready({**START, "budgetMinor": 19})
        await self.quiet(self.session)
        self.fake.advance(7200)
        again = self.new_session()
        await again.startup()
        await self.until(lambda: again.state == "IDLE" and again.last, s=again)
        self.assertEqual((again.last["chargedMinor"], again.last["chargeFinal"]), (19, True))
        self.assertNotIn("terminate", self.fake.counts)
        self.assertFalse(self.file.exists())

    async def test_other_live_rentals_are_listed_and_never_stopped(self):
        from ukiyo.api import UkiyoApi
        other = await UkiyoApi(token=self.account["token"]).rent("11111111-1111-4111-8111-111111111111", gpu_model="RTX3090",
                                                                 gpu_count=1, max_hourly_price_minor=40, budget_minor=50)
        await self.session.startup()
        self.assertEqual([r["rentalId"] for r in self.session.other_rentals], [other["rentalId"]])
        self.assertIsNone(self.session.found)
        self.assertNotIn("terminate", self.fake.counts)

    # ---- lost submit response ----
    async def test_lost_submit_response_with_the_job_present_continues(self):
        await self.ready()
        real, calls = self.session.comfy.submit, []

        async def submit_then_lose(prompt, prompt_id):
            calls.append(prompt_id)
            await real(prompt, prompt_id)
            raise ConnectionError("answer lost")

        self.session.comfy.submit = submit_then_lose
        run = await self.run_done(await self.session.run(graph(prefix="ukiyo_lost_present"), {"nodes": []}))
        self.assertEqual((run["phase"], len(calls), len(run["outputs"])), ("DONE", 1, 1))

    async def test_lost_submit_response_with_the_job_absent_submits_once_more(self):
        await self.ready()
        real, calls = self.session.comfy.submit, []

        async def lose_first(prompt, prompt_id):
            calls.append(prompt_id)
            if len(calls) == 1:
                raise ConnectionError("request lost")
            return await real(prompt, prompt_id)

        self.session.comfy.submit = lose_first
        run = await self.run_done(await self.session.run(graph(prefix="ukiyo_lost_absent"), {"nodes": []}))
        self.assertEqual((run["phase"], len(calls), len(set(calls))), ("DONE", 2, 1))

    # ---- failures while the GPU is being paid for ----
    async def test_runtime_failure_during_a_run_stops_the_session(self):
        from ukiyo.remote import RemoteError
        for label, breaker in (("upload", "upload_image"), ("polling", "job"), ("saving", "download")):
            with self.subTest(failure=label):
                self.fake.rentals.clear()
                self.fake.counts.pop("terminate", None)
                self.session = self.new_session()
                self.session.input_exists = lambda value: value == "photo.png"
                await self.ready()

                async def broken(*args, **kwargs):
                    raise RemoteError("BROKEN", f"{label} failed")

                setattr(self.session.comfy, breaker, broken)
                prompt = graph(prefix="ukiyo_fail_" + label)
                if label == "upload":
                    prompt["1"] = {"class_type": "LoadImage", "inputs": {"image": "photo.png"}}
                    prompt["2"]["inputs"]["images"] = ["1", 0]
                run_id = await self.session.run(prompt, {"nodes": []})
                run = next(r for r in self.session.runs if r["runId"] == run_id)
                await self.until(lambda: run["phase"] == "FAILED")
                await self.finish_stop()
                self.assertEqual((self.fake.counts["terminate"], self.rental()["status"]), (1, "TERMINATED"))
                self.assertIn(f"{label} failed", self.session.last["reason"])

    async def test_a_workflow_the_gpu_rejects_does_not_end_the_session(self):
        await self.ready()
        bad = graph()
        bad["1"]["inputs"]["width"] = "not a number"     # ComfyUI on the GPU answers with node errors
        run = await self.run_done(await self.session.run(bad, {"nodes": []}))
        self.assertEqual(run["phase"], "FAILED")
        await asyncio.sleep(0.3)
        self.assertEqual(self.session.state, "READY")    # the customer can fix the workflow and run again
        self.assertNotIn("terminate", self.fake.counts)

    async def test_stop_still_terminates_when_the_session_file_cannot_be_written(self):
        await self.ready()
        with mock.patch.object(self.session, "_save", side_effect=OSError(28, "No space left on device")):
            asyncio.create_task(self.session.stop("Stopped by you."))
            await self.finish_stop()
        self.assertEqual((self.fake.counts["terminate"], self.rental()["status"]), (1, "TERMINATED"))
        self.assertIs(self.session.last["chargeFinal"], True)

    async def test_stop_before_the_rental_id_is_known_survives_a_full_disk(self):
        self.fake.drop_next("rent")                      # accepted, answer lost: the id is not known yet
        await self.session.start(START, True)
        await self.until(lambda: self.fake.rentals)
        with mock.patch.object(self.session, "_save", side_effect=OSError(28, "No space left on device")):
            asyncio.create_task(self.session.stop("Stopped by you."))
            await self.finish_stop()
        self.assertEqual((self.fake.counts["terminate"], self.rental()["status"]), (1, "TERMINATED"))
        self.assertEqual(len(self.fake.rentals), 1)

    async def test_no_rent_request_is_sent_if_the_key_cannot_be_saved_first(self):
        with mock.patch.object(self.session, "_save", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                await self.session.start(START, True)
        await asyncio.sleep(0.2)
        self.assertNotIn("rent", self.fake.counts)
        await self.ready()                               # once the disk works again, a session can start

    async def test_bring_up_continues_when_later_saves_fail(self):
        real, calls = self.session._save, []

        def first_only():
            calls.append(1)
            if len(calls) > 1:
                raise OSError(28, "No space left on device")
            real()

        self.session._save = first_only
        await self.ready()
        asyncio.create_task(self.session.stop("Stopped by you."))
        await self.finish_stop()
        self.assertEqual((self.fake.counts["terminate"], self.rental()["status"]), (1, "TERMINATED"))

    async def test_idle_stop_still_fires_when_rental_reads_fail(self):
        await self.ready()
        real = self.session._api

        class NoReads:
            def __init__(self, api):
                self.api = api

            def __getattr__(self, name):
                return getattr(self.api, name)

            async def rental(self, rental_id):
                from ukiyo.api import ApiError
                if reads_fail["on"]:
                    raise ApiError(503, "UNAVAILABLE", "try later")
                return await self.api.rental(rental_id)

        reads_fail = {"on": True}
        self.session._api = lambda: NoReads(real())
        await asyncio.sleep(0.3)
        self.assertEqual(self.session.state, "READY")    # failed reads alone never stop a healthy session
        self.session.last_activity = time.time() - 11 * 60
        await self.state("STOPPING")
        self.assertIn("idle", self.session.message)
        await self.until(lambda: self.fake.counts.get("terminate", 0) >= 1)   # terminate was sent despite the failed reads
        reads_fail["on"] = False
        await self.finish_stop()

    # ---- run refusals ----
    async def test_run_needs_a_session_and_a_clean_preflight(self):
        with self.assertRaises(SessionError):
            await self.session.run(graph(), {"nodes": []})
        await self.ready()
        bad = graph()
        bad["9"] = {"class_type": "SaveImageWebsocket", "inputs": {}}
        run = await self.run_done(await self.session.run(bad, {"nodes": []}))
        self.assertEqual(run["phase"], "FAILED")
        self.assertIn("custom node", run["message"])
        self.assertIsNone(run["promptId"])               # nothing was sent to the GPU

    async def test_input_image_is_uploaded_and_renamed_in_a_copy(self):
        from PIL import Image
        photo = Path(self.home.name) / "photo.png"
        Image.new("RGB", (32, 32), (10, 200, 30)).save(photo)
        self.session.input_exists = lambda value: value == "photo.png"
        self.session.input_path = lambda value: str(photo)
        await self.ready()
        prompt = {"1": {"class_type": "LoadImage", "inputs": {"image": "photo.png"}},
                  "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "ukiyo_input"}}}
        run = await self.run_done(await self.session.run(prompt, {"nodes": []}))
        self.assertEqual(run["phase"], "DONE", run["message"])
        self.assertEqual(prompt["1"]["inputs"]["image"], "photo.png")     # the customer's graph is untouched
        saved = self.out / run["outputs"][0]["subfolder"] / run["outputs"][0]["filename"]
        self.assertEqual(Image.open(saved).convert("RGB").getpixel((5, 5)), (10, 200, 30))

    # ---- rc3: custom node packs and local models ----
    PACK = {"name": "fake-pack", "path": "/local/custom_nodes/fake-pack"}

    async def pack_session(self, loaded=("EmptyImage", "SaveImage"), sync=None, pending=True):
        """A ready session whose EmptyImage node counts as coming from a custom pack; the copy is faked."""
        self.session.node_modules = {**MODULES, "EmptyImage": "custom_nodes.fake-pack"}
        self.session.pack_of = lambda module: self.PACK if module == "custom_nodes.fake-pack" else None
        await self.ready()
        self.session.access, self.session.python_path = {"fake": True}, "/venv/main/bin/python"
        seen = {"sync": [], "phases": []}

        async def fake_sync(access, python_path, packs, synced):
            seen["sync"].append((access, python_path, [p["name"] for p in packs]))
            if sync:
                return await sync()
            synced["fake-pack"] = "f1"
            return []

        async def names():
            return set(loaded)

        self.session.comfy.node_names = names
        publish = self.session.publish
        self.session.publish = lambda: (seen["phases"].extend(r["phase"] for r in self.session.runs[:1]), publish())[1]
        for patch in (mock.patch.object(session_module.remote, "sync_packs", fake_sync),
                      mock.patch.object(session_module.remote, "pending_packs",
                                        lambda packs, synced: [p for p in packs if p["name"] not in synced] if pending else [])):
            patch.start()
            self.addCleanup(patch.stop)
        return seen

    async def test_custom_node_pack_is_installed_then_the_workflow_runs(self):
        seen = await self.pack_session()
        run = await self.run_done(await self.session.run(graph(prefix="ukiyo_pack"), {"nodes": []}))
        self.assertEqual(run["phase"], "DONE", run["message"])
        self.assertEqual(seen["sync"], [({"fake": True}, "/venv/main/bin/python", ["fake-pack"])])
        self.assertIn("INSTALLING NODES", seen["phases"])
        seen["phases"].clear()
        run = await self.run_done(await self.session.run(graph(prefix="ukiyo_pack"), {"nodes": []}))
        self.assertEqual(run["phase"], "DONE", run["message"])
        self.assertNotIn("INSTALLING NODES", seen["phases"])          # already on the GPU: no second install
        self.assertEqual(self.session.state, "READY")

    async def test_pack_the_gpu_cannot_load_fails_the_run_and_keeps_the_session(self):
        async def notes():
            self.session.synced["fake-pack"] = "f1"
            return ["fake-pack: installing its requirements failed: no matching distribution"]
        await self.pack_session(loaded=("SaveImage",), sync=notes)
        run = await self.run_done(await self.session.run(graph(), {"nodes": []}))
        self.assertEqual(run["phase"], "FAILED")
        self.assertIn("EmptyImage", run["message"])
        self.assertIn("no matching distribution", run["message"])
        self.assertIsNone(run["promptId"])
        self.assertEqual((self.session.state, self.fake.counts.get("terminate")), ("READY", None))

    async def test_pack_copy_that_breaks_stops_the_session(self):
        from ukiyo.remote import RemoteError
        async def broken():
            raise RemoteError("PACK_FAILED", "Copying the custom node pack failed")
        await self.pack_session(sync=broken)
        run = await self.run_done(await self.session.run(graph(), {"nodes": []}))
        self.assertEqual(run["phase"], "FAILED")
        await self.finish_stop()
        self.assertIn("Copying the custom node pack failed", self.session.last["reason"])

    async def test_new_pack_waits_for_a_run_that_is_under_way(self):
        await self.pack_session()
        self.session.synced["fake-pack"] = "f1"
        self.session.runs.insert(0, {"runId": "other", "phase": "RUNNING", "prepared": True, "startedAt": 0, "endedAt": None,
                                     "message": None, "outputs": [], "promptId": "x"})
        self.session.synced.clear()
        run = await self.run_done(await self.session.run(graph(), {"nodes": []}))
        self.assertEqual(run["phase"], "FAILED")
        self.assertIn("when the current run has finished", run["message"])
        self.assertEqual(self.session.state, "READY")

    async def test_no_run_reaches_the_gpu_while_custom_nodes_are_being_installed(self):
        # Found by the independent verifier: a core-only run must not be queued between the
        # "nothing else is running" check and the restart of the rental's ComfyUI.
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow():
            entered.set()
            await release.wait()
            self.session.synced["fake-pack"] = "f1"
            return []

        await self.pack_session(sync=slow)
        first = await self.session.run(graph(prefix="ukiyo_pack_first"), {"nodes": []})
        await asyncio.wait_for(entered.wait(), 10)
        self.session.node_modules = MODULES                           # the second workflow is core nodes only
        second = await self.session.run(graph(prefix="ukiyo_core_second"), {"nodes": []})
        waiting = next(r for r in self.session.runs if r["runId"] == second)
        await asyncio.sleep(0.5)
        self.assertEqual((waiting["phase"], waiting["promptId"], waiting.get("prepared")), ("CHECKING", None, None))
        release.set()
        self.assertEqual((await self.run_done(first))["phase"], "DONE")
        self.assertEqual((await self.run_done(second))["phase"], "DONE")

    async def upload_session(self, upload):
        self.session.model_file = lambda name, value: ({"directory": "loras", "path": "/local/models/loras/" + value, "size": 3 * 1024 ** 3}
                                                       if value == "ukiyo_upload" else None)
        await self.ready()
        self.session.access = {"fake": True}
        patch = mock.patch.object(session_module.remote, "upload_models", upload)
        patch.start()
        self.addCleanup(patch.stop)

    async def test_local_model_is_uploaded_once_with_progress(self):
        calls, messages = [], []

        async def upload(access, files, progress):
            calls.append([(f["directory"], f["name"], f["size"]) for f in files])
            self.session.runs[0]["phase"] == "UPLOADING MODELS" and messages.append(self.session.runs[0]["message"])
            progress(1024 ** 3, 3 * 1024 ** 3)
            messages.append(self.session.runs[0]["message"])

        await self.upload_session(upload)
        prompt = graph(prefix="ukiyo_upload")
        self.assertEqual(self.session.check(prompt, {"nodes": []})["uploadBytes"], 3 * 1024 ** 3)
        run = await self.run_done(await self.session.run(prompt, {"nodes": []}))
        self.assertEqual(run["phase"], "DONE", run["message"])
        self.assertEqual(calls, [[("loras", "ukiyo_upload", 3 * 1024 ** 3)]])
        self.assertEqual(messages, ["0.0 of 3.0 GB. Upload time is billed.", "1.0 of 3.0 GB. Upload time is billed."])
        self.assertEqual(self.session.check(prompt, {"nodes": []})["uploadBytes"], 0)
        run = await self.run_done(await self.session.run(prompt, {"nodes": []}))
        self.assertEqual((run["phase"], len(calls)), ("DONE", 1))      # already on the GPU: not sent again

    async def test_model_too_large_for_the_gpu_disk_fails_the_run_and_keeps_the_session(self):
        from ukiyo.remote import RemoteError
        async def upload(access, files, progress):
            raise RemoteError("MODELS_TOO_LARGE", "These models need 3.0 GB, but the GPU has 1.0 GB of disk free.")
        await self.upload_session(upload)
        run = await self.run_done(await self.session.run(graph(prefix="ukiyo_upload"), {"nodes": []}))
        self.assertEqual(run["phase"], "FAILED")
        self.assertIn("3.0 GB", run["message"])
        self.assertEqual((self.session.state, self.fake.counts.get("terminate")), ("READY", None))

    async def test_upload_that_breaks_stops_the_session(self):
        from ukiyo.remote import RemoteError
        async def upload(access, files, progress):
            raise RemoteError("UPLOAD_FAILED", "Uploading the model failed")
        await self.upload_session(upload)
        run = await self.run_done(await self.session.run(graph(prefix="ukiyo_upload"), {"nodes": []}))
        self.assertEqual(run["phase"], "FAILED")
        await self.finish_stop()
        self.assertIn("Uploading the model failed", self.session.last["reason"])


if __name__ == "__main__":
    unittest.main()
