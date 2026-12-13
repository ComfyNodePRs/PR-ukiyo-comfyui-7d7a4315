"""Local routes under /ukiyo/v1. The panel is their only caller."""
import asyncio
import functools
import ipaddress
import json
import os
import time
import uuid

from aiohttp import web

from . import creds, preflight
from .api import ApiError, UkiyoApi
from .session import Session, SessionError

PREFIX = "/ukiyo/v1"
LOCAL_HEADER = "X-Ukiyo-Local"

# The frozen route list (plan section 5). Method, path, mutating.
ROUTES = [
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
]


def _error(status, code, message):
    """Every error response leaves through here; nothing shaped like a Ukiyo token gets out."""
    hide = lambda text: creds.TOKEN_PATTERN.sub("[hidden]", str(text))
    return web.json_response({"error": {"code": hide(code), "message": hide(message)}}, status=status)


def _forbidden(message):
    body = json.dumps({"error": {"code": "FORBIDDEN", "message": message}})
    return web.HTTPForbidden(text=body, content_type="application/json")


def guard(request, mutating):
    """Refuse anything that is not a same-machine request from the panel."""
    try:
        loopback = ipaddress.ip_address(request.remote or "").is_loopback
    except ValueError:
        loopback = False
    if not loopback:
        raise _forbidden("Ukiyo routes answer only on this machine")
    if request.headers.get(LOCAL_HEADER) != "1":
        raise _forbidden("Missing local header")
    if mutating and request.content_type != "application/json":
        raise _forbidden("JSON body required")


def guarded(mutating):
    def wrap(handler):
        @functools.wraps(handler)
        async def inner(request):
            guard(request, mutating)
            return await handler(request)
        return inner
    return wrap


def _data(value, status=200):
    """Every successful response leaves through here. Nothing shaped like a Ukiyo token gets out,
    even if the server echoes one back inside an otherwise valid answer."""
    text = json.dumps({"data": value})
    if creds.TOKEN_PATTERN.search(text):
        return _error(502, "UPSTREAM_ECHOED_SECRET", "Ukiyo returned an unexpected answer; nothing was shown")
    return web.Response(text=text, status=status, content_type="application/json")


def _api_error(error):
    status = error.status if 400 <= error.status < 600 else 502
    hide = lambda text: creds.TOKEN_PATTERN.sub("[hidden]", text)
    return _error(status, hide(error.code), hide(error.message))


async def _body(request):
    try:
        body = await request.json()
    except ValueError:
        body = None
    return body if isinstance(body, dict) else {}


def _is_minor(value, minimum):
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


_offers_cache = {"at": None, "origin": None, "value": []}
OFFERS_SECONDS = 30


async def _offers():
    origin = creds.api_origin()
    fresh = _offers_cache["at"] is not None and time.monotonic() - _offers_cache["at"] < OFFERS_SECONDS
    if not fresh or _offers_cache["origin"] != origin:
        _offers_cache.update(at=time.monotonic(), origin=origin, value=await UkiyoApi().offers())
    return _offers_cache["value"]


def _account_view(me):
    billing = me.get("billing") or {}
    key = me.get("key") or {}
    return {"connected": True, "keyId": key.get("id"), "billingModel": billing.get("model"),
            "canRent": billing.get("model") == "ACCOUNT_BALANCE",
            "remainingBudgetMinor": key.get("remainingBudgetMinor")}


_account_cache = {"at": None, "token": None, "value": None}
ACCOUNT_SECONDS = 2

_session = None


def set_session(session):
    """Tests install a session with stand-in ComfyUI hooks."""
    global _session
    _session = session


def input_file_check(path_of):
    """True only for a value that names a real file. ComfyUI's own check also accepts an empty
    string, because that resolves to the input folder itself."""
    def exists(value):
        try:
            return bool(value.strip()) and os.path.isfile(path_of(value))
        except Exception:                                  # an odd value is simply not an input file
            return False
    return exists


# The folder ComfyUI's own loaders read each input from. Tried first, so a file name that exists
# in two folders resolves to the one the loader will use.
MODEL_FOLDERS = {"ckpt_name": "checkpoints", "unet_name": "diffusion_models", "vae_name": "vae",
                 "clip_name": "text_encoders", "clip_name1": "text_encoders", "clip_name2": "text_encoders",
                 "clip_name3": "text_encoders", "lora_name": "loras", "control_net_name": "controlnet",
                 "style_model_name": "style_models"}
