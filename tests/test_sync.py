"""rc3 tests: custom node packs and model files copied to the rental.

A stand-in `ssh` runs the remote command on this computer inside a stand-in
ComfyUI folder, so the real scripts and the real transfer code are exercised."""
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ukiyo import remote
from ukiyo.remote import RemoteError

KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKEKEYFAKEKEY\n-----END OPENSSH PRIVATE KEY-----\n"
CD = "cd /workspace/ComfyUI 2>/dev/null || cd /root/ComfyUI"
ACCESS = {"host": "127.0.0.1", "port": 1, "username": "root", "privateKey": KEY,
          "deploymentId": "6565d366-3511-4a98-ab88-9354c6ec6ec6"}


def stub(path, text):
    path.write_text(text)
    path.chmod(0o755)


class RentalCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.work = Path(os.path.realpath(tempfile.mkdtemp()))
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", str(self.work)]))
        self.comfy = self.work / "ComfyUI"
        (self.comfy / "custom_nodes").mkdir(parents=True)
        (self.comfy / "models").mkdir()
        self.bin = self.work / "bin"
        self.bin.mkdir()
        self.log = self.work / "calls.log"
        self.log.write_text("")
        (self.work / "free").write_text(str(40 * 1024 ** 3))
        (self.work / "tmp").mkdir()
        # ssh: run the last argument (the remote command) here, and record that ssh was used.
        stub(self.bin / "ssh", f'#!/bin/bash\necho ssh >> "{self.log}"\nfor last; do :; done\nexec bash -c "$last"\n')
        stub(self.bin / "df", f'#!/bin/bash\necho Avail; cat "{self.work}/free"\n')
        stub(self.bin / "pkill", f'#!/bin/bash\necho "pkill $*" >> "{self.log}"\n')
        # curl: the first probe after the restart finds ComfyUI down, later probes find it up.
        stub(self.bin / "curl", f'#!/bin/bash\nif [ -e "{self.work}/up" ]; then exit 0; fi\ntouch "{self.work}/up"; exit 7\n')
        self.python = self.work / "python"
        stub(self.python, f'#!/bin/bash\necho "python[$(basename "$PWD")] $*" >> "{self.log}"\n'
                          f'if [ "$1" = "-c" ]; then echo 2.5.1; fi\nif [ -e "{self.work}/fail-pip" ] && [ "$2" = "pip" ]; then echo "no matching distribution" >&2; exit 1; fi\n')
        patches = [mock.patch.dict(os.environ, {"HOME": str(self.work / "home"), "PATH": f"{self.bin}:/usr/bin:/bin"}),
                   mock.patch.object(remote, "UPLOAD_CHECK_SCRIPT", self.local(remote.UPLOAD_CHECK_SCRIPT)),
                   mock.patch.object(remote, "UPLOAD_RECEIVE_SCRIPT", self.local(remote.UPLOAD_RECEIVE_SCRIPT)),
                   mock.patch.object(remote, "PACK_RECEIVE_SCRIPT", self.local(remote.PACK_RECEIVE_SCRIPT)),
                   mock.patch.object(remote, "_script", lambda name: self.local(
                       (Path(remote.__file__).parent / name).read_text()).replace("/tmp/", f"{self.work}/tmp/"))]
        (self.work / "home").mkdir()
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def local(self, script):
        changed = script.replace(CD, f"cd '{self.comfy}'")
        self.assertNotEqual(changed, script)
        return changed

    def calls(self):
        return self.log.read_text().splitlines()

    def leftovers(self):
        folder = self.work / "home" / ".ukiyo"
        return [p.name for p in folder.iterdir() if p.name != "known_hosts"] if folder.exists() else []


