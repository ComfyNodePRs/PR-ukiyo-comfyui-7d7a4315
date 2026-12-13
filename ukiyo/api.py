"""One client for every Ukiyo API route the extension uses.

Ported from the CLI (client.ts): no redirects, 15 second timeout, same error
envelope. The token is sent only to the configured origin and is never logged.
"""
import asyncio
import json
from urllib.parse import quote

import aiohttp

from . import creds

TIMEOUT_SECONDS = 15


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _first(*values):
    """The first value that is not None (the CLI's `??`)."""
    return next((value for value in values if value is not None), None)


class UkiyoApi:
    def __init__(self, base_url=None, token=None):
        self._base = creds.api_origin(base_url)
        self._token = token

    def __repr__(self):
        return f"UkiyoApi(base_url={self._base!r}, token={'<hidden>' if self._token else None})"

    def _hide(self, text):
        """Error text comes from the server; it must never carry the token back out."""
        return text.replace(self._token, "[hidden]") if self._token else text

    async def _request(self, method, route, *, auth=True, idem=None, body=None):
        if auth and not self._token:
            raise ApiError(0, "UNAUTHENTICATED", "No Ukiyo login on this computer.")
        headers = {}
        if body is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = "Bearer " + self._token
        if idem is not None:
            headers["Idempotency-Key"] = idem
        data = None if body is None else json.dumps(body)
        timeout = aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # A request without a body must not claim a content type: aiohttp would add
                # "application/octet-stream" to a bodyless POST, which the Ukiyo API answers with a 500.
                async with session.request(method, self._base + "/api/v1" + route, headers=headers,
                                           data=data, allow_redirects=False,
                                           skip_auto_headers=() if body is not None else ("Content-Type",)) as response:
                    status = response.status
                    try:
                        payload = json.loads(await response.text())
                    except ValueError:
                        payload = None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise ApiError(0, "NETWORK_ERROR",
                           "The Ukiyo API did not answer. A write is retried only with the same key.") from None
        if 300 <= status < 400:
            raise ApiError(status, "REDIRECT_REFUSED", "The Ukiyo API answered with a redirect, which is refused.")
        if not 200 <= status < 300:
            top = payload if isinstance(payload, dict) else {}
            nested = top.get("error") if isinstance(top.get("error"), dict) else {}
            code = str(_first(nested.get("code"), top.get("code"), f"HTTP_{status}"))
            message = str(_first(nested.get("message"), top.get("message"), f"The Ukiyo API answered {status}."))
            raise ApiError(status, self._hide(code), self._hide(message))
        if not isinstance(payload, dict):
            raise ApiError(status, "INVALID_RESPONSE", "The Ukiyo API did not return JSON.")
        return payload.get("data", payload)

    def terms(self):
        return self._request("GET", "/terms", auth=False)

    def offers(self):
        return self._request("GET", "/offers", auth=False)

    def me(self):
        return self._request("GET", "/me")

    def balance(self):
        return self._request("GET", "/billing/balance")

    def deployments(self):
        return self._request("GET", "/deployments")

    def signup(self, idem, terms_version, terms_sha256, budget_limit_minor):
        body = {"budgetLimitMinor": budget_limit_minor, "maxConcurrentDeployments": 1,
                "termsAcceptance": {"version": terms_version, "sha256": terms_sha256, "accepted": True}}
        return self._request("POST", "/signup", auth=False, idem=idem, body=body)

    def topup(self, idem, amount_minor):
        return self._request("POST", "/billing/topups", idem=idem, body={"amountMinor": amount_minor})

    def rent(self, idem, *, gpu_model, gpu_count, max_hourly_price_minor, budget_minor):
        # All four are required: an omitted budget would commit the whole balance.
        body = {"gpuModel": gpu_model, "gpuCount": gpu_count,
                "maxHourlyPriceMinor": max_hourly_price_minor, "budgetMinor": budget_minor}
        return self._request("POST", "/rentals", idem=idem, body=body)

    def rental(self, rental_id):
        return self._request("GET", "/rentals/" + quote(rental_id, safe=""))

    def reveal(self, deployment_id):
        """Returns the SSH private key. The result is a secret: never log it."""
        return self._request("POST", "/deployments/" + quote(deployment_id, safe="") + "/credentials/reveal")

    def terminate(self, rental_id):
        return self._request("POST", "/rentals/" + quote(rental_id, safe="") + "/terminate")