NOT_MODEL_FOLDERS = ("custom_nodes", "configs")


def pack_finder(roots):
    """module name -> {"name", "path"} of the custom node pack (a folder or a single file) it was loaded from."""
    def find(module):
        if not isinstance(module, str) or not module.startswith("custom_nodes."):
            return None
        name = module.split(".", 1)[1]
        for root in roots():
            for candidate in (name, name + ".py"):
                path = os.path.join(root, candidate)
                if candidate and os.path.sep not in candidate and os.path.exists(path):
                    return {"name": candidate, "path": path}
        return None
    return find


def model_finder(categories, folders_of, full_path, models_dir):
    """(input name, value) -> {"directory", "path", "size"} for a model file on this computer, or None.
    The directory is where the same file belongs under the GPU's models folder."""
    def find(input_name, value):
        try:
            if not value.strip() or "\0" in value:
                return None
            first = MODEL_FOLDERS.get(input_name)
            order = ([first] if first else []) + [c for c in categories() if c != first and c not in NOT_MODEL_FOLDERS]
            for category in order:
                path = full_path(category, value)
                if not path or not os.path.isfile(path):
                    continue
                directory = category
                for base in folders_of(category):
                    inside = os.path.relpath(os.path.abspath(base), os.path.abspath(models_dir))
                    if (os.path.abspath(path).startswith(os.path.abspath(base) + os.sep)
                            and not inside.startswith("..") and inside != "."):
                        directory = inside.replace(os.sep, "/")
                        break
                return {"directory": directory, "path": path, "size": os.path.getsize(path)}
        except Exception:
            return None
        return None
    return find


def get_session():
    """The one session of this ComfyUI process, built from ComfyUI's own modules on first use."""
    global _session
    if _session is None:
        import folder_paths
        import nodes
        modules = {name: getattr(cls, "RELATIVE_PYTHON_MODULE", "nodes") for name, cls in nodes.NODE_CLASS_MAPPINGS.items()}
        _session = Session(node_modules=modules, input_exists=input_file_check(folder_paths.get_annotated_filepath),
                           input_path=folder_paths.get_annotated_filepath,
                           output_dir=folder_paths.get_output_directory(), publish=_publish,
                           test_remote=os.environ.get("UKIYO_TEST_REMOTE") or None,
                           pack_of=pack_finder(lambda: folder_paths.get_folder_paths("custom_nodes")),
                           model_file=model_finder(lambda: list(folder_paths.folder_names_and_paths),
                                                   folder_paths.get_folder_paths, folder_paths.get_full_path,
                                                   folder_paths.models_dir))
    return _session


async def _account(cached=False):
    """(account, balance) for the saved login. Pushes may reuse a recent answer so they do not flood the API."""
    cred = creds.load()
    if cred is None:
        return {"connected": False}, None
    fresh = cached and _account_cache["at"] is not None and time.monotonic() - _account_cache["at"] < ACCOUNT_SECONDS
    if not fresh or _account_cache["token"] != cred.token:
        api = UkiyoApi(token=cred.token)
        account = _account_view(await api.me())
        full = await api.balance()
        balance = {k: full.get(k) for k in ("availableMinor", "reservedMinor", "currency", "frozen")}
        _account_cache.update(at=time.monotonic(), token=cred.token, value=(account, balance))
    return _account_cache["value"]


async def build_state(cached=False):
    account, balance = await _account(cached)
    session = get_session()
    return {"account": account, "balance": balance, "offers": await _offers(),
            "session": session.view(), "runs": session.run_views(), "otherRentals": session.other_rentals}


def _publish():
    """Push the current state to the panel. Never raises into the session."""
    async def push():
        try:
            from server import PromptServer
            state = await build_state(cached=True)
            if not creds.TOKEN_PATTERN.search(json.dumps(state)):
                PromptServer.instance.send_sync("ukiyo.state", state)
        except Exception:
            pass
    try:
        asyncio.get_running_loop().create_task(push())
    except RuntimeError:
        pass


