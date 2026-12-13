import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ukiyo import creds

TOKEN = "uk_0123456789ab." + "A" * 32
ORIGIN = "https://pay.u-kiyo.ai"


class CredsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.tmp.name})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("UKIYO_API_URL", None)
        self.file = Path(self.tmp.name) / ".ukiyo" / "credentials.json"

    def cred(self):
        return creds.Credential(ORIGIN, TOKEN, "key-1")

    def test_no_file_means_no_login(self):
        self.assertIsNone(creds.load())

    def test_round_trip_and_cli_format(self):
        creds.save_new(self.cred())
        self.assertEqual(creds.load(), self.cred())
        self.assertEqual(json.loads(self.file.read_text()), {"apiUrl": ORIGIN, "token": TOKEN, "keyId": "key-1"})
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.file.parent.stat().st_mode & 0o777, 0o700)

    def test_mode_0644_is_refused(self):
        creds.save_new(self.cred())
        os.chmod(self.file, 0o644)
        with self.assertRaises(PermissionError):
            creds.load()

    def test_open_directory_is_refused(self):
        creds.save_new(self.cred())
        os.chmod(self.file.parent, 0o755)
        with self.assertRaises(PermissionError):
            creds.load()

    def test_symlink_is_refused(self):
        creds.save_new(self.cred())
        real = self.file.with_name("real.json")
        self.file.rename(real)
        self.file.symlink_to(real)
        with self.assertRaises((PermissionError, OSError)):
            creds.load()

    def test_other_origin_is_refused(self):
        creds.save_new(self.cred())
        with self.assertRaises(ValueError):
            creds.load("https://other.example")

    def test_existing_file_is_never_overwritten(self):
        creds.save_new(self.cred())
        before = self.file.read_bytes()
        with self.assertRaises(FileExistsError):
            creds.save_new(creds.Credential(ORIGIN, "uk_ba9876543210." + "B" * 32, "key-2"))
        self.assertEqual(self.file.read_bytes(), before)

    def test_invalid_token_in_file_is_refused(self):
        creds.save_new(self.cred())
        os.chmod(self.file, 0o600)
        self.file.write_text(json.dumps({"apiUrl": ORIGIN, "token": "nope", "keyId": "k"}))
        with self.assertRaises(ValueError):
            creds.load()

    def test_repr_hides_the_token(self):
        for text in (repr(self.cred()), str(self.cred()), f"{self.cred()}"):
            self.assertNotIn(TOKEN, text)
            self.assertNotIn("A" * 32, text)

    def test_short_write_is_not_silently_successful(self):
        real = os.write
        with mock.patch("os.write", lambda fd, data: real(fd, bytes(data[:10]))):
            creds.save_new(self.cred())
        self.assertEqual(creds.load(), self.cred())

    def test_failed_write_removes_the_partial_file(self):
        with mock.patch("os.fsync", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                creds.save_new(self.cred())
        self.assertFalse(self.file.exists())

    def test_origin_is_canonical_like_the_cli(self):
        self.assertEqual(creds.api_origin("https://PAY.u-kiyo.ai:443/"), ORIGIN)
        self.assertEqual(creds.api_origin("HTTPS://Pay.U-Kiyo.ai"), ORIGIN)
        self.assertEqual(creds.api_origin("https://pay.u-kiyo.ai:8443"), "https://pay.u-kiyo.ai:8443")
        self.assertEqual(creds.api_origin("http://LOCALHOST:80"), "http://localhost")
        self.assertEqual(creds.api_origin("http://[::1]:9000/"), "http://[::1]:9000")
        creds.save_new(self.cred())
        self.assertEqual(creds.load("https://PAY.u-kiyo.ai:443/"), self.cred())

    def test_accepted_origins_equal_the_cli_origin(self):
        # Every accepted spelling gives exactly what the CLI's URL.origin gives.
        for value, expected in (("https://example.com:0", "https://example.com:0"),
                                ("https://EXAMPLE.com:0443/", "https://example.com"),
                                ("https://example.com:", "https://example.com"),
                                ("https://a-b.example.co", "https://a-b.example.co"),
                                ("https://10.0.0.1:8443", "https://10.0.0.1:8443"),
                                ("http://[::1]", "http://[::1]"),
                                ("https://[2001:db8::1]:444", "https://[2001:db8::1]:444")):
            self.assertEqual(creds.api_origin(value), expected, value)

    def test_official_addresses_and_cli_written_logins_still_work(self):
        # Founder's condition (2026-12-11): the stricter rule must not break supported
        # Ukiyo API addresses or logins the Ukiyo CLI has already written.
        for address in ("https://pay.u-kiyo.ai", "https://pay.u-kiyo.ai/", "https://test.u-kiyo.ai",
                        "http://127.0.0.1:8787", "http://localhost:8787"):
            self.assertEqual(creds.api_origin(address), address.rstrip("/"))
        # Exactly what the CLI writes: {"apiUrl": URL.origin, "token", "keyId"} plus a newline, mode 0600.
        self.file.parent.mkdir(mode=0o700)
        fd = os.open(self.file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.write(fd, (json.dumps({"apiUrl": ORIGIN, "token": TOKEN, "keyId": "key-1"}) + "\n").encode())
        os.close(fd)
        self.assertEqual(creds.load(), self.cred())
        self.assertEqual(creds.load("https://pay.u-kiyo.ai/"), self.cred())

    def test_spellings_a_url_parser_would_rewrite_are_refused(self):
        for bad in ("https://b\u00fccher.example", "https://fa\u00df.de", "https://%65xample.com",
                    "https://example.com.", "http://localhost.", "https://example.com..", "http://127.1",
                    "http://2130706433", "http://0x7f.1", "http://127.0.0.01", "https://1.2.3",
                    "http://[0:0:0:0:0:0:0:1]", "https://[2001:0db8:0:0:0:0:0:1]", "https://[::1%25lo0]",
                    "https://[::ffff:1.2.3.4]", "https://a_b.example", "https://-a.example",
                    "https://example.com/./", "https://example.com/a/..", "https:example.com",
                    "https://example.com\\", "https://exa mple.com", "https://example.com\n", "https://",
                    "http://192.168.1.5", "https://example.com:+443", "https://example.com:99999",
                    "https://xn--a.example", "https://xn--0.example", "https://xn--bcher-kva.example",
                    "https://a.XN--b.example", "", " ", 5):
            with self.assertRaises(ValueError, msg=repr(bad)):
                creds.api_origin(bad)

    def test_lookalike_origins_never_load_a_saved_login(self):
        creds.save_new(self.cred())
        for other in ("https://pay.u-kiyo.ai.", "https://pay.u-kiyo.ai:0", "https://pay.u-kiyo.ai:8443",
                      "https://pay.u\u2010kiyo.ai", "https://pay.u-kiyo.ai.evil.example"):
            with self.assertRaises(ValueError, msg=other):
                creds.load(other)

    def test_port_zero_is_a_different_origin(self):
        creds.save_new(self.cred())
        with self.assertRaises(ValueError):
            creds.load("https://pay.u-kiyo.ai:0")

    def test_token_with_trailing_newline_is_refused(self):
        with self.assertRaises(ValueError):
            creds.save_new(creds.Credential(ORIGIN, TOKEN + "\n", "key-1"))

    def test_api_origin(self):
        self.assertEqual(creds.api_origin(), ORIGIN)
        self.assertEqual(creds.api_origin("http://127.0.0.1:9000"), "http://127.0.0.1:9000")
        for bad in ("http://example.com", "https://user@pay.u-kiyo.ai", "https://pay.u-kiyo.ai/x",
                    "https://pay.u-kiyo.ai?a=1", "ftp://pay.u-kiyo.ai"):
            with self.assertRaises(ValueError):
                creds.api_origin(bad)


if __name__ == "__main__":
    unittest.main()
