"""Everything that touches the rental: SSH, setup, model staging, and the
remote ComfyUI reached through an SSH tunnel.

The SSH handling is a port of the Ukiyo CLI (ssh.ts): same validation, same
options, the key in a private temp file that exists only while ssh needs it.
User text never goes on a remote command line; scripts and data go on stdin.
"""
import asyncio
import contextlib
import hashlib
import os
import re
import shutil
import socket
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import urlencode

import aiohttp

from . import creds

HOST_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9.:-]*$")
USER_PATTERN = re.compile(r"^[a-zA-Z0-9_][a-zA-Z0-9_-]*$")
ID_PATTERN = re.compile(r"^[a-zA-Z0-9-]+$")
PYTHON_PATTERN = re.compile(r"^/[A-Za-z0-9_./-]+$")
DIRECTORY_PATTERN = re.compile(r"^[A-Za-z0-9_-]+$")
MODEL_URL_PREFIX = "https://huggingface.co/"
MAX_MODEL_BYTES = 40 * 1024 ** 3
REMOTE_PORT = 8188


class RemoteError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def validate_access(access):
    """Refuse a bad host, port, user, key or id before any process starts."""
    port = access.get("port")
    if (not isinstance(access.get("host"), str) or not HOST_PATTERN.fullmatch(access["host"])
            or not isinstance(access.get("username"), str) or not USER_PATTERN.fullmatch(access["username"])
            or not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535
            or not isinstance(access.get("privateKey"), str) or "PRIVATE KEY" not in access["privateKey"]
            or not isinstance(access.get("deploymentId"), str) or not ID_PATTERN.fullmatch(access["deploymentId"])):
        raise RemoteError("INVALID_SSH", "Invalid SSH connection.")


def _known_hosts():
    creds.ensure_directory()
    file = creds.directory() / "known_hosts"
    try:
        os.close(creds.open_private(file, os.O_RDWR, create=True))
    except FileExistsError:
        os.close(creds.open_private(file, os.O_RDWR))
    return file


def ssh_options(access, key_file):
    """The CLI's SSH options, in the CLI's order."""
    known_hosts = str(_known_hosts()).replace("\\", "\\\\").replace('"', '\\"')
    return ["-F", "/dev/null", "-T", "-i", str(key_file), "-p", str(access["port"]),
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=accept-new", "-o", f"HostKeyAlias=ukiyo-{access['deploymentId']}",
            "-o", f'UserKnownHostsFile="{known_hosts}"']


@contextlib.contextmanager
def _key_file(access):
    """A private temp key file in ~/.ukiyo that is always removed."""
    validate_access(access)
    creds.ensure_directory()
    folder = Path(tempfile.mkdtemp(prefix="ssh-", dir=creds.directory()))
    file = folder / "identity"
    try:
        fd = creds.open_private(file, os.O_WRONLY, create=True)
        try:
            creds.write_all(fd, access["privateKey"].encode())
        finally:
            os.close(fd)
        yield file
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(file)
        os.rmdir(folder)


def _quote(argument):
    return "'" + argument.replace("'", "'\\''") + "'"


def _environment():
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}


