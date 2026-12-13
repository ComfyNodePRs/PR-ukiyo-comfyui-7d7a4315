"""The login file shared with the Ukiyo CLI: ~/.ukiyo/credentials.json.

Ported from the CLI (credentials.ts, storage.ts): same file, same checks.
"""
import ipaddress
import json
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_API_URL = "https://pay.u-kiyo.ai"
TOKEN_PATTERN = re.compile(r"uk_[a-f0-9]{12}\.[A-Za-z0-9_-]{32}")
_WINDOWS = os.name == "nt"


@dataclass(frozen=True)
class Credential:
    api_url: str
    token: str
    key_id: str

    def __repr__(self):
        return f"Credential(api_url={self.api_url!r}, key_id={self.key_id!r}, token=<hidden>)"

    __str__ = __repr__


def api_origin(value=None):
    """Return the API origin. HTTPS only; HTTP is allowed on loopback for tests."""
    if value is None:
        value = os.environ.get("UKIYO_API_URL") or DEFAULT_API_URL
    if not isinstance(value, str):
        raise ValueError("Use an HTTPS API origin (HTTP is allowed only on loopback for local testing).")
    if not value.isprintable() or " " in value or "\\" in value or "%" in value or "//" not in value:
        raise ValueError("Use an HTTPS API origin (HTTP is allowed only on loopback for local testing).")
    url = urlsplit(value)
    try:
        port, host = url.port, _canonical_host(url.hostname or "")
    except ValueError:
        port, host = -1, ""
    loopback = url.scheme == "http" and host in ("127.0.0.1", "localhost", "[::1]")
    if (url.username or url.password or url.path not in ("", "/") or url.query or url.fragment
            or not host or port == -1 or not (url.scheme == "https" or loopback)):
        raise ValueError("Use an HTTPS API origin (HTTP is allowed only on loopback for local testing).")
    # Canonical origin, as the CLI's URL.origin: no default port.
    if port == {"https": 443, "http": 80}[url.scheme]:
        port = None
    return f"{url.scheme}://{host}" + ("" if port is None else f":{port}")


_LABEL = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?"


def _canonical_host(host):
    """Accept only hosts with one plain spelling, so two different origins can never compare equal.

    Plain ASCII names, dotted IPv4 and compressed IPv6 are accepted and lower-cased. Anything a URL
    parser would have to rewrite (international names, percent-encoding, trailing dots, short or
    numeric IPv4 forms, zone ids) is refused rather than guessed at.
    """
    if ":" in host:
        address = ipaddress.IPv6Address(host)          # raises ValueError on zone ids and bad text
        if "." in host or address.compressed != host.lower():
            raise ValueError("Invalid host")
        return f"[{address.compressed}]"
    host = host.lower()
    if not host.isascii() or not re.fullmatch(rf"{_LABEL}(\.{_LABEL})*", host):
        raise ValueError("Invalid host")
    if any(label.startswith("xn--") for label in host.split(".")):
        raise ValueError("Invalid host")               # encoded international names are refused, not decoded
    last = host.rsplit(".", 1)[-1]
    if last.isdigit() or re.fullmatch(r"0x[0-9a-f]*", last):
        if str(ipaddress.IPv4Address(host)) != host:   # raises ValueError unless a plain dotted quad
            raise ValueError("Invalid host")
    return host


def write_all(fd, data):
    """Write every byte; a short write is never treated as success."""
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def directory():
    return Path.home() / ".ukiyo"


def path():
    return directory() / "credentials.json"


def _check(info, is_dir):
    kind_ok = stat.S_ISDIR(info.st_mode) if is_dir else stat.S_ISREG(info.st_mode)
    if not kind_ok or stat.S_ISLNK(info.st_mode):
        raise PermissionError("Ukiyo credential storage must be a regular owned path, not a symlink.")
    if not _WINDOWS and (stat.S_IMODE(info.st_mode) & 0o077 or info.st_uid != os.getuid()):
        raise PermissionError(
            "Ukiyo credential storage must be owned by you, private (0700 directory / 0600 file), and not a symlink.")


def ensure_directory():
    try:
        os.mkdir(directory(), 0o700)
    except FileExistsError:
        pass
    _check(os.lstat(directory()), True)
    return directory()


def open_private(file, flags, create=False):
    """Open a private file without following symlinks. Returns a file descriptor."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if create:
        fd = os.open(file, flags | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
    else:
        _check(os.lstat(file), False)
        fd = os.open(file, flags | nofollow)
    try:
        _check(os.fstat(fd), False)
        return fd
    except BaseException:
        os.close(fd)
        raise


def load(base_url=None):
    """Return the saved login, or None when there is none. Refuses an unsafe file."""
    origin = api_origin(base_url)
    try:
        _check(os.lstat(directory()), True)
        fd = open_private(path(), os.O_RDONLY)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        data = json.load(handle)
    # Never send a saved token to a different API origin.
    if not isinstance(data, dict) or not isinstance(data.get("apiUrl"), str):
        raise ValueError("Invalid saved Ukiyo credential.")
    if data["apiUrl"] != origin:
        raise ValueError("Saved credential belongs to a different API origin.")
    token, key_id = data.get("token"), data.get("keyId")
    if not isinstance(token, str) or not TOKEN_PATTERN.fullmatch(token) or not isinstance(key_id, str):
        raise ValueError("Invalid saved Ukiyo credential.")
    return Credential(origin, token, key_id)


def save_new(cred):
    """Write a new login file: exclusive create, 0600, fsync. Never overwrites."""
    if (api_origin(cred.api_url) != cred.api_url or not TOKEN_PATTERN.fullmatch(cred.token)
            or not isinstance(cred.key_id, str)):
        raise ValueError("Invalid Ukiyo credential.")
    ensure_directory()
    fd = open_private(path(), os.O_WRONLY, create=True)
    try:
        write_all(fd, (json.dumps({"apiUrl": cred.api_url, "token": cred.token, "keyId": cred.key_id}) + "\n").encode())
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        os.unlink(path())
        raise
    os.close(fd)
