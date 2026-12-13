import logging
import unittest

from ukiyo.api import ApiError, UkiyoApi

from fake_ukiyo import FAKE_PRIVATE_KEY, FakeUkiyo


class ApiTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeUkiyo()
        self.url = await self.fake.start()
        self.account = self.fake.add_account(balance_minor=500)
        self.api = UkiyoApi(self.url, self.account["token"])
        self.logs = []
        handler = logging.Handler()
        handler.emit = lambda record: self.logs.append(record.getMessage())
        logging.getLogger().addHandler(handler)
        self.addCleanup(logging.getLogger().removeHandler, handler)

    async def asyncTearDown(self):
        await self.fake.stop()

    def rent(self, idem="k1", **changes):
        args = dict(gpu_model="RTX4090", gpu_count=1, max_hourly_price_minor=76, budget_minor=100)
        args.update(changes)
        return self.api.rent(idem, **args)

    async def test_public_reads_send_no_token(self):
        self.assertEqual((await self.api.terms())["version"], "2026-10-10")
        self.assertEqual(len(await self.api.offers()), 3)
        self.assertEqual(self.fake.auth_headers, [])

    async def test_account_reads(self):
        me = await self.api.me()
        self.assertEqual(me["key"]["id"], self.account["keyId"])
        self.assertEqual(me["billing"]["model"], "ACCOUNT_BALANCE")
        self.assertEqual((await self.api.balance())["availableMinor"], 500)
        self.assertEqual(await self.api.deployments(), [])

    async def test_signup_and_topup(self):
        key = "0b0f6c1e-5a52-4d0c-9d6e-0d2f7f1f3a10"
        created = await UkiyoApi(self.url).signup(key, "2026-10-10", "a" * 64, 500)
        with self.assertRaises(ApiError) as caught:
            await UkiyoApi(self.url).signup(key, "2026-10-10", "a" * 64, 500)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "SIGNUP_ALREADY_COMPLETED"))
        self.assertEqual(len(self.fake.accounts), 2)  # the one from setUp and this signup
        self.assertEqual(created["key"]["kind"], "AGENT")
        self.assertEqual(self.fake.bodies["signup"][-1], {
            "budgetLimitMinor": 500, "maxConcurrentDeployments": 1,
            "termsAcceptance": {"version": "2026-10-10", "sha256": "a" * 64, "accepted": True}})
        topup = await self.api.topup("t1", 500)
        self.assertTrue(topup["checkoutUrl"].startswith("https://checkout.stripe.com/"))
        self.assertEqual(self.fake.bodies["topups"][-1], {"amountMinor": 500})

    async def test_rental_lifecycle(self):
        rental = await self.rent()
        self.assertEqual(rental["status"], "PROVISIONING")
        self.fake.advance(31)
        rental = await self.api.rental(rental["rentalId"])
        self.assertEqual(rental["status"], "ACTIVE")
        key = await self.api.reveal(rental["deploymentId"])
        self.assertEqual(key["privateKey"], FAKE_PRIVATE_KEY)
        self.assertEqual(len(await self.api.deployments()), 1)
        self.assertIn((await self.api.terminate(rental["rentalId"]))["status"], ("TERMINATING", "TERMINATED"))
        self.fake.advance(61)
        final = await self.api.rental(rental["rentalId"])
        self.assertEqual((final["status"], final["chargeFinal"]), ("TERMINATED", True))
        self.assertRegex(final["endedAt"], r"^\d{4}-\d\d-\d\dT[\d:.]+Z$")

    async def test_rental_ends_at_its_cap(self):
        rental = await self.rent(budget_minor=19)
        self.fake.advance(30 + 3600)
        ended = await self.api.rental(rental["rentalId"])
        self.assertEqual(ended["deployment"]["terminationReason"], "order_limit_reached")
        self.assertEqual((ended["status"], ended["chargedMinor"]), ("TERMINATED", 19))
        self.fake.advance(61)
        self.assertIs((await self.api.rental(rental["rentalId"]))["chargeFinal"], True)

    async def test_rent_requires_all_four_arguments(self):
        with self.assertRaises(TypeError):
            self.api.rent("k", gpu_model="RTX4090", gpu_count=1, max_hourly_price_minor=76)
        with self.assertRaises(TypeError):
            self.api.rent("k", "RTX4090", 1, 76, 100)
        await self.rent()
        self.assertEqual(sorted(self.fake.bodies["rent"][-1]),
                         ["budgetMinor", "gpuCount", "gpuModel", "maxHourlyPriceMinor"])

    async def test_bodyless_requests_claim_no_content_type(self):
        # Found in the live test: a bodyless POST with a content type is answered 500 by the real API.
        rental = await self.rent()
        self.fake.advance(31)
        await self.api.reveal(rental["deploymentId"])
        await self.api.terminate(rental["rentalId"])
        await self.api.me()
        for route in ("reveal", "terminate", "me"):
            self.assertEqual(self.fake.content_types[route], [None], route)
        self.assertEqual(self.fake.content_types["rent"], ["application/json"])

    async def test_fake_rejects_a_bodyless_post_with_a_content_type_like_the_real_api(self):
        import aiohttp
        rental = await self.rent()
        async with aiohttp.ClientSession() as session:
            async with session.post(f"{self.url}/api/v1/rentals/{rental['rentalId']}/terminate",
                                    headers={"Authorization": "Bearer " + self.account["token"]}) as response:
                self.assertEqual(response.status, 500)       # aiohttp's default adds application/octet-stream
        self.assertIsNone(self.fake.rentals[rental["rentalId"]]["terminateAt"])

    async def test_idempotent_replay_and_conflict(self):
        first = await self.rent("same")
        again = await self.rent("same")
        self.assertEqual(first, again)
        self.assertEqual(len(self.fake.rentals), 1)
        with self.assertRaises(ApiError) as caught:
            await self.rent("same", budget_minor=200)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "IDEMPOTENCY_CONFLICT"))

    async def test_errors_are_mapped(self):
        with self.assertRaises(ApiError) as caught:
            await UkiyoApi(self.url, "uk_000000000000." + "x" * 32).me()
        self.assertEqual((caught.exception.status, caught.exception.code), (401, "UNAUTHENTICATED"))
        self.account["balanceMinor"] = 0
        with self.assertRaises(ApiError) as caught:
            await self.rent("poor")
        self.assertEqual((caught.exception.status, caught.exception.code), (402, "INSUFFICIENT_BALANCE"))
        with self.assertRaises(ApiError) as caught:
            await UkiyoApi(self.url).me()
        self.assertEqual(caught.exception.code, "UNAUTHENTICATED")
        self.assertNotIn("me", [k for k, v in self.fake.counts.items() if v > 1])

    async def test_redirect_is_refused_and_bearer_not_resent(self):
        other = FakeUkiyo()
        other_url = await other.start()
        self.addAsyncCleanup(other.stop)
        self.fake.redirect_next("me", other_url + "/api/v1/me")
        with self.assertRaises(ApiError) as caught:
            await self.api.me()
        self.assertEqual(caught.exception.code, "REDIRECT_REFUSED")
        self.assertEqual(other.counts, {})
        self.assertEqual(other.auth_headers, [])

    async def test_dropped_response_is_a_network_error(self):
        self.fake.drop_next("rent")
        with self.assertRaises(ApiError) as caught:
            await self.rent("lost")
        self.assertEqual(caught.exception.code, "NETWORK_ERROR")
        self.assertEqual(len(self.fake.rentals), 1)
        replay = await self.rent("lost")
        self.assertEqual(len(self.fake.rentals), 1)
        self.assertEqual(replay["status"], "PROVISIONING")

    async def test_no_token_in_logs_reprs_or_errors(self):
        token = self.account["token"]
        self.fake.fail_next("balance", 500, "BROKEN")
        with self.assertRaises(ApiError) as caught:
            await self.api.balance()
        await self.api.me()
        texts = self.logs + [repr(self.api), str(self.api), str(caught.exception), repr(caught.exception)]
        for text in texts:
            self.assertNotIn(token, text)

    async def test_top_level_error_envelope_and_empty_strings(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer
        answers = [{"code": "CUSTOM", "message": "custom failure"}, {"error": {"code": "", "message": ""}}, "not json"]

        async def handler(request):
            answer = answers.pop(0)
            return web.Response(status=409, text=answer) if isinstance(answer, str) else web.json_response(answer, status=409)

        app = web.Application()
        app.router.add_get("/api/v1/terms", handler)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        api = UkiyoApi(f"http://127.0.0.1:{server.port}")
        for expected in (("CUSTOM", "custom failure"), ("", ""), ("HTTP_409", "The Ukiyo API answered 409.")):
            with self.assertRaises(ApiError) as caught:
                await api.terms()
            self.assertEqual((caught.exception.code, caught.exception.message), expected)

    async def test_error_text_never_echoes_the_token(self):
        token = self.account["token"]
        self.fake.fail_next("me", 400, "ECHO " + token)
        with self.assertRaises(ApiError) as caught:
            await self.api.me()
        for text in (str(caught.exception), repr(caught.exception), caught.exception.code, caught.exception.message):
            self.assertNotIn(token, text)
        self.assertIn("[hidden]", caught.exception.code)

    def test_other_origin_is_refused(self):
        with self.assertRaises(ValueError):
            UkiyoApi("http://example.com", "t")


if __name__ == "__main__":
    unittest.main()