async def ssh_run(access, argv, *, stdin=None, timeout=60):
    """Run a fixed command on the rental. Returns (exit_code, stdout, stderr)."""
    validate_access(access)
    if (not argv or any(not isinstance(a, str) or "\0" in a for a in argv)
            or not isinstance(timeout, int) or not 1 <= timeout <= 3600):
        raise RemoteError("INVALID_SSH", "Invalid SSH command or timeout.")
    remote = " ".join(_quote(a) for a in argv)
    with _key_file(access) as key:
        args = ["ssh", *ssh_options(access, key), f"{access['username']}@{access['host']}", remote]
        process = await asyncio.create_subprocess_exec(
            *args, env=_environment(), stdin=asyncio.subprocess.PIPE if stdin is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            data = stdin.encode() if isinstance(stdin, str) else stdin
            out, err = await asyncio.wait_for(process.communicate(data), timeout)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise RemoteError("SSH_TIMEOUT", "The command on the rental timed out.") from None
    key_text = access["privateKey"]
    clean = lambda raw: raw.decode(errors="replace").replace(key_text, "[redacted]")
    return process.returncode, clean(out), clean(err)


async def ssh_send(access, argv, source, *, progress=None, stall=300):
    """Run a fixed command on the rental with a local file as its input. Returns (exit_code, stdout, stderr).
    There is no overall time limit, because a large file takes as long as the connection needs;
    the transfer is abandoned only when no data moves for `stall` seconds."""
    validate_access(access)
    if not argv or any(not isinstance(a, str) or "\0" in a for a in argv):
        raise RemoteError("INVALID_SSH", "Invalid SSH command.")
    command = " ".join(_quote(a) for a in argv)
    with _key_file(access) as key, open(source, "rb") as handle:
        args = ["ssh", *ssh_options(access, key), f"{access['username']}@{access['host']}", command]
        process = await asyncio.create_subprocess_exec(
            *args, env=_environment(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        try:
            while True:
                chunk = await asyncio.to_thread(handle.read, 1 << 20)
                if not chunk:
                    break
                try:
                    process.stdin.write(chunk)
                    await asyncio.wait_for(process.stdin.drain(), stall)
                except (BrokenPipeError, ConnectionResetError):
                    break                                   # the far side stopped reading; its output says why
                if progress:
                    progress(len(chunk))
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                process.stdin.close()
            out, err = await asyncio.wait_for(process.communicate(), stall)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()
            raise RemoteError("UPLOAD_STALLED", "The upload to the rental stopped moving.") from None
        except BaseException:
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
    key_text = access["privateKey"]
    clean = lambda raw: raw.decode(errors="replace").replace(key_text, "[redacted]")
    return process.returncode, clean(out), clean(err)


class Tunnel:
    def __init__(self, process, port):
        self.process, self.port = process, port
        self.base_url = f"http://127.0.0.1:{port}"

    def alive(self):
        return self.process.returncode is None

    async def close(self):
        if self.alive():
            self.process.terminate()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.process.wait(), 5)
            if self.alive():
                self.process.kill()
                await self.process.wait()


def _free_port():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def tunnel_args(access, key_file, port):
    return ["ssh", "-N", "-L", f"127.0.0.1:{port}:127.0.0.1:{REMOTE_PORT}", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4",
            *ssh_options(access, key_file), f"{access['username']}@{access['host']}"]


async def open_tunnel(access, *, wait_seconds=30):
    """Forward a free local port to the rental's ComfyUI. The key file is removed once connected."""
    port = _free_port()
    with _key_file(access) as key:
        process = await asyncio.create_subprocess_exec(
            *tunnel_args(access, key, port), env=_environment(), stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        tunnel = Tunnel(process, port)
        for _ in range(wait_seconds * 4):
            if not tunnel.alive():
                raise RemoteError("TUNNEL_FAILED", "Could not open the connection to the rental.")
            try:
                _, writer = await asyncio.open_connection("127.0.0.1", port)
                writer.close()
                return tunnel
            except OSError:
                await asyncio.sleep(0.25)
        await tunnel.close()
        raise RemoteError("TUNNEL_FAILED", "The connection to the rental did not come up.")


def _script(name):
    return (Path(__file__).parent / name).read_text(encoding="utf-8")


async def bootstrap(access, python_path):
    """Run the fixed setup script. Returns the free disk bytes it reports."""
    if not isinstance(python_path, str) or not PYTHON_PATTERN.fullmatch(python_path):
        raise RemoteError("INVALID_PYTHON", "Unexpected Python path on the rental.")
    # The path (validated above) and the script both travel on stdin; the command line is fixed.
    code, out, err = await ssh_run(access, ["bash", "-s"], timeout=900,
                                   stdin=f"export UKIYO_PY={_quote(python_path)}\n" + _script("bootstrap.sh"))
    for line in reversed(out.splitlines()):
        parts = line.split()
        if code == 0 and len(parts) == 3 and parts[0] == "UKIYO_BOOT_OK" and parts[2].isdigit():
            return int(parts[2])
    tail = "\n".join((out + "\n" + err).strip().splitlines()[-15:])
    raise RemoteError("SETUP_FAILED", "Setting up ComfyUI on the rental failed:\n" + tail)


# Sent on stdin to "bash -s", followed by "url<TAB>directory<TAB>name" lines. Bash reads the
# function, then the single line "main"; main's "cat" takes the rest of stdin as data.
# Fixed text; no user input.
STAGE_SCRIPT = r"""main() {
set -euo pipefail
cd /workspace/ComfyUI 2>/dev/null || cd /root/ComfyUI
LIST="$(mktemp)"; cat > "$LIST"
total=0
while IFS=$'\t' read -r url dir name; do
  if [ -s "models/$dir/$name" ]; then total=$((total + $(wc -c < "models/$dir/$name"))); continue; fi
  size="$(curl -sIL "$url" | tr -d '\r' | awk '/^HTTP\//{v=0} tolower($1)=="content-length:"{v=$2} END{print v+0}')"
  if [ "$size" -le 0 ]; then echo "UKIYO_SIZE_UNKNOWN"; exit 4; fi
  total=$((total + size))
done < "$LIST"
if [ "$total" -gt 42949672960 ]; then echo "UKIYO_TOO_LARGE $total"; exit 3; fi
fetch() {
  [ -s "models/$2/$3" ] && return 0
  mkdir -p "$(dirname "models/$2/$3")"
  curl -fL --retry 3 -C - -sS -o "models/$2/$3.part" "$1" && mv "models/$2/$3.part" "models/$2/$3"
}
export -f fetch
tr '\t' '\n' < "$LIST" | xargs -d '\n' -n 3 -P 4 bash -c 'fetch "$@"' _
rm -f "$LIST"
echo UKIYO_MODELS_OK
}
main
"""


def model_lines(files):
    """Validate model files and return the lines sent to the staging script."""
    lines = []
    for item in files:
        url, directory, name = item.get("url"), item.get("directory"), item.get("name")
        if (not isinstance(url, str) or not url.startswith(MODEL_URL_PREFIX)
                or re.search(r"[\s'\"\\`$]", url) or any(ord(c) < 33 or ord(c) > 126 for c in url)):
            raise RemoteError("MODEL_REFUSED", "Models are downloaded only from https://huggingface.co/.")
        if not isinstance(directory, str) or not DIRECTORY_PATTERN.fullmatch(directory):
            raise RemoteError("MODEL_REFUSED", "Unexpected model folder.")
        if (not isinstance(name, str) or not name or name.startswith("/") or "\\" in name
                or any(part in ("", ".", "..") for part in name.split("/"))
                or not re.fullmatch(r"[A-Za-z0-9._/ +()-]+", name)):
            raise RemoteError("MODEL_REFUSED", "Unexpected model file name.")
        lines.append(f"{url}\t{directory}\t{name}")
    return lines


PACK_PATTERN = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")


def pack_name(name):
    """A custom node pack's folder (or single file) name, as used on the rental."""
    if not isinstance(name, str) or not PACK_PATTERN.fullmatch(name) or len(name) > 200:
        raise RemoteError("PACK_REFUSED", "Unexpected custom node folder name.")
    return name


def _safe_path(value):
    return (isinstance(value, str) and value and not value.startswith("/") and "\\" not in value
            and len(value) < 500 and all(ord(c) >= 32 and ord(c) != 127 for c in value)
            and all(part not in ("", ".", "..") for part in value.split("/")))


def upload_target(item):
    """Validate a model upload and return its path under the rental's models folder."""
    directory, name, size = item.get("directory"), item.get("name"), item.get("size")
    if (not _safe_path(directory) or not all(DIRECTORY_PATTERN.fullmatch(part) for part in directory.split("/"))
            or not _safe_path(name) or not isinstance(size, int) or isinstance(size, bool) or size <= 0):
        raise RemoteError("MODEL_REFUSED", "Unexpected model folder or file name.")
    return f"{directory}/{name}"


async def stage_models(access, files):
    """Download the workflow's models on the rental, four at a time, at most 40 GB."""
    lines = model_lines(files)
    if not lines:
        return
    code, out, err = await ssh_run(access, ["bash", "-s"], stdin=STAGE_SCRIPT + "\n".join(lines) + "\n", timeout=3600)
    if "UKIYO_TOO_LARGE" in out:
        raise RemoteError("MODELS_TOO_LARGE", "This workflow needs more than 40 GB of models.")
    if "UKIYO_SIZE_UNKNOWN" in out:
        raise RemoteError("MODELS_SIZE_UNKNOWN", "The size of a model could not be read, so it was not downloaded.")
    if code != 0 or "UKIYO_MODELS_OK" not in out:
        tail = "\n".join((out + "\n" + err).strip().splitlines()[-10:])
        raise RemoteError("MODELS_FAILED", "Downloading models on the rental failed:\n" + tail)


# ---------- models uploaded from this computer ----------
# Sent on stdin to "bash -s", followed by "size<TAB>path under models" lines. Fixed text; no user input.
UPLOAD_CHECK_SCRIPT = r"""main() {
set -euo pipefail
cd /workspace/ComfyUI 2>/dev/null || cd /root/ComfyUI
n=0
while IFS=$'\t' read -r size path; do
  n=$((n + 1))
  if [ -f "models/$path" ] && [ "$(( $(wc -c < "models/$path") ))" = "$size" ]; then echo "UKIYO_HAVE $n"; fi
done
echo "UKIYO_FREE $(df -B1 --output=avail . | tail -1)"
}
main
"""
# Run as: bash -c SCRIPT _ <path under models> <size>. The file itself arrives on stdin.
UPLOAD_RECEIVE_SCRIPT = r"""set -euo pipefail
cd /workspace/ComfyUI 2>/dev/null || cd /root/ComfyUI
ROOT="$(cd models && pwd -P)"
# The folder must really be inside models: a link planted there must not send anything elsewhere.
# The nearest folder that already exists is checked before anything is created, and the result after.
inside() { case "$(cd "$1" && pwd -P)/" in "$ROOT"/*) return 0;; esac; return 1; }
D="$(dirname "models/$1")"; P="$D"
while [ ! -d "$P" ]; do P="$(dirname "$P")"; done
inside "$P" || { echo UKIYO_OUTSIDE_MODELS; exit 6; }
mkdir -p "$D"
inside "$D" || { echo UKIYO_OUTSIDE_MODELS; exit 6; }
rm -f "models/$1.part"
if [ -L "models/$1" ]; then rm -f "models/$1"; fi
cat > "models/$1.part"
if [ "$(( $(wc -c < "models/$1.part") ))" != "$2" ]; then rm -f "models/$1.part"; echo UKIYO_SIZE_MISMATCH; exit 5; fi
mv "models/$1.part" "models/$1"
echo UKIYO_UPLOAD_OK
"""
UPLOAD_MARGIN = 1024 ** 3          # room left on the rental's disk for outputs and temporary files


async def upload_models(access, files, progress=None):
    """Copy model files from this computer to the rental's models folder. Files already there at the
    same size are skipped. progress(sent_bytes, total_bytes) is called as data moves."""
    targets = [upload_target(item) for item in files]
    if not targets:
        return 0
    lines = "".join(f"{item['size']}\t{target}\n" for item, target in zip(files, targets))
    code, out, err = await ssh_run(access, ["bash", "-s"], stdin=UPLOAD_CHECK_SCRIPT + lines, timeout=120)
    have, free = set(), None
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0] == "UKIYO_HAVE" and parts[1].isdigit():
            have.add(int(parts[1]) - 1)
        if len(parts) == 2 and parts[0] == "UKIYO_FREE" and parts[1].isdigit():
            free = int(parts[1])
    if code != 0 or free is None:
        tail = "\n".join((out + "\n" + err).strip().splitlines()[-10:])
        raise RemoteError("UPLOAD_FAILED", "Checking the rental before the upload failed:\n" + tail)
    todo = [(item, target) for index, (item, target) in enumerate(zip(files, targets)) if index not in have]
    total = sum(item["size"] for item, _ in todo)
    if total + UPLOAD_MARGIN > free:
        raise RemoteError("MODELS_TOO_LARGE", f"These models need {total / 1024 ** 3:.1f} GB, "
                                              f"but the GPU has {free / 1024 ** 3:.1f} GB of disk free.")
    sent = 0

    def moved(count):
        nonlocal sent
        sent += count
        if progress:
            progress(sent, total)

    for item, target in todo:
        if os.path.getsize(item["path"]) != item["size"]:
            raise RemoteError("UPLOAD_FAILED", f"The model \"{item['name']}\" changed while it was being prepared.")
        code, out, err = await ssh_send(access, ["bash", "-c", UPLOAD_RECEIVE_SCRIPT, "_", target, str(item["size"])],
                                        item["path"], progress=moved)
        if code != 0 or "UKIYO_UPLOAD_OK" not in out:
            tail = "\n".join((out + "\n" + err).strip().splitlines()[-5:])
            raise RemoteError("UPLOAD_FAILED", f"Uploading the model \"{item['name']}\" failed:\n" + tail)
    return total


# ---------- custom node packs copied from this computer ----------
# What never leaves this computer when a pack is copied. The rules lean towards leaving a file
# behind: a pack that then fails to load is reported by name, a copied login cannot be taken back.
QUIET_FOLDERS = {".git", "__pycache__"}
PRIVATE_FOLDERS = {".venv", "venv", "virtualenv", ".ssh", ".aws", ".gnupg", ".azure", ".kube", ".docker", ".gcloud",
                   "node_modules"}
PRIVATE_NAMES = {".netrc", "_netrc", "netrc", ".npmrc", ".pypirc", ".htpasswd", "htpasswd", ".git-credentials",
                 ".dockercfg", ".boto", ".s3cfg", "kubeconfig", "wallet.dat", ".vault-token", "pyvenv.cfg"}
PRIVATE_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".pkcs12", ".jks", ".keystore", ".ppk", ".kdbx", ".crt", ".cer",
                    ".der", ".p7b", ".p8", ".gpg", ".asc", ".keytab")
PRIVATE_PREFIXES = ("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", ".env")
PRIVATE_WORDS = ("credential", "secret", "password", "passwd", "api_key", "apikey", "api-key", "service_account",
                 "service-account", "private_key", "private-key", "privatekey")
PRIVATE_HINTS = ("auth", "login", "cookie")              # anywhere in a name: oauth.json, auth_config.json, logins/
PRIVATE_STEMS = {"session", "sessions"}
CODE_SUFFIXES = (".py", ".pyi", ".js", ".mjs", ".ts", ".css", ".html", ".md")
TOKENIZER_HINTS = ("tokeniz", "tokens_map", "added_tokens")   # tokenizer vocabulary, not a login


def _hinted(lower):
    """A name that points at a login: an env file, an auth, login, cookie or token name."""
    stem = lower.lstrip(".").split(".")[0]
    return ("env" in lower.split(".") or stem in PRIVATE_STEMS or any(hint in lower for hint in PRIVATE_HINTS)
            or ("token" in lower and not any(hint in lower for hint in TOKENIZER_HINTS)))


def is_private(name, path=None):
    """True for a file that may hold a login, key or token. Such files never leave this computer."""
    lower = name.lower()
    code = lower.endswith(CODE_SUFFIXES)
    if (lower in PRIVATE_NAMES or lower.endswith(PRIVATE_SUFFIXES) or lower.startswith(PRIVATE_PREFIXES)
            or any(word in lower for word in PRIVATE_WORDS)):
        return True
    if not code and _hinted(lower):
        return True
    if path is not None:
        try:
            with open(path, "rb") as handle:
                return b"PRIVATE KEY-----" in handle.read(4096)
        except OSError:
            return True                                     # unreadable: leave it behind
    return False


def is_private_folder(name, path=None):
    lower = name.lower()
    return (lower in PRIVATE_FOLDERS or any(word in lower for word in PRIVATE_WORDS) or _hinted(lower)
            or lower.startswith(".env") or (path is not None and os.path.exists(os.path.join(path, "pyvenv.cfg"))))


def pack_files(path):
    """The files of a pack that are copied, as [(absolute path, path inside the pack)], and the paths
    left behind as private. Version control, caches, virtual environments, links and anything that
    looks like a credential, key, token or login are left behind."""
    root = os.path.realpath(path)
    if os.path.isfile(root):
        private = is_private(os.path.basename(root), root)
        return ([] if private else [(root, "")]), ([os.path.basename(root)] if private else [])
    kept, left = [], []
    for folder, folders, files in os.walk(root):
        for name in list(folders):
            full = os.path.join(folder, name)
            if name.lower() in QUIET_FOLDERS:
                folders.remove(name)
            elif os.path.islink(full) or is_private_folder(name, full):
                folders.remove(name)
                left.append(os.path.relpath(full, root).replace(os.sep, "/") + "/")
        for name in files:
            full = os.path.join(folder, name)
            relative = os.path.relpath(full, root).replace(os.sep, "/")
            if os.path.islink(full) or not os.path.isfile(full) or is_private(name, full):
                left.append(relative)
                continue
            kept.append((full, relative))
    return sorted(kept, key=lambda item: item[1]), sorted(left)


def pack_fingerprint(files):
    digest = hashlib.sha256()
    for full, relative in files:
        info = os.stat(full)
        digest.update(f"{relative}\0{info.st_size}\0{info.st_mtime_ns}\n".encode())
    return digest.hexdigest()


def write_pack_archive(name, files, target):
    """Write the pack as a gzip tar whose only top-level entry is `name`."""
    def plain(info):
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        return info
    with tarfile.open(target, "w:gz", compresslevel=1) as archive:
        for full, relative in files:
            archive.add(full, arcname=f"{name}/{relative}" if relative else name, recursive=False, filter=plain)


# Run as: bash -c SCRIPT _ <pack name>. The archive arrives on stdin.
PACK_RECEIVE_SCRIPT = r"""set -euo pipefail
cd /workspace/ComfyUI 2>/dev/null || cd /root/ComfyUI
T="$(mktemp -d)"
tar -xzf - -C "$T"
[ -e "$T/$1" ]
rm -rf "custom_nodes/$1"
mv "$T/$1" "custom_nodes/$1"
rm -rf "$T"
echo UKIYO_PACK_OK
"""


def pending_packs(packs, synced):
    """The packs that differ from what the rental holds, as [(name, files, fingerprint, left behind)]."""
    pending = []
    for pack in packs:
        name = pack_name(pack["name"])
        files, left = pack_files(pack["path"])
        if not files:
            raise RemoteError("PACK_FAILED", f"The custom node pack \"{name}\" has no files that can be copied.")
        fingerprint = pack_fingerprint(files)
        if synced.get(name) != fingerprint:
            pending.append((name, files, fingerprint, left))
    return pending


async def sync_packs(access, python_path, packs, synced):
    """Copy the workflow's custom node packs to the rental, install what they require and restart
    the rental's ComfyUI so it loads them. `synced` ({name: fingerprint}) is updated; a pack that has
    not changed since it was last copied is skipped, and with nothing to copy nothing is restarted.
    Returns the notes the rental reported (failed installs, packs that did not import)."""
    if not isinstance(python_path, str) or not PYTHON_PATTERN.fullmatch(python_path):
        raise RemoteError("INVALID_PYTHON", "Unexpected Python path on the rental.")
    changed = []
    left_behind = []
    for name, files, fingerprint, left in await asyncio.to_thread(pending_packs, packs, synced):
        handle, archive = tempfile.mkstemp(prefix="ukiyo-pack-", suffix=".tar.gz")
        os.close(handle)
        try:
            await asyncio.to_thread(write_pack_archive, name, files, archive)
            code, out, err = await ssh_send(access, ["bash", "-c", PACK_RECEIVE_SCRIPT, "_", name], archive)
        finally:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(archive)
        if code != 0 or "UKIYO_PACK_OK" not in out:
            tail = "\n".join((out + "\n" + err).strip().splitlines()[-5:])
            raise RemoteError("PACK_FAILED", f"Copying the custom node pack \"{name}\" to the GPU failed:\n" + tail)
        changed.append((name, fingerprint))
        if left:
            left_behind.append(f"{name}: {len(left)} private-looking file(s) stayed on this computer ({', '.join(left[:20])}"
                               + (", …)" if len(left) > 20 else ")"))
    if not changed:
        return []
    names = "".join(name + "\n" for name, _ in changed)
    code, out, err = await ssh_run(access, ["bash", "-s"], timeout=1800,
                                   stdin=f"export UKIYO_PY={_quote(python_path)}\n" + _script("packs.sh") + names)
    if code != 0 or "UKIYO_PACKS_OK" not in out:
        tail = "\n".join((out + "\n" + err).strip().splitlines()[-10:])
        raise RemoteError("PACK_FAILED", "Installing custom nodes on the GPU failed:\n" + tail)
    synced.update(changed)
    return [line[len("UKIYO_PACK_NOTE "):] for line in out.splitlines() if line.startswith("UKIYO_PACK_NOTE ")] + left_behind


class RemoteComfy:
    """The rental's ComfyUI, reached through the tunnel."""

    def __init__(self, base_url):
        self.base_url = base_url.rstrip("/")

    def _session(self, total=60):
        return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=total))

    async def system_stats(self):
        async with self._session() as session, session.get(self.base_url + "/system_stats") as response:
            response.raise_for_status()
            return await response.json()

    async def node_names(self):
        """Every node class the rental's ComfyUI has loaded."""
        async with self._session(300) as session, session.get(self.base_url + "/object_info") as response:
            response.raise_for_status()
            return set(await response.json())

    async def upload_image(self, path):
        """Upload a local input image. Returns the name to use in the workflow."""
        path = Path(path)
        form = aiohttp.FormData()
        with open(path, "rb") as handle:
            form.add_field("image", handle, filename=path.name)
            form.add_field("overwrite", "true")
            async with self._session(600) as session, session.post(self.base_url + "/upload/image", data=form) as response:
                response.raise_for_status()
                saved = await response.json()
        return (saved["subfolder"] + "/" if saved.get("subfolder") else "") + saved["name"]

    async def submit(self, prompt, prompt_id):
        """Queue a workflow under our own id. Returns {"ok": True} or {"node_errors": …}."""
        body = {"prompt": prompt, "prompt_id": prompt_id}
        async with self._session() as session, session.post(self.base_url + "/prompt", json=body) as response:
            answer = await response.json(content_type=None)
            if response.status == 200:
                return {"ok": True}
            return {"node_errors": answer.get("node_errors") or {}, "error": answer.get("error")}

    async def job(self, prompt_id):
        async with self._session() as session, session.get(f"{self.base_url}/api/jobs/{prompt_id}") as response:
            if response.status == 404:
                return None
            response.raise_for_status()
            return await response.json()

    async def cancel(self, prompt_id):
        async with self._session() as session, session.post(f"{self.base_url}/api/jobs/{prompt_id}/cancel") as response:
            response.raise_for_status()
            return bool((await response.json()).get("cancelled"))

    async def download(self, item, out_dir):
        """Save one output item under out_dir. Never overwrites; refuses unsafe names."""
        filename, subfolder = item.get("filename"), item.get("subfolder") or ""
        for value in (filename, subfolder):
            parts = str(value).replace("\\", "/").split("/")
            if not isinstance(value, str) or value.startswith(("/", "\\")) or ".." in parts or ":" in value:
                raise RemoteError("OUTPUT_REFUSED", "The rental returned an unsafe file name.")
        if not filename or "/" in filename or "\\" in filename:
            raise RemoteError("OUTPUT_REFUSED", "The rental returned an unsafe file name.")
        folder = Path(out_dir)
        folder.mkdir(parents=True, exist_ok=True)
        root = folder.resolve()
        for part in [p for p in subfolder.replace("\\", "/").split("/") if p]:
            # Create one level at a time and never walk through a link out of the chosen folder.
            folder = folder / part
            if folder.is_symlink():
                raise RemoteError("OUTPUT_REFUSED", "The output folder leads outside the chosen folder.")
            folder.mkdir(exist_ok=True)
        if not folder.resolve().is_relative_to(root):
            raise RemoteError("OUTPUT_REFUSED", "The output folder leads outside the chosen folder.")
        query = urlencode({"filename": filename, "subfolder": subfolder, "type": item.get("type") or "output"})
        full = RemoteError("DISK_FULL", "There is not enough room on this computer for the output.")
        async with self._session(3600) as session, session.get(f"{self.base_url}/view?{query}") as response:
            response.raise_for_status()
            size = response.content_length
            if size is not None and size > shutil.disk_usage(folder).free:
                raise full
            target, handle = _exclusive(folder, filename)
            try:
                with handle:
                    async for chunk in response.content.iter_chunked(1 << 20):
                        # The length is not always announced, so keep checking as the file grows.
                        if len(chunk) > shutil.disk_usage(folder).free:
                            raise full
                        handle.write(chunk)
            except BaseException:
                target.unlink(missing_ok=True)
                raise
        return target


def _exclusive(folder, filename):
    """Open a new file for writing; add _ukiyo_<n> rather than overwrite."""
    stem, suffix = os.path.splitext(filename)
    for n in range(0, 10000):
        target = folder / (filename if n == 0 else f"{stem}_ukiyo_{n}{suffix}")
        try:
            return target, open(target, "xb")
        except FileExistsError:
            continue
    raise RemoteError("OUTPUT_REFUSED", "Too many files with the same name.")
