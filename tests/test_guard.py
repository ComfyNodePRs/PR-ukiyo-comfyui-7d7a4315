import json
import os
import tempfile
import types
from unittest import mock
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from ukiyo import routes
from ukiyo.session import Session

from fake_ukiyo import FakeUkiyo


class GuardRouteTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        # Built routes call the Ukiyo API; point them at the fake and an empty home.
        self.fake = FakeUkiyo()
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.home.name, "UKIYO_API_URL": await self.fake.start()})
        env.start()
        self.addCleanup(env.stop)
        self.addAsyncCleanup(self.fake.stop)
        routes._offers_cache["at"] = None
        routes.set_session(Session(node_modules={}, input_exists=lambda value: False, input_path=str,
                                   output_dir=self.home.name))
        self.addCleanup(routes.set_session, None)
        app = web.Application()
        app.add_routes(routes.add_routes(web.RouteTableDef()))
        self.client = TestClient(TestServer(app))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()

    async def test_loopback_with_header_is_allowed(self):
        r = await self.client.get("/ukiyo/v1/state", headers={"X-Ukiyo-Local": "1"})
        self.assertEqual(r.status, 200)
        body = await r.json()
        self.assertEqual(body["data"]["session"]["state"], "IDLE")
        self.assertEqual(body["data"]["account"], {"connected": False})

    async def assertForbidden(self, r):
        self.assertEqual(r.status, 403)
        self.assertEqual(r.content_type, "application/json")
        error = (await r.json())["error"]
        self.assertEqual(error["code"], "FORBIDDEN")
        self.assertTrue(error["message"])

    async def test_missing_header_is_refused(self):
        await self.assertForbidden(await self.client.get("/ukiyo/v1/state"))
        await self.assertForbidden(await self.client.get("/ukiyo/v1/state", headers={"X-Ukiyo-Local": "0"}))

    async def test_mutating_text_plain_is_refused(self):
        r = await self.client.post("/ukiyo/v1/session/start", data="{}",
                                   headers={"X-Ukiyo-Local": "1", "Content-Type": "text/plain"})
        await self.assertForbidden(r)

    async def test_frozen_route_list(self):
        self.assertEqual(routes.ROUTES, [
            ("GET", "/state", False),
            ("GET", "/terms", False),
            ("POST", "/account/signup", True),
            ("POST", "/topups", True),
            ("POST", "/preflight", True),
            ("POST", "/session/start", True),
            ("POST", "/session/stop", True),
            ("POST", "/session/reconnect", True),
            ("POST", "/run", True),
            ("POST", "/run/{runId}/cancel", True),
        ])

    async def test_every_route_is_guarded_and_unbuilt_ones_say_so(self):
        ok = {"X-Ukiyo-Local": "1"}
        for method, path, mutating in routes.ROUTES:
            url = "/ukiyo/v1" + path.replace("{runId}", "r1")
            with self.subTest(route=method + " " + path):
                await self.assertForbidden(await self.client.request(method, url))
                if mutating:
                    plain = dict(ok, **{"Content-Type": "text/plain"})
                    await self.assertForbidden(await self.client.request(method, url, data="{}", headers=plain))
                r = await self.client.request(method, url, headers=ok, **({"json": {}} if mutating else {}))
                if (method, path) in routes.HANDLERS:
                    self.assertNotEqual(r.status, 501)
                    self.assertLess(r.status, 500)
                    self.assertIn("data" if r.status < 300 else "error", await r.json())
                else:
                    self.assertEqual(r.status, 501)
                    self.assertEqual((await r.json())["error"]["code"], "NOT_BUILT")


class GuardPeerTest(unittest.TestCase):
    def request(self, remote):
        return types.SimpleNamespace(remote=remote, headers={"X-Ukiyo-Local": "1"},
                                     content_type="application/json")

    def test_non_loopback_peer_is_refused(self):
        for remote in ("192.168.1.20", "10.0.0.5", "203.0.113.9", None, "not-an-address"):
            with self.assertRaises(web.HTTPForbidden) as caught:
                routes.guard(self.request(remote), mutating=False)
            self.assertEqual(json.loads(caught.exception.text)["error"]["code"], "FORBIDDEN")

    def test_loopback_peer_is_allowed(self):
        for remote in ("127.0.0.1", "::1"):
            routes.guard(self.request(remote), mutating=True)


if __name__ == "__main__":
    unittest.main()
