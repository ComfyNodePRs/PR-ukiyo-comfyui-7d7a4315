import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from ukiyo import routes
from ukiyo.session import Session

from fake_ukiyo import FakeUkiyo, TERMS

HEADERS = {"X-Ukiyo-Local": "1"}


class AccountTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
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
        self.addAsyncCleanup(self.client.close)
        self.login = Path(self.home.name) / ".ukiyo" / "credentials.json"
        self.bodies = []

    async def call(self, method, path, body=None):
        r = await self.client.request(method, "/ukiyo/v1" + path, headers=HEADERS,
                                      **({} if body is None else {"json": body}))
        text = await r.text()
        self.bodies.append(text)
        return r.status, json.loads(text)

    def signup_body(self, **changes):
        body = {"termsVersion": TERMS["version"], "termsSha256": TERMS["sha256"], "accepted": True,
                "budgetLimitMinor": 1000}
        body.update(changes)
        return body

    def tokens(self):
        return [account["token"] for account in self.fake.accounts.values()]

    async def test_terms(self):
        status, body = await self.call("GET", "/terms")
        self.assertEqual((status, body["data"]), (200, TERMS))

    async def test_state_without_login(self):
        status, body = await self.call("GET", "/state")
        self.assertEqual(status, 200)
        self.assertEqual(body["data"]["account"], {"connected": False})
        self.assertIsNone(body["data"]["balance"])
        self.assertEqual(len(body["data"]["offers"]), 3)

    async def test_offers_are_cached_for_30_seconds(self):
        await self.call("GET", "/state")
        await self.call("GET", "/state")
        self.assertEqual(self.fake.counts["offers"], 1)
        routes._offers_cache["at"] -= 31
        await self.call("GET", "/state")
        self.assertEqual(self.fake.counts["offers"], 2)

    async def test_signup_writes_a_private_login_file(self):
        status, body = await self.call("POST", "/account/signup", self.signup_body())
        self.assertEqual(status, 201)
        account = body["data"]["account"]
        self.assertEqual((account["connected"], account["canRent"], account["remainingBudgetMinor"]), (True, True, 1000))
        self.assertEqual(self.login.stat().st_mode & 0o777, 0o600)
        saved = json.loads(self.login.read_text())
        self.assertEqual(sorted(saved), ["apiUrl", "keyId", "token"])
        self.assertEqual(saved["token"], self.tokens()[0])
        self.assertEqual(self.fake.bodies["signup"][-1]["budgetLimitMinor"], 1000)
        self.assertFalse((self.login.parent / "comfyui-signup.json").exists())
        status, body = await self.call("GET", "/state")
        self.assertEqual(body["data"]["account"]["keyId"], saved["keyId"])
        self.assertEqual(body["data"]["balance"]["availableMinor"], 0)

    async def test_signup_needs_explicit_acceptance_and_a_customer_limit(self):
        for change in ({"accepted": False}, {"accepted": "yes"}, {"budgetLimitMinor": None},
                       {"budgetLimitMinor": 499}, {"budgetLimitMinor": "1000"}, {"budgetLimitMinor": True}):
            status, _ = await self.call("POST", "/account/signup", self.signup_body(**change))
            self.assertEqual(status, 400, change)
        self.assertEqual(self.fake.counts, {})
        self.assertFalse(self.login.exists())

    async def test_wrong_terms_hash_is_refused_before_any_signup_request(self):
        for change in ({"termsSha256": "b" * 64}, {"termsVersion": "2020-01-01"}):
            status, body = await self.call("POST", "/account/signup", self.signup_body(**change))
            self.assertEqual((status, body["error"]["code"]), (409, "TERMS_CHANGED"))
        self.assertNotIn("signup", self.fake.counts)
        self.assertEqual(self.fake.accounts, {})
        self.assertFalse(self.login.exists())

    async def test_dropped_signup_response_leaves_exactly_one_account(self):
        self.fake.drop_next("signup")
        status, body = await self.call("POST", "/account/signup", self.signup_body())
        self.assertEqual(body["error"]["code"], "NETWORK_ERROR")
        self.assertFalse(self.login.exists())
        pending = self.login.parent / "comfyui-signup.json"
        key = json.loads(pending.read_text())["idempotencyKey"]
        self.assertEqual(self.fake.idempotent_keys("signup"), [key])
        # A retry with a different limit is refused locally, not sent as a second signup.
        status, body = await self.call("POST", "/account/signup", self.signup_body(budgetLimitMinor=2000))
        self.assertEqual((status, body["error"]["code"]), (409, "SIGNUP_PENDING"))
        self.assertEqual(self.fake.counts["signup"], 1)
        # The retry reuses the saved key. Ukiyo never returns the secret twice, so the
        # customer is told the truth and no second account is created.
        status, body = await self.call("POST", "/account/signup", self.signup_body())
        self.assertEqual((status, body["error"]["code"]), (409, "SIGNUP_LOST"))
        self.assertEqual(len(self.fake.accounts), 1)
        self.assertEqual(self.fake.keys_received("signup"), [key, key])
        self.assertFalse(self.login.exists())
        self.assertFalse(pending.exists())

    async def test_existing_login_is_never_overwritten(self):
        await self.call("POST", "/account/signup", self.signup_body())
        before = self.login.read_bytes()
        status, body = await self.call("POST", "/account/signup", self.signup_body())
        self.assertEqual((status, body["error"]["code"]), (409, "ALREADY_CONNECTED"))
        self.assertEqual(self.login.read_bytes(), before)
        self.assertEqual(len(self.fake.accounts), 1)

    async def test_topup(self):
        status, body = await self.call("POST", "/topups", {"amountMinor": 500})
        self.assertEqual((status, body["error"]["code"]), (401, "NOT_CONNECTED"))
        await self.call("POST", "/account/signup", self.signup_body())
        for amount in (499, 0, -500, "500", None, 5.5):
            status, body = await self.call("POST", "/topups", {"amountMinor": amount})
            self.assertEqual((status, body["error"]["code"]), (400, "INVALID_AMOUNT"), amount)
        self.assertNotIn("topups", self.fake.counts)
        status, body = await self.call("POST", "/topups", {"amountMinor": 500})
        self.assertEqual(status, 201)
        self.assertTrue(body["data"]["checkoutUrl"].startswith("https://checkout.stripe.com/"))
        self.assertEqual(sorted(body["data"]), ["checkoutUrl", "expiresAt"])
        self.fake.pay_topup(next(iter(self.fake.topups)))
        status, body = await self.call("GET", "/state")
        self.assertEqual(body["data"]["balance"]["availableMinor"], 500)

    async def test_non_stripe_checkout_url_is_refused(self):
        await self.call("POST", "/account/signup", self.signup_body())
        for prefix in ("https://evil.example/pay/", "http://checkout.stripe.com/", "https://checkout.stripe.com.evil.example/"):
            self.fake.checkout_prefix = prefix
            status, body = await self.call("POST", "/topups", {"amountMinor": 500})
            self.assertEqual((status, body["error"]["code"]), (502, "BAD_CHECKOUT_URL"))
            self.assertNotIn(prefix, self.bodies[-1])

    async def test_a_token_echoed_inside_a_successful_answer_never_leaves(self):
        await self.call("POST", "/account/signup", self.signup_body())
        token = self.tokens()[0]
        account = next(iter(self.fake.accounts.values()))
        # 1. a top-up link carrying the token
        self.fake.checkout_prefix = "https://checkout.stripe.com/c/pay/" + token + "/"
        status, body = await self.call("POST", "/topups", {"amountMinor": 500})
        self.assertEqual((status, body["error"]["code"]), (502, "UPSTREAM_ECHOED_SECRET"))
        # 2. an offer carrying the token
        routes._offers_cache["at"] = None
        self.fake.offers[0]["note"] = token
        status, body = await self.call("GET", "/state")
        self.assertEqual((status, body["error"]["code"]), (502, "UPSTREAM_ECHOED_SECRET"))
        del self.fake.offers[0]["note"]
        routes._offers_cache["at"] = None
        # 3. the key id replaced by the token
        account["keyId"] = token
        status, body = await self.call("GET", "/state")
        self.assertEqual((status, body["error"]["code"]), (502, "UPSTREAM_ECHOED_SECRET"))
        # 4. an error message carrying the token
        self.fake.fail_next("me", 400, "ECHO")
        self.fake._fail["me"] = (400, "bad " + token)
        status, body = await self.call("GET", "/state")
        self.assertEqual(status, 400)

    async def test_error_responses_never_echo_a_token_shaped_value(self):
        fake_token = "uk_0123456789ab." + "Z" * 32
        routes.set_session(Session(node_modules={}, input_exists=lambda value: False, input_path=str, output_dir=self.home.name))
        workflow = {"output": {"1": {"class_type": fake_token, "inputs": {}}}, "workflow": {"nodes": []}}
        for path in ("/run", "/preflight"):
            r = await self.client.post("/ukiyo/v1" + path, json=workflow, headers=HEADERS)
            text = await r.text()
            self.assertNotIn(fake_token, text, path)
            self.assertIn(r.status, (422, 502), path)

    async def test_older_prepaid_account_cannot_rent(self):
        await self.call("POST", "/account/signup", self.signup_body())
        self.fake.billing_model = "LEGACY_PREPAID"
        status, body = await self.call("GET", "/state")
        self.assertEqual(body["data"]["account"]["billingModel"], "LEGACY_PREPAID")
        self.assertIs(body["data"]["account"]["canRent"], False)

    async def test_unsafe_login_file_is_reported_not_used(self):
        await self.call("POST", "/account/signup", self.signup_body())
        os.chmod(self.login, 0o644)
        status, body = await self.call("GET", "/state")
        self.assertEqual((status, body["error"]["code"]), (409, "LOGIN_FILE_REFUSED"))

    async def asyncTearDown(self):
        # No response body ever contains a token.
        for token in self.tokens():
            for text in self.bodies:
                self.assertNotIn(token, text)


if __name__ == "__main__":
    unittest.main()
