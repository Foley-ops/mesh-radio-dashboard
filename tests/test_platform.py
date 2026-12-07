# SPDX-License-Identifier: GPL-3.0-only
import hashlib
import hmac
import os
import stat
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import support  # noqa: F401
import dashboard_launcher
import dashboard_platform


class PlatformTest(unittest.TestCase):
    def test_data_folder_follows_the_override(self):
        self.assertEqual(dashboard_platform.DATA_DIR, support.DATA)

    def test_targets_name_their_runtime(self):
        self.assertEqual(dashboard_platform.runtime_python(Path("p"), "windows-x64"), Path("p/runtime/python.exe"))
        self.assertEqual(dashboard_platform.runtime_python(Path("p"), "linux-arm64"), Path("p/runtime/bin/python3"))

    def test_machine_names_map_to_release_targets(self):
        cases = {("darwin", "arm64"): "macos-arm64", ("darwin", "x86_64"): "macos-x64",
                 ("linux", "aarch64"): "linux-arm64", ("linux", "x86_64"): "linux-x64", ("linux", "riscv64"): None}
        if os.name == "nt":
            self.skipTest("Windows always reports its own target")
        for (system, machine), target in cases.items():
            with self.subTest(system=system, machine=machine), \
                    mock.patch.object(dashboard_platform.sys, "platform", system), \
                    mock.patch.object(dashboard_platform.platform, "machine", return_value=machine):
                self.assertEqual(dashboard_platform.current_target(), target)


class TokenTest(unittest.TestCase):
    def test_token_is_created_once_and_kept_private(self):
        root = Path(tempfile.mkdtemp())
        first = dashboard_platform.api_token(root)
        self.assertGreaterEqual(len(first), 32)
        self.assertEqual(dashboard_platform.api_token(root), first)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE((root / "api-token").stat().st_mode), 0o600)

    def test_configured_token_wins(self):
        with mock.patch.dict(os.environ, {"MESH_DASHBOARD_TOKEN": "configured-key-1234"}):
            self.assertEqual(dashboard_platform.api_token(Path(tempfile.mkdtemp())), "configured-key-1234")

    def test_weak_configured_token_is_refused(self):
        for value in ("short", "sixteen chars ok"):
            with self.subTest(value=value), mock.patch.dict(os.environ, {"MESH_DASHBOARD_TOKEN": value}), \
                    self.assertRaises(RuntimeError):
                dashboard_platform.api_token(Path(tempfile.mkdtemp()))

    def test_configured_token_needs_sixteen_characters(self):
        with mock.patch.dict(os.environ, {"MESH_DASHBOARD_TOKEN": "a" * 15}), self.assertRaises(RuntimeError):
            dashboard_platform.api_token(Path(tempfile.mkdtemp()))
        with mock.patch.dict(os.environ, {"MESH_DASHBOARD_TOKEN": "a" * 16}):
            self.assertEqual(dashboard_platform.api_token(Path(tempfile.mkdtemp())), "a" * 16)

    def test_short_token_file_is_invalid(self):
        root = Path(tempfile.mkdtemp())
        (root / "api-token").write_text("a" * 31 + "\n", "ascii")
        with mock.patch.object(dashboard_platform.time, "sleep"), self.assertRaisesRegex(RuntimeError, "invalid"):
            dashboard_platform.api_token(root)

    def test_fixed_key_rules_are_documented(self):
        for name in (".env.example", "README.md"):
            with self.subTest(name=name):
                self.assertIn("at least 16 characters", (support.ROOT / name).read_text("utf-8"))

    def test_token_comparison(self):
        self.assertTrue(dashboard_platform.token_matches("abc", "abc"))
        self.assertFalse(dashboard_platform.token_matches("abd", "abc"))
        self.assertFalse(dashboard_platform.token_matches(None, "abc"))


