"""Step 5 tests. The ComfyUI tests run against comfy-guest on port 8189
(tests/dev_servers.sh start guest), which stands in for the rental."""
import asyncio
import os
import subprocess
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest import mock

from ukiyo import remote
from ukiyo.remote import RemoteComfy, RemoteError

GUEST = "http://127.0.0.1:8189"
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKEKEYFAKEKEY\n-----END OPENSSH PRIVATE KEY-----\n"


def setUpModule():
    script = Path(__file__).with_name("dev_servers.sh")
    subprocess.run(["bash", str(script), "start", "guest"], check=True, capture_output=True, timeout=240)


def access(**changes):
    value = {"host": "127.0.0.1", "port": 1, "username": "root", "privateKey": KEY,
             "deploymentId": "6565d366-3511-4a98-ab88-9354c6ec6ec6"}
    value.update(changes)
    return value


class HomeCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.home = tempfile.TemporaryDirectory()
        self.addCleanup(self.home.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.home.name})
        env.start()
        self.addCleanup(env.stop)
        self.ukiyo = Path(self.home.name) / ".ukiyo"

    def leftovers(self):
        return [p.name for p in self.ukiyo.iterdir() if p.name != "known_hosts"] if self.ukiyo.exists() else []


class SshTest(HomeCase):
    def test_argument_list_equals_the_cli_options(self):
        a = access()
        known = self.ukiyo / "known_hosts"
        self.assertEqual(remote.ssh_options(a, "/k/identity"), [
            "-F", "/dev/null", "-T", "-i", "/k/identity", "-p", "1",
            "-o", "BatchMode=yes", "-o", "IdentitiesOnly=yes", "-o", "ConnectTimeout=15",
            "-o", "StrictHostKeyChecking=accept-new", "-o", "HostKeyAlias=ukiyo-" + a["deploymentId"],
            "-o", f'UserKnownHostsFile="{known}"'])
        self.assertEqual(known.stat().st_mode & 0o777, 0o600)
        self.assertEqual(remote.tunnel_args(a, "/k/identity", 40000)[:9], [
            "ssh", "-N", "-L", "127.0.0.1:40000:127.0.0.1:8188", "-o", "ExitOnForwardFailure=yes",
            "-o", "ServerAliveInterval=15", "-o"])
        self.assertIn("ServerAliveCountMax=4", remote.tunnel_args(a, "/k/identity", 40000))

    async def test_bad_access_is_refused_before_any_process_starts(self):
        bad = [access(host="-oProxyCommand=x"), access(host="a b"), access(host=""), access(port=0),
               access(port=70000), access(port="22"), access(username="root;id"), access(username="-l"),
               access(privateKey="nope"), access(deploymentId="x y"), access(deploymentId="../x"),
               access(host="127.0.0.1\n"), access(username="root\n"), access(deploymentId="abc\n")]
        with mock.patch("asyncio.create_subprocess_exec", side_effect=AssertionError("process started")):
            for value in bad:
                for call in (remote.ssh_run(value, ["true"]), remote.open_tunnel(value),
                             remote.bootstrap(value, "/venv/main/bin/python"),
                             remote.stage_models(value, [{"url": "https://huggingface.co/a/b", "directory": "vae", "name": "v.safetensors"}])):
                    with self.assertRaises(RemoteError):
                        await call
            with self.assertRaises(RemoteError):
                await remote.ssh_run(access(), [])
            with self.assertRaises(RemoteError):
                await remote.ssh_run(access(), ["a\0b"])
            with self.assertRaises(RemoteError):
                await remote.bootstrap(access(), "/venv/bin/python; rm -rf /")
            with self.assertRaises(RemoteError):
                await remote.bootstrap(access(), "/venv/main/bin/python\n")
        self.assertEqual(self.leftovers(), [])

    async def test_key_file_is_private_while_ssh_runs_and_gone_after(self):
        seen = {}

        class Process:
            returncode = 0

            async def communicate(self, data):
                return b"out " + KEY.encode(), b""

        async def fake_exec(*args, **kwargs):
            key = Path(args[args.index("-i") + 1])
            seen.update(args=args, mode=key.stat().st_mode & 0o777, text=key.read_text(),
                        folder=key.parent.stat().st_mode & 0o777, env=kwargs["env"])
            return Process()

        with mock.patch("asyncio.create_subprocess_exec", fake_exec):
            code, out, err = await remote.ssh_run(access(), ["echo", "it's"], stdin="data")
        self.assertEqual((seen["mode"], seen["folder"], seen["text"]), (0o600, 0o700, KEY))
        self.assertEqual(seen["args"][0], "ssh")
        self.assertEqual(seen["args"][-2:], ("root@127.0.0.1", "'echo' 'it'\\''s'"))
        self.assertEqual(list(seen["env"]), ["PATH"])
        self.assertNotIn("FAKEKEY", out)
        self.assertEqual(self.leftovers(), [])

    async def test_real_ssh_failure_leaves_no_key_file(self):
        code, out, err = await remote.ssh_run(access(), ["true"], timeout=30)
        self.assertNotEqual(code, 0)
        self.assertEqual(self.leftovers(), [])
        with self.assertRaises(RemoteError) as caught:
            await remote.open_tunnel(access(), wait_seconds=20)
        self.assertEqual(caught.exception.code, "TUNNEL_FAILED")
        self.assertEqual(self.leftovers(), [])

    async def test_bootstrap_reads_free_disk_or_raises_with_the_log_tail(self):
        async def ok(a, argv, **kw):
            self.assertEqual(argv, ["bash", "-s"])
            self.assertTrue(kw["stdin"].startswith("export UKIYO_PY='/venv/main/bin/python'\nset -euo pipefail"))
            self.assertIn("UKIYO_BOOT_OK", kw["stdin"])
            return 0, "noise\nUKIYO_BOOT_OK /root/ComfyUI 50903154688\n", ""

        async def broken(a, argv, **kw):
            return 1, "", "line1\nERROR: torch changed\n"

        with mock.patch.object(remote, "ssh_run", ok):
            self.assertEqual(await remote.bootstrap(access(), "/venv/main/bin/python"), 50903154688)
        with mock.patch.object(remote, "ssh_run", broken):
            with self.assertRaises(RemoteError) as caught:
                await remote.bootstrap(access(), "/venv/main/bin/python")
        self.assertIn("torch changed", caught.exception.message)