def make_pack(root, name="ComfyUI-Example-Pack"):
    pack = Path(root) / name
    files = {"__init__.py": "NODE_CLASS_MAPPINGS = {}\n", "nodes/a.py": "x = 1\n", "requirements.txt": "einops\n",
             "install.py": "print('hi')\n", "tokenizer.json": "{}", "special_tokens_map.json": "{}",
             "added_tokens.json": "{}", "count_tokens.py": "x = 1\n", "web/panel.js": "//\n",
             # everything below must stay on this computer
             ".git/config": "[remote]\n", "__pycache__/a.pyc": "x", ".venv/lib/x.py": "x", ".env": "A=1\n",
             ".env.local": "A=1\n", "prod.env": "A=1\n", "certs/server.pem": "x", "certs/server.key": "x",
             "id_ed25519": "x", "id_ed25519.pub": "x", "credentials.json": "{}", "client_secret_123.json": "{}",
             "config/api_key.txt": "sk-1", "auth.json": "{}", "token.json": "{}", ".netrc": "x", ".ssh/config": "x",
             "notes.txt": "-----BEGIN RSA PRIVATE KEY-----\nabc\n", "my_secrets.yaml": "a: b\n",
             # found by the independent verifier
             "hf_token": "x", "access_token.txt": "x", "auth.yaml": "x", "authentication.json": "{}",
             "config/credentials/default.json": "{}", "secrets/production.json": "{}", "production.env.local": "A=1\n",
             "certs/client.crt": "x", "secrets.py": "KEY = 'x'\n", "env/pyvenv.cfg": "home = /usr\n", "env/lib/site.py": "x",
             "node_modules/x/index.js": "//\n", "passwords.txt": "x", "cookies.json": "{}", "github-token": "x",
             "keys/private_key.txt": "x", "auth/default.json": "{}", "authentication/provider.json": "{}",
             "tokens/huggingface.json": "{}", "login/account.json": "{}", "cookies/browser.json": "{}",
             ".env.d/production.json": "{}", "auth_config.json": "{}", "oauth.json": "{}", "token_hf.txt": "x",
             "sessions/a.json": "{}", "late.txt": "x" * 300 + "\n-----BEGIN OPENSSH PRIVATE KEY-----\n"}
    for relative, text in files.items():
        path = pack / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    os.symlink("/etc/hosts", pack / "outside-link")
    return pack


KEPT = ["__init__.py", "added_tokens.json", "count_tokens.py", "install.py", "nodes/a.py", "requirements.txt",
        "special_tokens_map.json", "tokenizer.json", "web/panel.js"]


