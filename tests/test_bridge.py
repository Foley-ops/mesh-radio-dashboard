# SPDX-License-Identifier: GPL-3.0-only
import asyncio
import hashlib
import hmac
import http.client
import json
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401
import bridge
from dashboard_store import DashboardStore
from dashboard_updates import UpdateManager

HOST = f"127.0.0.1:{bridge.PORT}"
TOKEN = "t" * 43


class ProfileTest(unittest.TestCase):
    def test_accepted_addresses(self):
        cases = {
            "meshcore:ble:aa:bb:cc:dd:ee:ff": ("meshcore", "ble", "AA:BB:CC:DD:EE:FF"),
            "meshcore:ble:1b2c3d4e-0000-4abc-8def-1234567890ab": (
                "meshcore", "ble", "1B2C3D4E-0000-4ABC-8DEF-1234567890AB"),
            "meshtastic:usb:com4": ("meshtastic", "usb", "COM4"),
            "meshtastic:usb:/dev/ttyACM0": ("meshtastic", "usb", "/dev/ttyACM0"),
            "meshtastic:usb:/dev/cu.usbmodem101": ("meshtastic", "usb", "/dev/cu.usbmodem101"),
            "meshcore:usb:/dev/serial/by-id/usb-Heltec_V3-if00": (
                "meshcore", "usb", "/dev/serial/by-id/usb-Heltec_V3-if00"),
            "meshcore:usb:/dev/serial/by-path/pci-0000:00:14.0-usb-0:1:1.0": (
                "meshcore", "usb", "/dev/serial/by-path/pci-0000:00:14.0-usb-0:1:1.0"),
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                self.assertEqual(bridge.profile(value), expected)

    def test_rejected_addresses(self):
        for value in ("meshcore:usb:/dev/../etc/passwd", "meshcore:usb:/dev/.hidden", "meshcore:usb:/etc/passwd",
                      "meshcore:usb:COM0", "meshcore:ble:/dev/ttyACM0", "other:usb:COM4", "meshcore:usb:/dev/"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                bridge.profile(value)


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(cls.folder.name)
        bridge.token = TOKEN
        bridge.dashboard = DashboardStore(root / "dashboard.sqlite3")
        bridge.updates = UpdateManager(root, None, None, None, None)
        cls.server = bridge.DashboardServer(("127.0.0.1", 0), bridge.Handler)
        cls.server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        if not bridge.loop.is_running():
            # /api/action runs radio work on the bridge's event loop, as run_server() does.
            threading.Thread(target=bridge.loop.run_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.folder.cleanup()

    def request(self, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        connection.putrequest(method, path, skip_host=True)
        values = {"Host": HOST, **(headers or {})}
        payload = json.dumps(body).encode() if body is not None else None
        if payload is not None:
            values["Content-Length"] = str(len(payload))
        for name, value in values.items():
            connection.putheader(name, value)
        connection.endheaders(payload)
        response = connection.getresponse()
        data = response.read()
        connection.close()
        return response, data

    def test_health_and_page_need_no_key(self):
        response, data = self.request("GET", "/api/health")
        self.assertEqual((response.status, data), (200, b"Mesh Radio Dashboard"))
        response, data = self.request("GET", "/")
        self.assertEqual(response.status, 200)
        self.assertIn(f'data-platform="{bridge.PAGE_PLATFORM}"'.encode(), data)
        self.assertNotIn(b"@@", data)

    def test_every_response_blocks_framing(self):
        for path in ("/", "/api/health", "/api/dashboard-state"):
            with self.subTest(path=path):
                response, _ = self.request("GET", path)
                self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
                self.assertEqual(response.getheader("Content-Security-Policy"), "frame-ancestors 'none'")

    def test_api_requires_the_access_key(self):
        response, data = self.request("GET", "/api/dashboard-state")
        self.assertEqual(response.status, 401)
        self.assertTrue(json.loads(data)["auth_required"])
        response, _ = self.request("GET", "/api/dashboard-state", headers={"X-Mesh-Token": "wrong"})
        self.assertEqual(response.status, 401)
        response, _ = self.request("GET", "/api/dashboard-state", headers={"X-Mesh-Token": TOKEN})
        self.assertEqual(response.status, 200)

    def test_post_requires_the_access_key_and_json(self):
        body = {"op": "profile", "id": "meshcore:usb:COM4", "label": "Desk"}
        response, _ = self.request("POST", "/api/dashboard-state", body, {"Content-Type": "application/json"})
        self.assertEqual(response.status, 401)
        response, _ = self.request("POST", "/api/dashboard-state", body,
                                   {"Content-Type": "text/plain", "X-Mesh-Token": TOKEN})
        self.assertEqual(response.status, 403)
        response, _ = self.request("POST", "/api/dashboard-state", body,
                                   {"Content-Type": "application/json", "X-Mesh-Token": TOKEN})
        self.assertEqual(response.status, 200)

    def test_update_status_without_the_key_is_minimal(self):
        response, data = self.request("GET", "/api/updates/status")
        self.assertEqual(response.status, 200)
        self.assertEqual(set(json.loads(data)), {"current", "pid", "phase", "awaiting_activation"})
        response, data = self.request("GET", "/api/updates/status", headers={"X-Mesh-Token": TOKEN})
        self.assertIn("install_hint", json.loads(data))

    def test_health_proves_the_key_without_revealing_it(self):
        challenge = "0123456789abcdef" * 2
        response, _ = self.request("GET", f"/api/health?challenge={challenge}")
        expected = hmac.new(TOKEN.encode(), challenge.encode(), hashlib.sha256).hexdigest()
        self.assertEqual(response.getheader("X-Mesh-Proof"), expected)
        for challenge in ("short", "G" * 32, ""):
            with self.subTest(challenge=challenge):
                response, _ = self.request("GET", f"/api/health?challenge={challenge}")
                self.assertIsNone(response.getheader("X-Mesh-Proof"))

    def test_sign_in_only_for_this_account(self):
        json_type = {"Content-Type": "application/json"}
        with mock.patch.object(bridge, "same_user", return_value=True):
            response, data = self.request("POST", "/api/sign-in", {}, json_type)
            self.assertEqual((response.status, json.loads(data)), (200, {"token": TOKEN}))
            response, _ = self.request("POST", "/api/sign-in", {}, {**json_type, "Origin": "http://evil.example"})
            self.assertEqual(response.status, 403)
        with mock.patch.object(bridge, "same_user", return_value=False):
            response, data = self.request("POST", "/api/sign-in", {}, json_type)
            self.assertEqual(response.status, 403)
            self.assertNotIn(TOKEN.encode(), data)

    def test_only_refused_requests_are_logged(self):
        with mock.patch.object(bridge.Handler, "log_message") as logged:
            self.request("GET", "/api/health")
            self.request("GET", "/api/dashboard-state", headers={"X-Mesh-Token": TOKEN})
            self.assertFalse(logged.called)
            self.request("GET", "/api/dashboard-state")
            self.assertTrue(logged.called)

    def test_foreign_origin_and_rebound_host_are_refused(self):
        response, _ = self.request("GET", "/api/dashboard-state",
                                   headers={"X-Mesh-Token": TOKEN, "Origin": "http://evil.example"})
        self.assertEqual(response.status, 403)
        response, _ = self.request("GET", "/api/health", headers={"Host": f"evil.example:{bridge.PORT}"})
        self.assertEqual(response.status, 403)

    def test_channel_library_needs_the_key_and_a_local_origin(self):
        path = "/api/channel-library?radio=meshtastic:usb:/dev/ttyACM0"
        response, data = self.request("GET", path)
        self.assertEqual(response.status, 401)
        self.assertTrue(json.loads(data)["auth_required"])
        self.assertNotIn(b"saved", data)
        response, data = self.request("GET", path, headers={"X-Mesh-Token": TOKEN})
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data)["saved"], [])
        self.assertEqual(response.getheader("X-Frame-Options"), "DENY")
        response, _ = self.request("GET", path, headers={"X-Mesh-Token": TOKEN, "Origin": "http://evil.example"})
        self.assertEqual(response.status, 403)

    def test_radio_changes_need_confirmation_and_reads_do_not(self):
        started = []

        async def execute(key, action, args):
            started.append(action)
            return {"event": "ok"}

        headers = {"Content-Type": "application/json", "X-Mesh-Token": TOKEN}
        changes = [("set_lora_settings", "meshtastic:usb:/dev/ttyACM0"),
                   ("load_library_channel", "meshcore:usb:COM4"),
                   ("unload_library_channel", "meshtastic:ble:AA:BB:CC:DD:EE:FF"),
                   ("send_chan_msg", "meshcore:usb:COM4"), ("get_msg", "meshtastic:usb:COM4"),
                   ("scan_nodes", "meshcore:usb:COM4")]
        reads = [("get_lora_settings", "meshtastic:usb:/dev/ttyACM0"), ("scan_channel_library", "meshcore:usb:COM4"),
                 ("get_channel", "meshtastic:usb:COM4")]
        with mock.patch.object(bridge, "execute", execute):
            for action, radio in changes:
                with self.subTest(action=action):
                    response, data = self.request("POST", "/api/action", {"action": action, "radio": radio}, headers)
                    self.assertEqual(response.status, 400)
                    self.assertIn("Confirm", json.loads(data)["error"])
            for action, radio in reads:
                with self.subTest(action=action):
                    response, _ = self.request("POST", "/api/action", {"action": action, "radio": radio}, headers)
                    self.assertEqual(response.status, 200)
        self.assertEqual(started, [action for action, _ in reads])


class SameUserTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux reads socket owners from /proc")
    def test_loopback_client_of_this_account_is_recognised(self):
        with socket.create_server(("127.0.0.1", 0)) as server, \
                socket.create_connection(server.getsockname()) as client:
            accepted, peer = server.accept()
            with accepted:
                self.assertTrue(bridge.same_user(peer, accepted.getsockname()))
                self.assertEqual(peer, client.getsockname())

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux reads socket owners from /proc")
    def test_client_of_another_account_is_refused(self):
        peer, local = ("127.0.0.1", 40000), ("127.0.0.1", bridge.PORT)
        row = f"0: {bridge.proc_address(*peer)} {bridge.proc_address(*local)} 01 0:0 0:0 0 {bridge.os.getuid() + 1}"
        with mock.patch.object(bridge.Path, "read_text", return_value="header\n" + row):
            self.assertFalse(bridge.same_user(peer, local))

    def test_remote_and_non_linux_clients_are_refused(self):
        self.assertFalse(bridge.same_user(("192.168.1.5", 40000), ("127.0.0.1", bridge.PORT)))
        with mock.patch.object(bridge.sys, "platform", "darwin"):
            self.assertFalse(bridge.same_user(("127.0.0.1", 40000), ("127.0.0.1", bridge.PORT)))


class DiscoverTest(unittest.TestCase):
    def test_serial_ports_survive_a_bluetooth_failure(self):
        port = mock.Mock(device="/dev/ttyACM0", description="Heltec", vid=0x239A)
        console = mock.Mock(device="/dev/cu.debug-console", description="n/a", vid=None)
        headphones = mock.Mock(device="/dev/cu.BoseQC35", description="n/a", vid=None)

        async def unavailable(**kwargs):
            raise OSError("Bluetooth is off")

        with mock.patch("serial.tools.list_ports.comports", return_value=[console, port, headphones]), \
                mock.patch.object(bridge.BleakScanner, "discover", unavailable):
            found = asyncio.run(bridge.discover())
        self.assertEqual(found["devices"], [{"transport": "usb", "address": "/dev/ttyACM0", "label": "Heltec"}])
        self.assertEqual(found["bluetooth_error"], "Bluetooth is off")

    def test_docker_without_bluetooth_names_the_add_on(self):
        async def no_bus(**kwargs):
            raise FileNotFoundError(2, "No such file or directory")

        with mock.patch("serial.tools.list_ports.comports", return_value=[]), \
                mock.patch.object(bridge.BleakScanner, "discover", no_bus), \
                mock.patch.object(bridge, "DISTRIBUTION", "docker"):
            found = asyncio.run(bridge.discover())
        self.assertIn("compose.bluetooth.yaml", found["bluetooth_error"])


class ExecuteTest(unittest.TestCase):
    def test_stuck_disconnect_releases_the_radio(self):
        key = ("meshtastic", "ble", "A59352A5-5136-A15A-2293-D8FD6529DB2F")
        stuck = bridge.MeshtasticRadio.__new__(bridge.MeshtasticRadio)
        release = threading.Event()
        stuck.close = lambda: release.wait(5)
        bridge.radios[key] = stuck
        try:
            with mock.patch.object(bridge, "CLOSE_TIMEOUT", 0.2):
                asyncio.run(asyncio.wait_for(bridge.close(key), 2))
        finally:
            release.set()
        self.assertNotIn(key, bridge.radios)
        stuck_threads = [t for t in threading.enumerate() if t.name == "MeshtasticClose"]
        self.assertTrue(all(t.daemon for t in stuck_threads), "A stuck close must not block exit")

    def test_bare_value_readings_come_back_as_events(self):
        class Commands:
            async def get_path_hash_mode(self):
                return 2

        async def connected(key):
            return SimpleNamespace(commands=Commands())

        with mock.patch.object(bridge, "connect", connected):
            result = asyncio.run(bridge.execute(("meshcore", "ble", "AA:BB:CC:DD:EE:FF"), "get_path_hash_mode", {}))
        self.assertEqual(result["event"], "path_hash_mode")
        self.assertEqual(result["data"], {"path_hash_mode": 2})

    def setUp(self):
        bridge.locks.clear()
        self.folder = tempfile.TemporaryDirectory()
        bridge.dashboard = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")

    def tearDown(self):
        self.folder.cleanup()

    def test_messages_saved_on_arrival_are_not_saved_twice(self):
        key = ("meshtastic", "usb", "/dev/ttyACM0")
        arrived = {"event": "contact_message", "data": {"pubkey_prefix": "!0000abcd", "text": "hi",
                                                       "sender_timestamp": 1700000000}}
        saved = bridge.journal_received(":".join(key))(arrived)
        self.assertIn("saved_message", saved)

        async def queued(*args):
            return saved

        with mock.patch.object(bridge, "execute_command", queued):
            result = asyncio.run(bridge.execute(key, "get_msg", {}))
        self.assertEqual(result["saved_message"], saved["saved_message"])
        messages = bridge.dashboard.snapshot()["inboxes"][":".join(key)]["messages"]
        self.assertEqual(len(messages), 1)

    def test_unsaved_messages_are_saved_when_read(self):
        key = ("meshtastic", "usb", "/dev/ttyACM0")
        raw = {"event": "contact_message", "data": {"pubkey_prefix": "!0000abcd", "text": "retry"}}

        async def queued(*args):
            return raw

        with mock.patch.object(bridge, "execute_command", queued):
            result = asyncio.run(bridge.execute(key, "get_msg", {}))
        self.assertEqual(result["saved_message"]["text"], "retry")

    def test_lora_reconnect_keeps_saving_messages_on_arrival(self):
        key = ("meshtastic", "usb", "/dev/ttyACM0")

        class Radio(bridge.MeshtasticRadio):
            is_connected = True

            def __init__(self, transport, address, on_message=None):
                self.on_message, self.closed = on_message, False

            def close(self):
                self.closed = True

            def just_connected_lora_settings(self):
                return "settings"

        old = Radio("usb", key[2])
        bridge.radios[key] = old
        try:
            with mock.patch.object(bridge, "MeshtasticRadio", Radio):
                device, settings = asyncio.run(bridge.reconnect_meshtastic_lora(key))
        finally:
            bridge.radios.pop(key, None)
        self.assertTrue(old.closed)
        self.assertIsNot(device, old)
        self.assertEqual(settings, "settings")
        saved = device.on_message({"event": "contact_message", "data": {"pubkey_prefix": "!0000abcd", "text": "after"}})
        self.assertEqual(saved["saved_message"]["text"], "after")


if __name__ == "__main__":
    unittest.main()