def _failure(error):
    if isinstance(error, ApiError):
        return _api_error(error)
    if isinstance(error, SessionError):
        return _error(error.status, error.code, error.message)
    return _error(409, "LOGIN_FILE_REFUSED", str(error))


async def state(request):
    try:
        return _data(await build_state())
    except (ApiError, SessionError, ValueError, OSError) as error:
        return _failure(error)


async def preflight_route(request):
    body = await _body(request)
    output, workflow = body.get("output"), body.get("workflow")
    if not isinstance(output, dict) or not isinstance(workflow, dict):
        return _error(400, "INVALID_WORKFLOW", "Open a workflow first")
    session = get_session()
    return _data(session.check(output, workflow))


async def session_start(request):
    try:
        account, _ = await _account()
        return _data({"session": await get_session().start(await _body(request), account.get("canRent") is True)}, status=201)
    except (ApiError, SessionError, ValueError, OSError) as error:
        return _failure(error)


async def session_stop(request):
    try:
        session = get_session()
        asyncio.get_running_loop().create_task(session.stop("Stopped by you."))
        await asyncio.sleep(0)
        return _data({"session": session.view()})
    except (ApiError, SessionError, ValueError, OSError) as error:
        return _failure(error)


async def session_reconnect(request):
    try:
        return _data({"session": await get_session().reconnect()})
    except (ApiError, SessionError, ValueError, OSError) as error:
        return _failure(error)


async def run(request):
    body = await _body(request)
    output, workflow = body.get("output"), body.get("workflow")
    if not isinstance(output, dict) or not isinstance(workflow, dict):
        return _error(400, "INVALID_WORKFLOW", "Open a workflow first")
    try:
        session = get_session()
        check = session.check(output, workflow)
        if not check["ok"]:
            return _error(422, "PREFLIGHT_FAILED", "; ".join(p["detail"] for p in check["problems"]))
        return _data({"runId": await session.run(output, workflow)}, status=201)
    except (ApiError, SessionError, ValueError, OSError) as error:
        return _failure(error)


async def run_cancel(request):
    return _data({"cancelled": await get_session().cancel(request.match_info["runId"])})


async def terms(request):
    try:
        live = await UkiyoApi().terms()
    except ApiError as error:
        return _api_error(error)
    return _data({k: live.get(k) for k in ("version", "url", "sha256")})


def _pending_signup_path():
    return creds.directory() / "comfyui-signup.json"


def _pending_signup(wanted):
    """Return the idempotency key for this signup, saved to disk before any request."""
    file = _pending_signup_path()
    try:
        fd = creds.open_private(file, os.O_RDONLY)
    except FileNotFoundError:
        record = {"idempotencyKey": str(uuid.uuid4()), "request": wanted}
        fd = creds.open_private(file, os.O_WRONLY, create=True)
        try:
            creds.write_all(fd, (json.dumps(record) + "\n").encode())
            os.fsync(fd)
        finally:
            os.close(fd)
        return record["idempotencyKey"]
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        record = json.load(handle)
    if record.get("request") != wanted:
        return None
    return record["idempotencyKey"]