class PackFilesTest(unittest.TestCase):
    def test_private_file_names(self):
        for name in (".env", ".ENV", ".env.production", "local.env", "a.pem", "a.KEY", "store.p12", "x.pfx", "k.jks",
                     "id_rsa", "id_rsa.pub", "id_ecdsa", ".netrc", ".npmrc", ".pypirc", ".git-credentials", "auth.json",
                     "token.json", "credentials", "credentials.json", "aws_credentials.txt", "client_secret.json",
                     "secrets.toml", "api_key.txt", "apikey", "service_account.json", "putty.ppk", "hf_token",
                     "access_token.txt", "auth.yaml", "authentication.json", "production.env.local", "client.crt", "secrets.py",
                     "credentials.py", "pyvenv.cfg", "passwords.txt", "cookies.json", "github-token", ".token", "token.txt",
                     "tokens.json", "login.json", "private_key.txt", "server.cer", "kubeconfig", "auth_config.json",
                     "oauth.json", "token_hf.txt", "my_token_file", "login_state.json", "cookie.txt", "session.json"):
            self.assertTrue(remote.is_private(name), name)
        for name in ("auth", "authentication", "tokens", "login", "cookies", ".env", ".env.d", "oauth", "secrets", "credentials",
                     "my_passwords", "venv", "node_modules", "sessions"):
            self.assertTrue(remote.is_private_folder(name), name)
        for name in ("nodes", "web", "tokenizer", "tokenizers", "models", "utils", "environment", "js"):
            self.assertFalse(remote.is_private_folder(name), name)
        for name in ("__init__.py", "nodes.py", "tokenizer.json", "tokenizer_config.json", "special_tokens_map.json",
                     "added_tokens.json", "count_tokens.py", "auth.py", "env.py", "login.js", "requirements.txt", "keyboard.js",
                     "environment.yaml", "README.md", "model.safetensors", "keys.py", "config.json", "pyproject.toml"):
            self.assertFalse(remote.is_private(name), name)

    def test_only_safe_files_of_a_pack_are_taken(self):
        with tempfile.TemporaryDirectory() as root:
            pack = make_pack(root)
            files, left = remote.pack_files(str(pack))
            self.assertEqual([relative for _, relative in files], KEPT)
            self.assertGreaterEqual(len(left), 30)
            for expected in (".env", "hf_token", "config/credentials/", "secrets/", "env/", ".venv/", "outside-link", "late.txt"):
                self.assertIn(expected, left)
            self.assertFalse(any(".git" in item or "__pycache__" in item for item in left))
            archive = Path(root) / "pack.tar.gz"
            remote.write_pack_archive(pack.name, files, archive)
            with tarfile.open(archive) as tar:
                self.assertEqual(sorted(tar.getnames()), sorted(f"{pack.name}/{k}" for k in KEPT))
                self.assertTrue(all(member.isfile() and member.uid == 0 for member in tar.getmembers()))

    def test_fingerprint_changes_with_the_files(self):
        with tempfile.TemporaryDirectory() as root:
            pack = make_pack(root)
            before = remote.pack_fingerprint(remote.pack_files(str(pack))[0])
            self.assertEqual(before, remote.pack_fingerprint(remote.pack_files(str(pack))[0]))
            (pack / ".env").write_text("B=2\n")                      # a file that is left behind
            self.assertEqual(before, remote.pack_fingerprint(remote.pack_files(str(pack))[0]))
            (pack / "nodes" / "a.py").write_text("x = 22\n")
            self.assertNotEqual(before, remote.pack_fingerprint(remote.pack_files(str(pack))[0]))

    def test_scripts_are_valid_bash(self):
        scripts = [remote.UPLOAD_CHECK_SCRIPT, remote.UPLOAD_RECEIVE_SCRIPT, remote.PACK_RECEIVE_SCRIPT,
                   (Path(remote.__file__).parent / "packs.sh").read_text()]
        for script in scripts:
            result = subprocess.run(["bash", "-n", "-c", script], capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
        packs = scripts[-1]
        self.assertIn("-c /tmp/torch.lock -r requirements.txt", packs)
        self.assertNotIn("--disable-all-custom-nodes", packs)
        self.assertIn("--listen 127.0.0.1 --port 8188", packs)


class SyncPacksTest(RentalCase):
    async def test_pack_is_copied_installed_and_loaded_once(self):
        pack = make_pack(self.work / "local")
        single = self.work / "local" / "single_node.py"
        single.write_text("NODE_CLASS_MAPPINGS = {}\n")
        packs = [{"name": pack.name, "path": str(pack)}, {"name": "single_node.py", "path": str(single)}]
        synced = {}
        notes = await remote.sync_packs(ACCESS, str(self.python), packs, synced)
        self.assertEqual(len(notes), 1)
        self.assertIn("private-looking file(s) stayed on this computer", notes[0])
        landed = self.comfy / "custom_nodes" / pack.name
        self.assertEqual(sorted(p.relative_to(landed).as_posix() for p in landed.rglob("*") if p.is_file()), KEPT)
        self.assertEqual((self.comfy / "custom_nodes" / "single_node.py").read_text(), "NODE_CLASS_MAPPINGS = {}\n")
        calls = self.calls()
        self.assertIn(f"python[{pack.name}] -m pip install -q -c {self.work}/tmp/torch.lock -r requirements.txt", calls)
        self.assertIn(f"python[{pack.name}] install.py", calls)
        self.assertIn("pkill -f main.py --listen 127.0.0.1 --port 8188", calls)
        self.assertIn("python[ComfyUI] main.py --listen 127.0.0.1 --port 8188 --offline --disable-metadata", calls)
        self.assertEqual(calls.count("ssh"), 3)                      # two copies, one install and restart
        self.assertEqual(set(synced), {pack.name, "single_node.py"})
        self.assertEqual(self.leftovers(), [])

        # Nothing changed: nothing is copied and ComfyUI is not restarted.
        self.log.write_text("")
        self.assertEqual(await remote.sync_packs(ACCESS, str(self.python), packs, synced), [])
        self.assertEqual(self.calls(), [])

        # One file changed: only that pack is copied again, replacing the old copy.
        (landed / "stale.py").write_text("old\n")
        (pack / "nodes" / "a.py").write_text("x = 2\n")
        (self.work / "up").unlink()
        await remote.sync_packs(ACCESS, str(self.python), packs, synced)
        self.assertEqual(self.calls().count("ssh"), 2)
        self.assertEqual((landed / "nodes" / "a.py").read_text(), "x = 2\n")
        self.assertFalse((landed / "stale.py").exists())

    async def test_failed_requirements_and_failed_imports_are_reported(self):
        pack = make_pack(self.work / "local")
        (self.work / "fail-pip").write_text("")
        stub(self.bin / "grep", '#!/bin/bash\necho "   0.0 seconds (IMPORT FAILED): /workspace/ComfyUI/custom_nodes/ComfyUI-Example-Pack"\n')
        synced = {}
        notes = await remote.sync_packs(ACCESS, str(self.python), [{"name": pack.name, "path": str(pack)}], synced)
        self.assertEqual(len(notes), 3)
        self.assertIn("installing its requirements failed", notes[0])
        self.assertIn("no matching distribution", notes[0])
        self.assertIn("(IMPORT FAILED)", notes[1])
        self.assertIn(pack.name, synced)

    async def test_copy_that_fails_is_an_error_and_is_not_remembered(self):
        pack = make_pack(self.work / "local")
        stub(self.bin / "ssh", '#!/bin/bash\ncat > /dev/null\necho "Permission denied" >&2\nexit 255\n')
        synced = {}
        with self.assertRaises(RemoteError) as caught:
            await remote.sync_packs(ACCESS, str(self.python), [{"name": pack.name, "path": str(pack)}], synced)
        self.assertEqual(caught.exception.code, "PACK_FAILED")
        self.assertIn("Permission denied", caught.exception.message)
        self.assertEqual(synced, {})
        self.assertEqual(self.leftovers(), [])

    async def test_restart_that_fails_is_an_error(self):
        pack = make_pack(self.work / "local")
        stub(self.bin / "curl", "#!/bin/bash\nexit 7\n")
        stub(self.bin / "seq", "#!/bin/bash\necho 1\n")
        stub(self.bin / "sleep", "#!/bin/bash\nexit 0\n")
        with self.assertRaises(RemoteError) as caught:
            await remote.sync_packs(ACCESS, str(self.python), [{"name": pack.name, "path": str(pack)}], {})
        self.assertEqual(caught.exception.code, "PACK_FAILED")
        self.assertIn("UKIYO_RESTART_FAILED", caught.exception.message)

    async def test_unsafe_names_and_paths_are_refused_before_any_connection(self):
        pack = make_pack(self.work / "local")
        for name in ("../x", "a b", "a;rm -rf x", ".git", "", "a/b"):
            with self.assertRaises(RemoteError):
                await remote.sync_packs(ACCESS, str(self.python), [{"name": name, "path": str(pack)}], {})
        with self.assertRaises(RemoteError):
            await remote.sync_packs(ACCESS, "python; rm -rf /", [{"name": pack.name, "path": str(pack)}], {})
        empty = self.work / "local" / "empty-pack"
        (empty / ".git").mkdir(parents=True)
        with self.assertRaises(RemoteError):
            await remote.sync_packs(ACCESS, str(self.python), [{"name": "empty-pack", "path": str(empty)}], {})
        self.assertEqual(self.calls(), [])


class UploadModelsTest(RentalCase):
    def model(self, name="sub/my model (v2).safetensors", directory="checkpoints", size=3 * 1024 * 1024 + 17):
        path = self.work / "local-models" / directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(os.urandom(size))
        return {"directory": directory, "name": name, "path": str(path), "size": size}

    async def test_model_is_uploaded_whole_then_skipped(self):
        first, second = self.model(), self.model("detector.pt", "ultralytics/bbox", 5000)
        seen = []
        total = await remote.upload_models(ACCESS, [first, second], progress=lambda sent, of: seen.append((sent, of)))
        self.assertEqual(total, first["size"] + second["size"])
        for item in (first, second):
            landed = self.comfy / "models" / item["directory"] / item["name"]
            self.assertEqual(landed.read_bytes(), Path(item["path"]).read_bytes())
            self.assertFalse(Path(str(landed) + ".part").exists())
        self.assertEqual(seen[-1], (total, total))
        self.assertTrue(all(a[0] < b[0] for a, b in zip(seen, seen[1:])))
        self.assertEqual(self.leftovers(), [])

        self.log.write_text("")
        seen.clear()
        self.assertEqual(await remote.upload_models(ACCESS, [first, second], progress=lambda *a: seen.append(a)), 0)
        self.assertEqual((self.calls(), seen), (["ssh"], []))         # the check only; no file is sent again

        # A file of another size under the same name is replaced.
        Path(second["path"]).write_bytes(b"y" * 6000)
        second["size"] = 6000
        self.assertEqual(await remote.upload_models(ACCESS, [first, second]), 6000)
        self.assertEqual((self.comfy / "models" / "ultralytics/bbox/detector.pt").read_bytes(), b"y" * 6000)

    async def test_disk_too_small_sends_nothing(self):
        item = self.model(size=4096)
        (self.work / "free").write_text(str(remote.UPLOAD_MARGIN + 4095))
        with self.assertRaises(RemoteError) as caught:
            await remote.upload_models(ACCESS, [item])
        self.assertEqual(caught.exception.code, "MODELS_TOO_LARGE")
        self.assertEqual(self.calls(), ["ssh"])
        self.assertFalse((self.comfy / "models" / "checkpoints").exists())
        (self.work / "free").write_text(str(remote.UPLOAD_MARGIN + 4096))
        self.assertEqual(await remote.upload_models(ACCESS, [item]), 4096)

    async def test_file_that_arrives_short_is_removed(self):
        target = self.comfy / "models" / "vae" / "a.safetensors"
        result = subprocess.run(["bash", "-c", remote.UPLOAD_RECEIVE_SCRIPT, "_", "vae/a.safetensors", "10"],
                                input=b"12345", capture_output=True, env={"PATH": os.environ["PATH"]})
        self.assertEqual((result.returncode, result.stdout.strip()), (5, b"UKIYO_SIZE_MISMATCH"))
        self.assertFalse(target.exists() or Path(str(target) + ".part").exists())

    async def test_link_on_the_rental_cannot_send_a_model_outside_models(self):
        outside = self.work / "outside"
        outside.mkdir()
        os.symlink(outside, self.comfy / "models" / "checkpoints")
        item = self.model(name="file.bin", size=2048)
        with self.assertRaises(RemoteError) as caught:
            await remote.upload_models(ACCESS, [item])
        self.assertEqual(caught.exception.code, "UPLOAD_FAILED")
        self.assertIn("UKIYO_OUTSIDE_MODELS", caught.exception.message)
        self.assertEqual(list(outside.iterdir()), [])
        nested = self.model(name="nested/deep/file.bin", size=2048)       # nothing is created through the link either
        with self.assertRaises(RemoteError):
            await remote.upload_models(ACCESS, [nested])
        self.assertEqual(list(outside.iterdir()), [])
        # A planted .part link, and a planted final link, are replaced by a real file inside models.
        victim = self.work / "victim.txt"
        victim.write_text("keep me")
        other = self.model(name="b.bin", directory="vae", size=1024)
        (self.comfy / "models" / "vae").mkdir()
        os.symlink(victim, self.comfy / "models" / "vae" / "b.bin.part")
        os.symlink(victim, self.comfy / "models" / "vae" / "b.bin")
        (self.work / "free").write_text(str(40 * 1024 ** 3))
        self.assertEqual(await remote.upload_models(ACCESS, [other]), 1024)
        landed = self.comfy / "models" / "vae" / "b.bin"
        self.assertEqual((victim.read_text(), landed.is_symlink(), landed.read_bytes()),
                         ("keep me", False, Path(other["path"]).read_bytes()))

    async def test_changed_or_unsafe_files_are_refused(self):
        item = self.model(size=2048)
        Path(item["path"]).write_bytes(b"x" * 100)
        with self.assertRaises(RemoteError) as caught:
            await remote.upload_models(ACCESS, [item])
        self.assertEqual(caught.exception.code, "UPLOAD_FAILED")
        self.log.write_text("")
        for change in ({"directory": "../x"}, {"directory": "a b"}, {"name": "../a"}, {"name": "/abs"}, {"name": "a\tb"},
                       {"name": "a\\b"}, {"size": 0}, {"size": "5"}, {"name": ""}):
            with self.assertRaises(RemoteError) as caught:
                await remote.upload_models(ACCESS, [{**item, **change}])
            self.assertEqual(caught.exception.code, "MODEL_REFUSED", change)
        self.assertEqual(self.calls(), [])
        self.assertEqual(await remote.upload_models(ACCESS, []), 0)

    async def test_upload_that_fails_is_an_error(self):
        item = self.model(size=2048)
        stub(self.bin / "ssh", f'#!/bin/bash\nfor last; do :; done\ncase "$last" in *UKIYO_UPLOAD_OK*) cat > /dev/null; echo "Connection reset" >&2; exit 255;; esac\nexec bash -c "$last"\n')
        with self.assertRaises(RemoteError) as caught:
            await remote.upload_models(ACCESS, [item])
        self.assertEqual(caught.exception.code, "UPLOAD_FAILED")
        self.assertIn("Connection reset", caught.exception.message)
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