class Health(BaseHTTPRequestHandler):
    """A program answering health checks. It holds the key in `key`, if any."""
    key = None

    def do_GET(self):
        body = b"Mesh Radio Dashboard"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        challenge = parse_qs(urlsplit(self.path).query).get("challenge", [""])[0]
        if self.key and challenge:
            self.send_header("X-Mesh-Proof", hmac.new(self.key.encode(), challenge.encode(), hashlib.sha256).hexdigest())
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def serve(handler):
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.key = dashboard_platform.api_token(dashboard_platform.DATA_DIR)

    def check(self, key, verify):
        server = serve(type("Responder", (Health,), {"key": key}))
        try:
            return verify(server.server_address[1])
        finally:
            server.shutdown()
            server.server_close()

    def test_local_checks_ignore_http_proxies(self):
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9", "HTTP_PROXY": "http://127.0.0.1:9"}):
            self.assertTrue(self.check(None, dashboard_launcher.dashboard_running))

    def test_only_the_dashboard_holding_the_key_is_trusted(self):
        self.assertTrue(self.check(self.key, dashboard_launcher.dashboard_verified))
        self.assertFalse(self.check(None, dashboard_launcher.dashboard_verified))
        self.assertFalse(self.check("another-computers-key", dashboard_launcher.dashboard_verified))

    def test_impostor_does_not_get_a_signed_address(self):
        self.assertTrue(self.check(None, dashboard_launcher.dashboard_running))
        url = self.check(None, lambda port: dashboard_launcher.dashboard_url(
            port, dashboard_launcher.dashboard_verified(port)))
        self.assertNotIn("#token=", url)

    def test_linux_browser_command_line_never_carries_the_key(self):
        for system, signed in (("linux", False), ("darwin", True), ("win32", True)):
            with self.subTest(system=system), mock.patch.object(dashboard_launcher.sys, "platform", system), \
                    mock.patch.object(dashboard_launcher, "dashboard_verified", return_value=True), \
                    mock.patch.object(dashboard_launcher.webbrowser, "open", return_value=True) as browser:
                dashboard_launcher.open_browser(8765)
                self.assertEqual("#token=" in browser.call_args.args[0], signed)

    def test_failed_browser_launch_prints_the_same_address(self):
        for system, verified in (("linux", True), ("win32", False), ("win32", True)):
            with self.subTest(system=system, verified=verified), \
                    mock.patch.object(dashboard_launcher.sys, "platform", system), \
                    mock.patch.object(dashboard_launcher, "dashboard_verified", return_value=verified), \
                    mock.patch.object(dashboard_launcher.webbrowser, "open", return_value=False) as browser, \
                    mock.patch("builtins.print") as printed:
                dashboard_launcher.open_browser(8765)
                url = browser.call_args.args[0]
                self.assertEqual("#token=" in url, verified and system != "linux")
                printed.assert_called_once_with(f"Open this address in your browser: {url}", flush=True)

    def test_key_is_escaped_in_the_address(self):
        with mock.patch.object(dashboard_launcher, "api_token", return_value="a+b&c#d/e=f"):
            self.assertEqual(dashboard_launcher.dashboard_url(8765),
                             "http://127.0.0.1:8765/#token=a%2Bb%26c%23d%2Fe%3Df")

    def test_only_one_launcher_holds_the_lock(self):
        path = Path(tempfile.mkdtemp()) / "launcher.lock"
        first, second = dashboard_launcher.LauncherLock(path), dashboard_launcher.LauncherLock(path)
        try:
            self.assertTrue(first.acquire())
            self.assertFalse(second.acquire())
        finally:
            first.close()
            second.close()

    def test_dashboard_url_signs_the_browser_in(self):
        url = dashboard_launcher.dashboard_url(8765)
        self.assertTrue(url.startswith("http://127.0.0.1:8765/#token="))
        self.assertEqual(url.split("=", 1)[1], self.key)
        self.assertEqual(dashboard_launcher.dashboard_url(8765, signed=False), "http://127.0.0.1:8765/")


if __name__ == "__main__":
    unittest.main()
