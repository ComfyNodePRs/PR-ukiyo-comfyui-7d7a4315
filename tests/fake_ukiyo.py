"""A fake Ukiyo API for tests. Same routes and response shapes as the public API.

It keeps a balance, replays an identical idempotent request, rejects a changed
one with 409, moves a rental PROVISIONING -> ACTIVE after a delay, meters
chargedMinor from a controllable clock, ends a rental at its cap, can drop the
next response of a named route, and counts requests per route.
"""
import asyncio
import json
import secrets
import sys
import time
import uuid
from datetime import datetime, timezone

from aiohttp import web
from aiohttp.test_utils import TestServer

TERMS = {"version": "2026-10-10", "url": "https://u-kiyo.ai/terms/", "sha256": "a" * 64}
FAKE_PRIVATE_KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKEKEYFAKEKEYFAKEKEY\n-----END OPENSSH PRIVATE KEY-----\n"


def _offer(model="RTX4090", price=76, vram=24):
    return {"id": str(uuid.uuid4()), "gpuModel": model, "category": "Creator GPU", "name": "NVIDIA " + model,
            "gpuCount": 1, "vramGb": vram, "cpuCores": 16, "memoryGb": 64.0, "storageGb": 50,
            "hourlyPriceMinor": price, "pricePerHourMinor": price, "maxHourlyPriceMinor": price,
            "currency": "USD", "maximumDurationSeconds": 86400, "available": True, "availableOffers": 5,
            "minimumCreditMinor": -(-price // 6)}


class FakeUkiyo:
    def __init__(self):
        self.realtime = False             # True: the clock follows real time (for clicking through the panel)
        self._clock = 1_000_000.0         # the controllable clock, in seconds
        self.auto_pay_seconds = None      # realtime only: a top-up is credited this long after it is created
        self.provision_seconds = 30
        self.terminate_seconds = 5
        self.settle_seconds = 60
        self.terms = dict(TERMS)
        self.offers = [_offer("RTX4090", 76, 24), _offer("RTX3090", 40, 24), _offer("A100", 180, 80)]
        self.billing_model = "ACCOUNT_BALANCE"
        self.fail_provisioning = False    # True: new rentals end FAILED instead of ACTIVE, at no charge
        self.name_deployment_late = False # True: deploymentId and deployment are null until the rental is ACTIVE
        self.checkout_prefix = "https://checkout.stripe.com/c/pay/"
        self.ssh = {"host": "127.0.0.1", "port": 22, "username": "root"}
        self.accounts = {}                # token -> account
        self.rentals = {}                 # rental id -> rental
        self.topups = {}
        self.idempotent = {}              # (route, key) -> (body, status, data)
        self.counts = {}
        self.bodies = {}                  # route -> list of request bodies
        self.auth_headers = []            # every Authorization header received
        self.idem_headers = {}            # route -> every Idempotency-Key received
        self.content_types = {}           # route -> the Content-Type header of every request
        self._drop = set()
        self._redirect = {}
        self._fail = {}
        self.server = None

    # ---- test controls -------------------------------------------------
    @property
    def now(self):
        return self._clock + (time.time() if self.realtime else 0)

    def advance(self, seconds):
        self._clock += seconds

    def keys_received(self, route):
        return list(self.idem_headers.get(route, []))

    def idempotent_keys(self, route):
        return [key for (name, key) in self.idempotent if name == route]

    def drop_next(self, route):
        """Process the next request to this route, then drop the response."""
        self._drop.add(route)

    def redirect_next(self, route, location):
        self._redirect[route] = location

    def fail_next(self, route, status, code):
        self._fail[route] = (status, code)

    def add_account(self, balance_minor=0, budget_limit_minor=500):
        token = "uk_" + secrets.token_hex(6) + "." + secrets.token_urlsafe(24)[:32]
        account = {"id": str(uuid.uuid4()), "keyId": str(uuid.uuid4()), "token": token,
                   "balanceMinor": balance_minor, "budgetLimitMinor": budget_limit_minor,
                   "spentMinor": 0, "ledger": []}
        self.accounts[token] = account
        return account

    def pay_topup(self, topup_id):
        topup = self.topups[topup_id]
        topup["status"] = "PAID"
        account = topup["account"]
        account["balanceMinor"] += topup["amountMinor"]
        account["ledger"].insert(0, {"id": str(uuid.uuid4()), "kind": "TOPUP", "amountMinor": topup["amountMinor"],
                                     "balanceAfterMinor": account["balanceMinor"], "orderId": None})

    async def start(self):
        self.server = TestServer(self.app())
        await self.server.start_server()
        return f"http://127.0.0.1:{self.server.port}"

    async def stop(self):
        if self.server:
            await self.server.close()

    # ---- plumbing ------------------------------------------------------
    def app(self):
        app = web.Application()
        add = app.router
        add.add_get("/api/v1/terms", self._wrap("terms", self._terms, auth=False))
        add.add_post("/api/v1/signup", self._wrap("signup", self._signup, auth=False, idem=True))
        add.add_get("/api/v1/me", self._wrap("me", self._me))
        add.add_get("/api/v1/billing/balance", self._wrap("balance", self._balance))
        add.add_post("/api/v1/billing/topups", self._wrap("topups", self._topup, idem=True))
        add.add_get("/api/v1/offers", self._wrap("offers", self._offers, auth=False))
        add.add_post("/api/v1/rentals", self._wrap("rent", self._rent, idem=True))
        add.add_get("/api/v1/rentals/{id}", self._wrap("rental", self._rental))
        add.add_get("/api/v1/deployments", self._wrap("deployments", self._deployments))
        add.add_post("/api/v1/deployments/{id}/credentials/reveal", self._wrap("reveal", self._reveal))
        add.add_post("/api/v1/rentals/{id}/terminate", self._wrap("terminate", self._terminate))
        return app

    @staticmethod
    def _error(status, code, message=None):
        return status, {"error": {"code": code, "message": message or code, "requestId": "req-fake"}}

    def _wrap(self, name, handler, auth=True, idem=False):
        async def inner(request):
            self.counts[name] = self.counts.get(name, 0) + 1
            if "Authorization" in request.headers:
                self.auth_headers.append(request.headers["Authorization"])
            if "Idempotency-Key" in request.headers:
                self.idem_headers.setdefault(name, []).append(request.headers["Idempotency-Key"])
            self.content_types.setdefault(name, []).append(request.headers.get("Content-Type"))
            if name in self._redirect:
                raise web.HTTPFound(self._redirect.pop(name))
            if not request.can_read_body and request.headers.get("Content-Type"):
                # The real API (seen live on 2026-12-11) answers a bodyless request that claims a content type with a 500.
                return web.json_response({"error": {"code": "INTERNAL_ERROR", "message": "An unexpected error occurred",
                                                    "requestId": "req-fake"}}, status=500)
            body = None
            if request.can_read_body:
                try:
                    body = json.loads(await request.text())
                except ValueError:
                    body = None
            self.bodies.setdefault(name, []).append(body)
            status, payload = await self._answer(name, handler, request, body, auth, idem)
            if name in self._drop:
                self._drop.discard(name)
                request.transport.close()
                return web.Response()
            return web.json_response(payload, status=status)
        return inner

    async def _answer(self, name, handler, request, body, auth, idem):
        if name in self._fail:
            return self._error(*self._fail.pop(name))
        account = None
        if auth:
            header = request.headers.get("Authorization", "")
            account = self.accounts.get(header[7:]) if header.startswith("Bearer ") else None
            if account is None:
                return self._error(401, "UNAUTHENTICATED", "A valid API token is required")
        key = request.headers.get("Idempotency-Key")
        if idem:
            if not key:
                return self._error(400, "IDEMPOTENCY_KEY_REQUIRED")
            seen = self.idempotent.get((name, key))
            if seen:
                if seen[0] != body:
                    return self._error(409, "IDEMPOTENCY_CONFLICT", "This key was used with different parameters")
                if name == "signup":
                    return self._error(409, "SIGNUP_ALREADY_COMPLETED", "This signup already completed; the secret is not returned twice")
                return (200 if name == "rent" else seen[1]), seen[2]
        status, data = handler(request, body, account)
        payload = data if "error" in data and status >= 400 else {"data": data, "meta": {"requestId": "req-fake", "apiVersion": "v1"}}
        if idem and status < 400:
            self.idempotent[(name, key)] = (body, status, payload)
        return status, payload

    # ---- routes --------------------------------------------------------
    def _terms(self, request, body, account):
        return 200, dict(self.terms)

    def _offers(self, request, body, account):
        return 200, [dict(offer) for offer in self.offers]

    def _key(self, account):
        active = sum(1 for r in self.rentals.values() if r["account"] is account and self._view(r)["status"] in ("PROVISIONING", "ACTIVE", "TERMINATING"))
        return {"id": account["keyId"], "kind": "AGENT", "scopes": ["read", "rent", "manage", "billing"],
                "maxPerRentalMinor": None, "budgetLimitMinor": account["budgetLimitMinor"],
                "remainingBudgetMinor": account["budgetLimitMinor"] - account["spentMinor"],
                "maxConcurrentDeployments": 1, "activeDeployments": active}

    def _balance_view(self, account):
        return {"availableMinor": account["balanceMinor"], "currency": "USD", "frozen": False, "reservedMinor": 0,
                "ledger": list(account["ledger"])}

    def _signup(self, request, body, account):
        body = body or {}
        terms = body.get("termsAcceptance") or {}
        if terms.get("accepted") is not True or terms.get("version") != self.terms["version"] or terms.get("sha256") != self.terms["sha256"]:
            return self._error(422, "TERMS_NOT_ACCEPTED")
        limit = body.get("budgetLimitMinor")
        if not isinstance(limit, int) or limit < 500:
            return self._error(422, "INVALID_BUDGET_LIMIT")
        account = self.add_account(0, limit)
        return 201, {"account": {"id": account["id"], "email": None, "balanceMinor": 0, "currency": "USD"},
                     "key": self._key(account), "token": account["token"]}

    def _me(self, request, body, account):
        return 200, {"user": {"id": account["id"], "email": None}, "key": self._key(account),
                     "balance": self._balance_view(account),
                     "billing": {"model": self.billing_model, "budgetRequired": self.billing_model != "ACCOUNT_BALANCE"}}

    def _balance(self, request, body, account):
        return 200, {**self._balance_view(account), "key": self._key(account)}

    def _topup(self, request, body, account):
        amount = (body or {}).get("amountMinor")
        if not isinstance(amount, int) or amount < 500:
            return self._error(400, "INVALID_AMOUNT", "The minimum card top-up is $5.00")
        topup_id = str(uuid.uuid4())
        self.topups[topup_id] = {"account": account, "amountMinor": amount, "status": "PENDING"}
        if self.auto_pay_seconds is not None:
            asyncio.get_running_loop().call_later(self.auto_pay_seconds, self.pay_topup, topup_id)
        return 201, {"topUpId": topup_id, "checkoutUrl": self.checkout_prefix + "cs_test_" + secrets.token_hex(8),
                     "expiresAt": "2030-01-01T00:00:00.000Z", "status": "PENDING"}

    def _rent(self, request, body, account):
        body = body or {}
        model, count, ceiling, budget = (body.get(k) for k in ("gpuModel", "gpuCount", "maxHourlyPriceMinor", "budgetMinor"))
        if not model or not isinstance(count, int):
            return self._error(400, "INVALID_REQUEST")
        if self.billing_model != "ACCOUNT_BALANCE" and budget is None:
            return self._error(422, "INVALID_BUDGET", "A budget is required for fixed-prepaid rentals")
        offers = [o for o in self.offers if o["gpuModel"] == model and o["gpuCount"] == count and o["available"]
                  and (ceiling is None or o["hourlyPriceMinor"] <= ceiling)]
        if not offers:
            return self._error(422, "NO_SAFE_OFFER", f"No eligible {model} x{count} within hourly ceiling {ceiling} cents")
        offer = min(offers, key=lambda o: o["hourlyPriceMinor"])
        if account["balanceMinor"] < offer["minimumCreditMinor"]:
            return self._error(402, "INSUFFICIENT_BALANCE", "Add credit to rent this GPU")
        if self._key(account)["activeDeployments"] >= 1:
            return self._error(409, "CONCURRENCY_LIMIT", "One rental at a time")
        rental = {"id": str(uuid.uuid4()), "deploymentId": str(uuid.uuid4()), "account": account, "offer": offer,
                  "budgetMinor": account["balanceMinor"] if budget is None else budget,
                  "createdAt": self.now, "terminateAt": None, "fail": self.fail_provisioning, "reason": None, "finalMinor": None, "settled": False}
        self.rentals[rental["id"]] = rental
        return 201, self._view(rental)

    def _view(self, rental):
        """Compute a rental's state from the clock."""
        price = rental["offer"]["hourlyPriceMinor"]
        active_at = rental["createdAt"] + self.provision_seconds
        cap_at = active_at + rental["budgetMinor"] * 3600 / price
        end = None
        if rental["terminateAt"] is not None:
            end, reason = rental["terminateAt"], "USER_REQUESTED"
        if self.now >= cap_at and (end is None or cap_at < end):
            end, reason = cap_at, "order_limit_reached"
        if rental.get("fail") and self.now >= active_at:
            end, reason = active_at, "PROVISIONING_FAILED"
        if end is None:
            status = "PROVISIONING" if self.now < active_at else "ACTIVE"
            charged = 0 if status == "PROVISIONING" else min(rental["budgetMinor"], -(-int((self.now - active_at) * price) // 3600))
            final, reason = False, None
        else:
            status = "TERMINATING" if self.now < end + self.terminate_seconds else "TERMINATED"
            if rental.get("fail"):
                status = "FAILED"
            charged = min(rental["budgetMinor"], -(-int(max(0, end - active_at) * price) // 3600))
            final = self.now >= end + self.settle_seconds
            if final and not rental["settled"]:
                rental["settled"] = True
                account = rental["account"]
                account["balanceMinor"] -= charged
                account["spentMinor"] += charged
                account["ledger"].insert(0, {"id": str(uuid.uuid4()), "kind": "RENTAL_USAGE", "amountMinor": -charged,
                                             "balanceAfterMinor": account["balanceMinor"], "orderId": rental["id"]})
        live = status == "ACTIVE"
        deployment = {"id": rental["deploymentId"], "deploymentId": rental["deploymentId"], "rentalId": rental["id"],
                      "status": status, "chargedMinor": charged, "chargeFinal": final, "currency": "USD",
                      "hourlyPriceMinor": price, "ssh": dict(self.ssh) if live else None,
                      "terminationReason": reason, "budgetMinor": rental["budgetMinor"],
                      "pythonPath": "/venv/main/bin/python", "billingModel": self.billing_model, "storageGb": 50,
                      "endedAt": datetime.fromtimestamp(end + self.terminate_seconds, timezone.utc).isoformat().replace("+00:00", "Z")
                      if status == "TERMINATED" else None}
        if self.name_deployment_late and status == "PROVISIONING":
            return {"rentalId": rental["id"], "orderId": rental["id"], "deploymentId": None, "status": status,
                    "chargedMinor": 0, "chargeFinal": False, "currency": "USD", "hourlyPriceMinor": price,
                    "budgetMinor": rental["budgetMinor"], "pythonPath": None, "billingPolicy": "LISTED_RUNTIME",
                    "endedAt": None, "ssh": None, "deployment": None}
        return {"rentalId": rental["id"], "orderId": rental["id"], "deploymentId": rental["deploymentId"],
                "status": status, "chargedMinor": charged, "chargeFinal": final, "currency": "USD",
                "hourlyPriceMinor": price, "budgetMinor": rental["budgetMinor"], "pythonPath": "/venv/main/bin/python",
                "billingPolicy": "LISTED_RUNTIME", "endedAt": deployment["endedAt"],
                "ssh": deployment["ssh"], "deployment": deployment}

    def _find(self, request, account, by="id"):
        wanted = request.match_info["id"]
        for rental in self.rentals.values():
            if rental["account"] is account and wanted in (rental["id"], rental["deploymentId"]):
                return rental
        return None

    def _rental(self, request, body, account):
        rental = self._find(request, account)
        return (200, self._view(rental)) if rental else self._error(404, "NOT_FOUND")

    def _deployments(self, request, body, account):
        return 200, [self._view(r)["deployment"] for r in self.rentals.values() if r["account"] is account]

    def _reveal(self, request, body, account):
        rental = self._find(request, account)
        if not rental or self._view(rental)["status"] != "ACTIVE":
            return self._error(404, "NOT_FOUND")
        return 200, {"deploymentId": rental["deploymentId"], "rentalId": rental["id"], **self.ssh,
                     "privateKey": FAKE_PRIVATE_KEY}

    def _terminate(self, request, body, account):
        rental = self._find(request, account)
        if not rental:
            return self._error(404, "NOT_FOUND")
        if rental["terminateAt"] is None and self._view(rental)["status"] in ("PROVISIONING", "ACTIVE"):
            rental["terminateAt"] = self.now
        view = self._view(rental)
        return 202, {"accepted": True, "status": view["status"], "rentalId": rental["id"],
                     "deploymentId": rental["deploymentId"], "chargedMinor": view["chargedMinor"],
                     "chargeFinal": view["chargeFinal"], "currency": "USD"}


if __name__ == "__main__":
    # A stand-alone fake for clicking through the panel:
    #   python tests/fake_ukiyo.py 8787   then start ComfyUI with UKIYO_API_URL=http://127.0.0.1:8787
    fake = FakeUkiyo()
    fake.realtime, fake._clock = True, 0.0
    fake.provision_seconds, fake.terminate_seconds, fake.settle_seconds, fake.auto_pay_seconds = 6, 3, 8, 5
    application = fake.app()

    async def counts(request):                 # test control only: how many requests each route has had
        return web.json_response({"counts": fake.counts, "total": sum(fake.counts.values())})

    application.router.add_get("/__counts", counts)
    web.run_app(application, host="127.0.0.1", port=int(sys.argv[1]) if len(sys.argv) > 1 else 8787, print=None)