class ModelTest(HomeCase):
    def test_model_checks(self):
        good = {"url": "https://huggingface.co/org/repo/resolve/main/a.safetensors", "directory": "checkpoints", "name": "sub/a.safetensors"}
        self.assertEqual(remote.model_lines([good]), [f"{good['url']}\tcheckpoints\tsub/a.safetensors"])
        for change in ({"url": "https://example.com/a.safetensors"}, {"url": "http://huggingface.co/a"},
                       {"url": "https://huggingface.co.evil.example/a"}, {"url": "https://huggingface.co/a b"},
                       {"url": "https://huggingface.co/a\tb"}, {"url": "https://huggingface.co/$(id)"},
                       {"name": "../a.safetensors"}, {"name": "a/../../b"}, {"name": "/abs.safetensors"},
                       {"name": ""}, {"name": "a\tb"}, {"name": "a;b"}, {"directory": "../x"}, {"directory": "a/b"},
                       {"directory": ""}, {"directory": "vae\n"}, {"name": "m\n"}, {"name": "m\nx\ty\tz"},
                       {"url": good["url"] + "\n"}):
            with self.assertRaises(RemoteError, msg=change):
                remote.model_lines([{**good, **change}])

    async def test_stage_models_sends_data_on_stdin_only(self):
        calls = []

        async def run(a, argv, **kw):
            calls.append((argv, kw))
            return 0, "UKIYO_MODELS_OK\n", ""

        files = [{"url": "https://huggingface.co/o/r/resolve/main/m.safetensors", "directory": "vae", "name": "m.safetensors"}]
        with mock.patch.object(remote, "ssh_run", run):
            await remote.stage_models(access(), files)
            await remote.stage_models(access(), [])
        self.assertEqual(len(calls), 1)
        argv, kw = calls[0]
        self.assertEqual(argv, ["bash", "-s"])
        self.assertEqual(kw["stdin"], remote.STAGE_SCRIPT + files[0]["url"] + "\tvae\tm.safetensors\n")

        async def unknown(a, argv, **kw):
            return 4, "UKIYO_SIZE_UNKNOWN\n", ""

        with mock.patch.object(remote, "ssh_run", unknown):
            with self.assertRaises(RemoteError) as caught:
                await remote.stage_models(access(), files)
        self.assertEqual(caught.exception.code, "MODELS_SIZE_UNKNOWN")

        async def too_large(a, argv, **kw):
            return 3, "UKIYO_TOO_LARGE 99999999999\n", ""

        with mock.patch.object(remote, "ssh_run", too_large):
            with self.assertRaises(RemoteError) as caught:
                await remote.stage_models(access(), files)
        self.assertEqual(caught.exception.code, "MODELS_TOO_LARGE")

    def test_stage_script_is_valid_bash_with_the_fixed_limits(self):
        result = subprocess.run(["bash", "-n", "-c", remote.STAGE_SCRIPT], capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(remote.STAGE_SCRIPT.startswith("main() {\n") and remote.STAGE_SCRIPT.endswith("}\nmain\n"))
        self.assertIn('if [ "$size" -le 0 ]; then echo "UKIYO_SIZE_UNKNOWN"; exit 4; fi', remote.STAGE_SCRIPT)

    def test_size_check_reads_only_the_final_response(self):
        # The exact size expression from the staging script, fed recorded header sets.
        import re
        awk = re.search(r"\| (awk '.*?')\)\"", remote.STAGE_SCRIPT).group(1)
        cases = {"HTTP/2 302\r\ncontent-length: 120\r\n\r\nHTTP/2 200\r\ntransfer-encoding: chunked\r\n\r\n": "0",
                 "HTTP/2 302\r\nContent-Length: 120\r\n\r\nHTTP/2 200\r\nContent-Length: 6938078334\r\n\r\n": "6938078334",
                 "HTTP/1.1 200 OK\r\nContent-Type: x\r\n\r\n": "0"}
        for headers, expected in cases.items():
            result = subprocess.run(["bash", "-c", "tr -d '\\r' | " + awk], input=headers, capture_output=True, text=True)
            self.assertEqual(result.stdout.strip(), expected, headers)

    def test_model_set_limit_counts_files_already_on_the_rental(self):
        # Run the real size check with a stand-in ComfyUI folder and a stand-in curl that reports 25 GiB.
        with tempfile.TemporaryDirectory() as work:
            comfy = Path(work) / "ComfyUI"
            (comfy / "models" / "vae").mkdir(parents=True)
            bin_dir = Path(work) / "bin"
            bin_dir.mkdir()
            (bin_dir / "curl").write_text("#!/bin/sh\nprintf 'HTTP/2 200\\r\\ncontent-length: 26843545600\\r\\n\\r\\n'\n")
            (bin_dir / "curl").chmod(0o755)
            script = remote.STAGE_SCRIPT.replace("cd /workspace/ComfyUI 2>/dev/null || cd /root/ComfyUI", f"cd '{comfy}'")
            self.assertNotEqual(script, remote.STAGE_SCRIPT)
            env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}
            line = "https://huggingface.co/o/r/resolve/main/{0}.safetensors\tvae\t{0}.safetensors\n"
            two = subprocess.run(["bash", "-s"], input=script + line.format("a") + line.format("b"), capture_output=True, text=True, env=env)
            self.assertEqual((two.returncode, two.stdout.split()[0]), (3, "UKIYO_TOO_LARGE"))
            # One of the two is already on the rental (sparse 25 GiB file): the set is still 50 GiB.
            with open(comfy / "models" / "vae" / "a.safetensors", "wb") as handle:
                handle.truncate(26843545600)
            staged = subprocess.run(["bash", "-s"], input=script + line.format("a") + line.format("b"), capture_output=True, text=True, env=env)
            self.assertEqual((staged.returncode, staged.stdout.split()[:2]), (3, ["UKIYO_TOO_LARGE", "53687091200"]))

    def test_script_then_data_on_one_stdin(self):
        # The same shape as STAGE_SCRIPT: a function, the line "main", then the data.
        script = 'main() {\nLIST="$(mktemp)"; cat > "$LIST"\nwc -l < "$LIST"; head -1 "$LIST"; rm -f "$LIST"\n}\nmain\n'
        result = subprocess.run(["bash", "-s"], input=script + "a\tb\tc\nd\te\tf\n", capture_output=True, text=True)
        self.assertEqual(result.stdout.split(), ["2", "a", "b", "c"])
        self.assertIn(str(40 * 1024 ** 3), remote.STAGE_SCRIPT)
        for piece in ("curl -sIL", "curl -fL --retry 3 -C -", "-P 4"):
            self.assertIn(piece, remote.STAGE_SCRIPT)