async def signup(request):
    body = await _body(request)
    if body.get("accepted") is not True:
        return _error(400, "TERMS_NOT_ACCEPTED", "Accept the Terms to create an account")
    limit = body.get("budgetLimitMinor")
    if not _is_minor(limit, 500):
        return _error(400, "INVALID_BUDGET_LIMIT", "Enter a lifetime spending limit of at least $5.00")
    wanted = {"termsVersion": body.get("termsVersion"), "termsSha256": body.get("termsSha256"),
              "budgetLimitMinor": limit}
    try:
        if creds.load() is not None:
            return _error(409, "ALREADY_CONNECTED", "This computer already has a Ukiyo login")
        api = UkiyoApi()
        live = await api.terms()
        if live.get("version") != wanted["termsVersion"] or live.get("sha256") != wanted["termsSha256"]:
            return _error(409, "TERMS_CHANGED", "The Terms changed. Review them again before creating an account")
        origin = creds.api_origin()
        creds.ensure_directory()
        idem = _pending_signup(wanted)
        if idem is None:
            return _error(409, "SIGNUP_PENDING",
                          "An earlier signup has not been confirmed. Retry it with the same spending limit")
        # Reserve the login file first, so a new credential always has a place to go.
        fd = creds.open_private(creds.path(), os.O_WRONLY, create=True)
        stored = False
        try:
            try:
                created = await api.signup(idem, wanted["termsVersion"], wanted["termsSha256"], limit)
            except ApiError as error:
                if error.code != "SIGNUP_ALREADY_COMPLETED":
                    raise
                # The earlier request did create an account, but Ukiyo returns the secret only once
                # and that response was lost. Say so; never sign up again on our own.
                os.unlink(_pending_signup_path())
                return _error(409, "SIGNUP_LOST",
                              "An earlier signup completed but its login never arrived, so that empty account "
                              "cannot be used. Nothing was charged. Create the account again to continue")
            token, key = created.get("token"), created.get("key") or {}
            if key.get("kind") != "AGENT" or not isinstance(token, str) or not creds.TOKEN_PATTERN.fullmatch(token):
                return _error(502, "UNEXPECTED_SIGNUP", "Ukiyo returned an unexpected credential")
            creds.write_all(fd, (json.dumps({"apiUrl": origin, "token": token, "keyId": key.get("id")}) + "\n").encode())
            os.fsync(fd)
            stored = True
        finally:
            os.close(fd)
            if not stored:
                os.unlink(creds.path())
        os.unlink(_pending_signup_path())
        # Verify after the credential is safely stored; a failure here never loses it.
        return _data({"account": _account_view(await UkiyoApi(token=token).me())}, status=201)
    except ApiError as error:
        return _api_error(error)
    except (ValueError, OSError) as error:
        return _error(409, "LOGIN_FILE_REFUSED", str(error))


CHECKOUT_PREFIX = "https://checkout.stripe.com/"


async def topups(request):
    amount = (await _body(request)).get("amountMinor")
    if not _is_minor(amount, 500):
        return _error(400, "INVALID_AMOUNT", "The minimum card top-up is $5.00")
    try:
        cred = creds.load()
        if cred is None:
            return _error(401, "NOT_CONNECTED", "Create or connect a Ukiyo account first")
        created = await UkiyoApi(token=cred.token).topup(str(uuid.uuid4()), amount)
    except ApiError as error:
        return _api_error(error)
    except (ValueError, OSError) as error:
        return _error(409, "LOGIN_FILE_REFUSED", str(error))
    url = created.get("checkoutUrl")
    if not isinstance(url, str) or not url.startswith(CHECKOUT_PREFIX):
        return _error(502, "BAD_CHECKOUT_URL", "Ukiyo returned a payment link that is not a Stripe Checkout link")
    return _data({"checkoutUrl": url, "expiresAt": created.get("expiresAt")}, status=201)


async def not_built(request):
    return _error(501, "NOT_BUILT", "This route is not built yet")


HANDLERS = {
    ("GET", "/state"): state,
    ("GET", "/terms"): terms,
    ("POST", "/account/signup"): signup,
    ("POST", "/topups"): topups,
    ("POST", "/preflight"): preflight_route,
    ("POST", "/session/start"): session_start,
    ("POST", "/session/stop"): session_stop,
    ("POST", "/session/reconnect"): session_reconnect,
    ("POST", "/run"): run,
    ("POST", "/run/{runId}/cancel"): run_cancel,
}


def add_routes(table):
    """Add every frozen route to an aiohttp RouteTableDef."""
    for method, path, mutating in ROUTES:
        handler = guarded(mutating)(HANDLERS.get((method, path), not_built))
        table.route(method, PREFIX + path)(handler)
    return table


_registered = False


def register():
    """Attach the routes to the running ComfyUI server. Safe to call twice."""
    global _registered
    if _registered:
        return
    from server import PromptServer
    add_routes(PromptServer.instance.routes)

    async def on_startup(app):
        try:
            await get_session().startup()      # reconcile with a session left from before
        except Exception:
            pass

    async def on_shutdown(app):
        await get_session().shutdown()         # stop the session when ComfyUI closes, best effort

    try:
        PromptServer.instance.app.on_startup.append(on_startup)
        PromptServer.instance.app.on_shutdown.append(on_shutdown)
    except RuntimeError:
        pass                                   # the app was already started; the panel still works
    _registered = True
