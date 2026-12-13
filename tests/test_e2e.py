"""Step 9: the whole product with no GPU and no money.

A fake Ukiyo API (in this process, real-time clock), a real local ComfyUI with the
extension loaded (its own process, port 8190, listening on every interface so a
foreign request can be tried), and comfy-guest on 8189 standing in for the rental,
reached through a small proxy that can lose an answer.
"""
import asyncio
import json
import os
import signal
import socket
import subprocess
import tempfile
import time
import unittest
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer

from ukiyo import creds

from fake_ukiyo import FakeUkiyo

DEV = Path(os.environ.get("UKIYO_DEV") or Path.home() / "Documents" / "ukiyo-comfyui-dev")
CHECKOUT = Path(__file__).resolve().parents[1]      # the extension under test is the one these tests live in
PORT, GUEST = 8190, "http://127.0.0.1:8189"
BASE = f"http://127.0.0.1:{PORT}"
LOCAL = {"X-Ukiyo-Local": "1"}
START = {"gpuModel": "RTX4090", "gpuCount": 1, "maxHourlyPriceMinor": 76, "budgetMinor": 100, "idleMinutes": 10}


def setUpModule():
    subprocess.run(["bash", str(Path(__file__).with_name("dev_servers.sh")), "start", "guest"],
                   check=True, capture_output=True, timeout=240, env={**os.environ, "UKIYO_DEV": str(DEV)})


def graph(prefix, batch=1, size=64):
    return {"1": {"class_type": "EmptyImage", "inputs": {"width": size, "height": size, "batch_size": batch, "color": 255}},
            "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": prefix}}}


def lan_address():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        probe.connect(("192.0.2.1", 9))        # no packet is sent; this only picks the outgoing interface
        return probe.getsockname()[0]


class EndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "home"
        self.home.mkdir()
        self.fake = FakeUkiyo()
        self.fake.realtime, self.fake._clock = True, 0.0
        self.fake.provision_seconds, self.fake.terminate_seconds, self.fake.settle_seconds = 2, 1, 2
        self.api_url = await self.fake.start()
        self.addAsyncCleanup(self.fake.stop)
        self.account = self.fake.add_account(balance_minor=500)
        ukiyo = self.home / ".ukiyo"
        ukiyo.mkdir(mode=0o700)
        fd = os.open(ukiyo / "credentials.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, json.dumps({"apiUrl": creds.api_origin(self.api_url), "token": self.account["token"],
                                 "keyId": self.account["keyId"]}).encode())
        os.close(fd)
        # The proxy in front of the stand-in rental; it can lose the answer to the next POST /prompt.
        self.lose_next_prompt_answer = False
        self.prompts_forwarded = 0
        self.proxy = TestServer(self.proxy_app())
        await self.proxy.start_server()
        self.addAsyncCleanup(self.proxy.close)
        self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        self.addAsyncCleanup(self.http.close)
        self.process = None
        self.addCleanup(self.kill)
        await self.launch()

    def proxy_app(self):
        async def forward(request):
            body = await request.read()
            headers = {k: v for k, v in request.headers.items() if k.lower() in ("content-type",)}
            async with aiohttp.ClientSession() as session:
                async with session.request(request.method, GUEST + request.path_qs, data=body, headers=headers) as upstream:
                    data = await upstream.read()
                    if request.method == "POST" and request.path == "/prompt":
                        self.prompts_forwarded += 1
                        if self.lose_next_prompt_answer:
                            self.lose_next_prompt_answer = False
                            request.transport.close()
                            return web.Response()
                    return web.Response(status=upstream.status, body=data, content_type=upstream.content_type)

        app = web.Application(client_max_size=64 * 1024 * 1024)
        app.router.add_route("*", "/{tail:.*}", forward)
        return app

    async def launch(self):
        env = {"PATH": os.environ["PATH"], "HOME": str(self.home), "UKIYO_API_URL": self.api_url,
               "UKIYO_TEST_REMOTE": f"http://127.0.0.1:{self.proxy.port}"}
        # ComfyUI runs from the pinned reference source, but every folder it uses, including
        # custom_nodes, is a fresh one holding only THIS checkout of the extension.
        base = Path(self.tmp.name) / "base"
        for folder in ("custom_nodes", "output", "user", "input", "models"):
            (base / folder).mkdir(parents=True, exist_ok=True)
        link = base / "custom_nodes" / "ukiyo-comfyui"
        if not link.exists():
            link.symlink_to(CHECKOUT, target_is_directory=True)
        self.log = open(Path(self.tmp.name) / "comfy.log", "ab")
        self.process = subprocess.Popen(
            [str(DEV / "venv" / "bin" / "python"), "main.py", "--listen", "0.0.0.0", "--port", str(PORT),
             "--disable-auto-launch", "--base-directory", str(base)],
            cwd=DEV / "ComfyUI", env=env, stdout=self.log, stderr=subprocess.STDOUT)
        for _ in range(240):
            try:
                async with self.http.get(BASE + "/system_stats") as r:
                    if r.status == 200:
                        # The running extension is this checkout's: its served panel file is byte-identical.
                        async with self.http.get(BASE + "/extensions/ukiyo-comfyui/ukiyo.js") as served:
                            self.assertEqual(await served.read(), (CHECKOUT / "web" / "ukiyo.js").read_bytes())
                        return
            except aiohttp.ClientError:
                pass
            self.assertIsNone(self.process.poll(), "local ComfyUI exited")
            await asyncio.sleep(0.5)
        self.fail("local ComfyUI did not start")

    def kill(self):
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGKILL)       # kill -9: no shutdown hook runs
            self.process.wait()
        self.log.close()

    async def call(self, method, path, body=None, headers=LOCAL, base=BASE):
        kwargs = {"headers": dict(headers)}
        if body is not None:
            kwargs["json"] = body
        async with self.http.request(method, base + "/ukiyo/v1" + path, **kwargs) as r:
            text = await r.text()
            try:
                return r.status, json.loads(text)
            except ValueError:
                return r.status, text

    async def session(self):
        return (await self.call("GET", "/state"))[1]["data"]["session"]

    async def until_state(self, *names, seconds=60):
        deadline = time.time() + seconds
        while time.time() < deadline:
            session = await self.session()
            if session["state"] in names:
                return session
            await asyncio.sleep(0.3)
        self.fail(f"timed out waiting for {names}: {session}")

    async def until_run(self, run_id, seconds=90):
        deadline = time.time() + seconds
        while time.time() < deadline:
            runs = (await self.call("GET", "/state"))[1]["data"]["runs"]
            run = next(r for r in runs if r["runId"] == run_id)
            if run["phase"] in ("DONE", "FAILED", "CANCELLED"):
                return run
            await asyncio.sleep(0.3)
        self.fail("run did not finish")

    async def stop_and_settle(self):
        status, _ = await self.call("POST", "/session/stop", {})
        self.assertEqual(status, 200)
        deadline = time.time() + 60
        while time.time() < deadline:
            session = await self.session()
            if session["state"] == "IDLE" and not session["found"]:
                return session
            await asyncio.sleep(0.3)
        self.fail(f"stop did not settle: {session}")

    def assert_every_rental_terminated(self, expected):
        views = [self.fake._view(r) for r in self.fake.rentals.values()]
        self.assertEqual(len(views), expected)
        self.assertEqual([v["status"] for v in views], ["TERMINATED"] * expected)
        self.assertGreaterEqual(self.fake.counts.get("terminate", 0), expected)

    # 1 ------------------------------------------------------------------
    async def test_1_double_click_on_start_makes_one_rental(self):
        results = await asyncio.gather(self.call("POST", "/session/start", START), self.call("POST", "/session/start", START))
        self.assertEqual(sorted(status for status, _ in results), [201, 409])
        await self.until_state("READY")
        self.assertEqual(len(self.fake.rentals), 1)
        last = (await self.stop_and_settle())["last"]
        self.assertIs(last["chargeFinal"], True)
        self.assert_every_rental_terminated(1)

    # 2 ------------------------------------------------------------------
    async def test_2_lost_rental_response_is_one_rental(self):
        self.fake.drop_next("rent")
        self.assertEqual((await self.call("POST", "/session/start", START))[0], 201)
        await self.until_state("READY")
        keys = self.fake.keys_received("rent")
        self.assertEqual((len(self.fake.rentals), len(set(keys))), (1, 1))
        self.assertGreaterEqual(len(keys), 2)
        self.assertEqual(self.fake.bodies["rent"][0], self.fake.bodies["rent"][-1])
        await self.stop_and_settle()
        self.assert_every_rental_terminated(1)

    # 3 ------------------------------------------------------------------
    async def test_3_lost_prompt_response_is_not_rendered_twice(self):
        await self.call("POST", "/session/start", START)
        await self.until_state("READY")
        prefix = "e2e_" + uuid.uuid4().hex[:10]
        self.lose_next_prompt_answer = True
        status, body = await self.call("POST", "/run", {"output": graph(prefix), "workflow": {"nodes": []}})
        self.assertEqual(status, 201)
        run = await self.until_run(body["data"]["runId"])
        self.assertEqual((run["phase"], len(run["outputs"])), ("DONE", 1))
        self.assertEqual(self.prompts_forwarded, 1)        # the job existed, so it was not submitted again
        rendered = list((DEV / "guest" / "output").glob(prefix + "_*.png"))
        self.assertEqual(len(rendered), 1)
        saved = Path(self.tmp.name) / "base" / "output" / run["outputs"][0]["filename"]
        self.assertEqual(saved.read_bytes()[:4], b"\x89PNG")
        await self.stop_and_settle()
        self.assert_every_rental_terminated(1)

    # 4 ------------------------------------------------------------------
    async def test_4_stop_during_provisioning(self):
        self.fake.provision_seconds = 30
        await self.call("POST", "/session/start", START)
        await self.until_state("PROVISIONING")
        last = (await self.stop_and_settle())["last"]
        self.assertEqual((last["chargedMinor"], last["chargeFinal"]), (0, True))
        self.assert_every_rental_terminated(1)

    # 5 ------------------------------------------------------------------
    async def test_5_kill_minus_9_mid_run_then_restart(self):
        await self.call("POST", "/session/start", START)
        await self.until_state("READY")
        status, body = await self.call("POST", "/run", {"output": graph("e2e_kill", batch=48, size=1536), "workflow": {"nodes": []}})
        self.assertEqual(status, 201)
        await self.until_state("RUNNING")
        self.kill()                                        # no shutdown hook: the rental is still alive
        self.assertEqual(self.fake._view(next(iter(self.fake.rentals.values())))["status"], "ACTIVE")
        self.assertNotIn("terminate", self.fake.counts)
        await self.launch()
        session = await self.session()
        self.assertEqual(session["state"], "IDLE")
        self.assertEqual(session["found"]["rentalId"], next(iter(self.fake.rentals)))   # the banner: Reconnect or Stop
        self.assertEqual((await self.call("POST", "/session/start", START))[0], 409)   # no second rental
        last = (await self.stop_and_settle())["last"]
        self.assertIs(last["chargeFinal"], True)
        self.assert_every_rental_terminated(1)

    # 6 ------------------------------------------------------------------
    async def test_6_foreign_requests_are_refused(self):
        foreign = f"http://{lan_address()}:{PORT}"
        self.assertNotIn("127.", foreign)
        async with self.http.get(foreign + "/system_stats") as r:
            self.assertEqual(r.status, 200)                # ComfyUI itself answers on the network
        for method, path, body in (("GET", "/state", None), ("POST", "/session/start", START), ("POST", "/session/stop", {})):
            status, answer = await self.call(method, path, body, base=foreign)
            self.assertEqual((status, answer["error"]["code"]), (403, "FORBIDDEN"), path)
        for extra in ({"Sec-Fetch-Site": "cross-site"}, {"Origin": "https://evil.example"}):
            for method, path, body in (("GET", "/state", None), ("POST", "/session/start", START)):
                status, _ = await self.call(method, path, body, headers={**LOCAL, **extra})
                self.assertEqual(status, 403, (extra, path))
        status, _ = await self.call("POST", "/session/start", START, headers={})   # the header is missing
        self.assertEqual(status, 403)
        self.assertEqual(self.fake.rentals, {})
        self.assertNotIn("rent", self.fake.counts)

    # 7 ------------------------------------------------------------------
    async def test_7_omitted_budget_sends_nothing(self):
        body = {k: v for k, v in START.items() if k != "budgetMinor"}
        for attempt in (body, {**START, "budgetMinor": None}, {**START, "budgetMinor": 0}):
            status, answer = await self.call("POST", "/session/start", attempt)
            self.assertEqual((status, answer["error"]["code"]), (400, "INVALID_SESSION"))
        self.assertNotIn("rent", self.fake.counts)
        self.assertEqual(self.fake.rentals, {})
        self.assertEqual((await self.session())["state"], "IDLE")


if __name__ == "__main__":
    unittest.main()