def image_graph(batch=1, size=64, prefix="ukiyo_test"):
    return {"1": {"class_type": "EmptyImage", "inputs": {"width": size, "height": size, "batch_size": batch, "color": 255}},
            "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": prefix}}}


def items(job):
    return [item for node in job["outputs"].values() for group in node.values() if isinstance(group, list)
            for item in group if isinstance(item, dict) and item.get("filename")]


class ComfyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.comfy = RemoteComfy(GUEST)
        self.out = tempfile.TemporaryDirectory()
        self.addCleanup(self.out.cleanup)

    async def finish(self, prompt_id, seconds=120):
        for _ in range(seconds * 4):
            job = await self.comfy.job(prompt_id)
            if job and job["status"] in ("completed", "failed", "cancelled"):
                return job
            await asyncio.sleep(0.25)
        self.fail("job did not finish")

    async def test_system_stats(self):
        self.assertEqual((await self.comfy.system_stats())["system"]["comfyui_version"], "0.48.0")

    async def test_image_job_with_caller_id_completes_and_downloads(self):
        prompt_id = str(uuid.uuid4())
        self.assertEqual(await self.comfy.submit(image_graph(), prompt_id), {"ok": True})
        job = await self.finish(prompt_id)
        self.assertEqual(job["status"], "completed")
        saved = await self.comfy.download(items(job)[0], self.out.name)
        self.assertEqual(saved.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
        again = await self.comfy.download(items(job)[0], self.out.name)
        self.assertNotEqual(saved, again)
        self.assertIn("_ukiyo_1", again.name)
        self.assertEqual(saved.read_bytes(), again.read_bytes())

    async def test_batch_of_16_gives_16_files(self):
        prompt_id = str(uuid.uuid4())
        await self.comfy.submit(image_graph(batch=16, prefix="ukiyo_batch"), prompt_id)
        job = await self.finish(prompt_id)
        paths = [await self.comfy.download(item, self.out.name) for item in items(job)]
        self.assertEqual(len(set(paths)), 16)

    async def test_invalid_graph_returns_node_errors(self):
        graph = image_graph()
        graph["1"]["inputs"]["width"] = "not a number"
        answer = await self.comfy.submit(graph, str(uuid.uuid4()))
        self.assertNotIn("ok", answer)
        self.assertTrue(answer["node_errors"] or answer["error"])

    async def test_upload_round_trips_the_pixels(self):
        from PIL import Image
        source = Path(self.out.name) / f"ukiyo_in_{uuid.uuid4().hex[:8]}.png"
        image = Image.new("RGB", (40, 24))
        image.putdata([(x * 6 % 256, y * 10 % 256, (x + y) % 256) for y in range(24) for x in range(40)])
        image.save(source)
        name = await self.comfy.upload_image(source)
        prompt_id = str(uuid.uuid4())
        graph = {"1": {"class_type": "LoadImage", "inputs": {"image": name}},
                 "2": {"class_type": "SaveImage", "inputs": {"images": ["1", 0], "filename_prefix": "ukiyo_round"}}}
        self.assertEqual(await self.comfy.submit(graph, prompt_id), {"ok": True})
        job = await self.finish(prompt_id)
        saved = await self.comfy.download(items(job)[0], Path(self.out.name) / "got")
        self.assertEqual(list(Image.open(saved).convert("RGB").getdata()), list(image.getdata()))

    async def test_cancel_a_queued_job_and_unknown_job_is_none(self):
        slow, queued = str(uuid.uuid4()), str(uuid.uuid4())
        await self.comfy.submit(image_graph(batch=48, size=1536, prefix="ukiyo_slow"), slow)
        await self.comfy.submit(image_graph(prefix="ukiyo_queued"), queued)
        self.assertTrue(await self.comfy.cancel(queued))
        await self.comfy.cancel(slow)
        await self.finish(slow)
        job = await self.comfy.job(queued)
        self.assertTrue(job is None or job["status"] == "cancelled")
        self.assertFalse(await self.comfy.cancel(queued))
        self.assertIsNone(await self.comfy.job(str(uuid.uuid4())))

    async def test_video_downloads_a_playable_file(self):
        import av
        prompt_id = str(uuid.uuid4())
        graph = {"1": {"class_type": "EmptyImage", "inputs": {"width": 64, "height": 64, "batch_size": 8, "color": 255}},
                 "2": {"class_type": "CreateVideo", "inputs": {"images": ["1", 0], "fps": 8.0}},
                 "3": {"class_type": "SaveVideo", "inputs": {"video": ["2", 0], "filename_prefix": "video/ukiyo_test",
                                                             "format": "mp4", "format.codec": "h264"}}}
        self.assertEqual(await self.comfy.submit(graph, prompt_id), {"ok": True})
        job = await self.finish(prompt_id)
        self.assertEqual(job["status"], "completed")
        saved = await self.comfy.download(items(job)[0], self.out.name)
        self.assertEqual(saved.parent.name, "video")
        with av.open(str(saved)) as container:
            self.assertEqual(sum(1 for _ in container.decode(video=0)), 8)

    async def test_download_refuses_unsafe_names_and_full_disk(self):
        for item in ({"filename": "../x", "subfolder": ""}, {"filename": "x.png", "subfolder": "../up"},
                     {"filename": "/etc/x", "subfolder": ""}, {"filename": "a/b.png", "subfolder": ""},
                     {"filename": "x.png", "subfolder": "/abs"}, {"filename": "", "subfolder": ""}):
            with self.assertRaises(RemoteError, msg=item):
                await self.comfy.download(item, self.out.name)
        self.assertEqual(list(Path(self.out.name).rglob("*")), [])
        prompt_id = str(uuid.uuid4())
        await self.comfy.submit(image_graph(prefix="ukiyo_disk"), prompt_id)
        job = await self.finish(prompt_id)
        usage = mock.Mock(free=10)
        with mock.patch("shutil.disk_usage", return_value=usage):
            with self.assertRaises(RemoteError) as caught:
                await self.comfy.download(items(job)[0], self.out.name)
        self.assertEqual(caught.exception.code, "DISK_FULL")
        self.assertEqual([p for p in Path(self.out.name).rglob("*") if p.is_file()], [])


class DownloadGuardTest(unittest.IsolatedAsyncioTestCase):
    """Output handling against a tiny local server, so odd answers can be forced."""

    async def asyncSetUp(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        async def view(request):
            response = web.StreamResponse()          # chunked: no Content-Length
            await response.prepare(request)
            await response.write(b"x" * 4096)
            await response.write_eof()
            return response

        app = web.Application()
        app.router.add_get("/view", view)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.comfy = RemoteComfy(f"http://127.0.0.1:{self.server.port}")
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = Path(self.tmp.name) / "out"

    def files(self, root=None):
        return [p for p in Path(root or self.tmp.name).rglob("*") if p.is_file()]

    async def test_unknown_length_download_still_refuses_a_full_disk(self):
        with mock.patch("shutil.disk_usage", return_value=mock.Mock(free=0)):
            with self.assertRaises(RemoteError) as caught:
                await self.comfy.download({"filename": "x.bin", "subfolder": ""}, self.out)
        self.assertEqual(caught.exception.code, "DISK_FULL")
        self.assertEqual(self.files(), [])
        saved = await self.comfy.download({"filename": "x.bin", "subfolder": "a/b"}, self.out)
        self.assertEqual((saved, saved.stat().st_size), (self.out / "a" / "b" / "x.bin", 4096))

    async def test_subfolder_cannot_escape_through_a_symlink(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        self.out.mkdir()
        (self.out / "linked").symlink_to(outside, target_is_directory=True)
        (self.out / "real").mkdir()
        (self.out / "real" / "deep").symlink_to(outside, target_is_directory=True)
        for subfolder in ("linked", "linked/new", "real/deep", "real/deep/new"):
            with self.assertRaises(RemoteError, msg=subfolder) as caught:
                await self.comfy.download({"filename": "x.bin", "subfolder": subfolder}, self.out)
            self.assertEqual(caught.exception.code, "OUTPUT_REFUSED")
        self.assertEqual(list(outside.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
