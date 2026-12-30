# SPDX-License-Identifier: GPL-3.0-only
import asyncio
import concurrent.futures
import gc
import hashlib
import hmac
import http.client
import io
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from queue import Queue
from struct import pack
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401
import bridge
import meshtastic_radio
from dashboard_store import DashboardStore
from dashboard_updates import UpdateManager
from meshcore.events import Event, EventDispatcher, EventType
from meshcore.packets import PacketType
from meshcore.parsing import parse_status
from meshcore.reader import MessageReader
from meshtastic.protobuf import config_pb2, localonly_pb2
from test_channel_library import FakeCommands
from test_meshtastic import device_config, meshtastic_device
from test_radio_tracking import PUBLIC_KEY as TRACKER_PUBLIC_KEY, advert

HOST = f"127.0.0.1:{bridge.PORT}"
TOKEN = "t" * 43


class MeshCoreInboxLoggingTest(unittest.TestCase):
    def test_automatic_replies_distinguish_timeouts_from_journal_outcomes(self):
        key = ("meshcore", "ble", "AA:BB:CC:DD:EE:FF")
        text = "private inbox payload"
        message = Event(EventType.CONTACT_MSG_RECV, {"pubkey_prefix": "abcdef123456", "text": text, "path_len": 255})
        commands = SimpleNamespace(get_msg=mock.AsyncMock(side_effect=[
            Event(EventType.ERROR, {"reason": "no_event_received"}), message, message,
        ]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "meshcore-inbox.log"
            inbox_log = bridge.MeshCoreInboxLog(path)
            store = DashboardStore(Path(directory) / "dashboard.sqlite3")
            device = SimpleNamespace(commands=commands)
            try:
                with (mock.patch.object(bridge, "meshcore_inbox_log", inbox_log),
                      mock.patch.object(bridge, "dashboard", store),
                      mock.patch.object(bridge, "connect", mock.AsyncMock(return_value=device)),
                      mock.patch.dict(bridge.locks, clear=True)):
                    timeout = asyncio.run(bridge.execute(key, "get_msg", {}, background=True))
                    saved = asyncio.run(bridge.execute(key, "get_msg", {}, background=True))
                    with (mock.patch.object(store, "record_radio_result", side_effect=OSError("private exception")),
                          mock.patch("sys.stderr", new_callable=io.StringIO)):
                        failed = asyncio.run(bridge.execute(key, "get_msg", {}, background=True))
            finally:
                inbox_log.close()
            content = path.read_text(encoding="utf-8")
            rows = [json.loads(line) for line in content.splitlines()]

        self.assertEqual(timeout["event"], "command_error")
        self.assertEqual(saved["saved_message"]["text"], text)
        self.assertIn("dashboard_error", failed)
        self.assertEqual([row["stage"] for row in rows], ["check_started", "sdk_reply", "check_started", "sdk_reply",
                                                         "journal_saved", "check_started", "sdk_reply", "journal_failed"])
        self.assertEqual([row["check"] for row in rows], [1, 1, 2, 2, 2, 3, 3, 3])
        self.assertTrue(all(row["source"] == "automatic" for row in rows))
        self.assertEqual(rows[1]["reason"], "no_event_received")
        self.assertEqual(rows[4]["id"], saved["saved_message"]["id"])
        for private_value in (text, "abcdef123456", "private exception"):
            self.assertNotIn(private_value, content)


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


class OperatorVisibilityPreferenceTest(unittest.TestCase):
    KEY = "radio.dashboard.operatorVisibleRadios"
    RADIOS = [f"meshcore:usb:COM{number}" for number in range(1, 8)]

    def test_selected_panels_persist_in_order_without_removing_other_radios(self):
        with tempfile.TemporaryDirectory() as directory:
            store = DashboardStore(Path(directory) / "dashboard.sqlite3")
            for number, radio in enumerate(self.RADIOS):
                store.set_profile(radio, f"Fixture radio {number + 1}")
            store.set_preferences({"radio.dashboard.receiveFromBoth": "true"})

            with mock.patch.object(bridge, "dashboard", store):
                ids = ["meshcore:usb:com6", self.RADIOS[0], self.RADIOS[5], *self.RADIOS[1:5]]
                bridge.update_dashboard({"op": "preferences", "preferences": {self.KEY: json.dumps(ids)}})
                state = store.snapshot()
                expected = [self.RADIOS[5], *self.RADIOS[:5]]
                self.assertEqual(state["preferences"][self.KEY], json.dumps(expected, separators=(",", ":")))
                self.assertEqual(state["preferences"]["radio.dashboard.receiveFromBoth"], "true")
                self.assertEqual(list(state["profiles"]), self.RADIOS)

                bridge.update_dashboard({"op": "preferences", "preferences": {self.KEY: "[]"}})
                self.assertEqual(store.snapshot()["preferences"][self.KEY], "[]")

    def test_more_than_six_or_malformed_panel_choices_are_rejected(self):
        for invalid in (json.dumps(self.RADIOS), '{"radio":"meshcore:usb:COM1"}',
                        '["meshcore:usb:COM1",17]', '["meshcore:usb:COM0"]', "not JSON", None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "Operator Mode"):
                bridge.validated_preferences({self.KEY: invalid})


class DiagnosticsConnectionTest(unittest.IsolatedAsyncioTestCase):
    async def test_meshcore_open_records_receive_log_metadata_only_for_current_device(self):
        key = ("meshcore", "usb", "COM99")
        dispatcher = EventDispatcher()
        reader = MessageReader(dispatcher)
        await dispatcher.start()
        self.addAsyncCleanup(dispatcher.stop)
        device = SimpleNamespace(is_connected=True, set_keep_channel_secrets=mock.Mock(), subscribe=dispatcher.subscribe,
                                 disconnect=mock.AsyncMock())
        self.enterContext(mock.patch.dict(bridge.radios, clear=True))
        self.enterContext(mock.patch.dict(bridge.connection_targets, clear=True))
        self.enterContext(mock.patch.object(bridge, "dashboard", None))
        self.enterContext(mock.patch.object(bridge, "diagnostics", bridge.RadioDiagnostics()))
        with mock.patch.object(bridge, "connect_meshcore_serial", new=mock.AsyncMock(return_value=device)):
            await bridge.open_radio(key)
        packet = bytes((PacketType.LOG_DATA.value, 16, 256 - 91, 0x0e, 0)) + b"abcd"
        await reader.handle_rx(packet)
        await asyncio.wait_for(dispatcher.queue.join(), 1)
        await bridge.close(key)
        await reader.handle_rx(packet)
        await asyncio.wait_for(dispatcher.queue.join(), 1)
        rows = bridge.diagnostics.snapshot(key)["packets"]
        self.assertEqual(len(rows), 1)
        self.assertEqual({field: value for field, value in rows[0].items() if field != "time"},
                         {"type": "ACK", "route": "Direct", "bytes": 6, "rssi": -91, "snr": 4.0})

    async def test_meshcore_tracking_uses_signed_positions_and_keeps_last_heard_separate(self):
        key = ("meshcore", "usb", "COM99")
        tracker_id = f"meshcore:{TRACKER_PUBLIC_KEY}"
        directory = self.enterContext(tempfile.TemporaryDirectory())
        store = DashboardStore(Path(directory) / "tracking.sqlite3")
        store.save_tracker(tracker_id, "QA sensor")
        dispatcher = EventDispatcher()
        reader = MessageReader(dispatcher)
        await dispatcher.start()
        self.addAsyncCleanup(dispatcher.stop)
        device = SimpleNamespace(is_connected=True, set_keep_channel_secrets=mock.Mock(), subscribe=dispatcher.subscribe,
                                 disconnect=mock.AsyncMock())
        self.enterContext(mock.patch.dict(bridge.radios, clear=True))
        self.enterContext(mock.patch.dict(bridge.connection_targets, clear=True))
        self.enterContext(mock.patch.object(bridge, "dashboard", store))
        self.enterContext(mock.patch.object(bridge, "watched_trackers", frozenset({tracker_id})))
        self.enterContext(mock.patch.object(bridge, "diagnostics", bridge.RadioDiagnostics()))
        with mock.patch.object(bridge, "connect_meshcore_serial", new=mock.AsyncMock(return_value=device)):
            await bridge.open_radio(key)

        now = int(bridge.time())
        log = bytes((PacketType.LOG_DATA.value, 16, 256 - 91))
        await reader.handle_rx(log + advert(b"\x14" + pack("<ii", 29_450_000, -98_420_000), time=now - 60))
        await asyncio.wait_for(dispatcher.queue.join(), 2)
        await reader.handle_rx(log + advert(b"\x04", time=now))
        await asyncio.wait_for(dispatcher.queue.join(), 2)
        await asyncio.wait_for(dispatcher.stop(), 2)
        saved, = store.tracking_snapshot()["trackers"]
        self.assertEqual(len(saved["history"]), 1)
        self.assertEqual(saved["latest"]["timestamp"], now - 60)
        self.assertEqual(saved["latest"]["source"], "meshcore_advert")
        self.assertGreater(saved["last_heard"], saved["latest"]["timestamp"])


class HttpTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        root = Path(cls.folder.name)
        bridge.token = TOKEN
        cls.enterClassContext(mock.patch.object(bridge, "dashboard", DashboardStore(root / "dashboard.sqlite3")))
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

    def test_weather_api_requires_key_validates_ranges_and_returns_saved_nodes(self):
        endpoint = "/api/weather"
        headers = {"X-Mesh-Token": TOKEN}
        self.assertEqual(self.request("GET", endpoint)[0].status, 401)
        self.assertEqual(self.request("GET", endpoint + "?hours=5", headers=headers)[0].status, 400)
        stamp = int(time.time())
        bridge.dashboard.record_weather({"id": "meshtastic:!abcdef12", "report_id": "weather-qa",
            "timestamp": stamp, "received_at": stamp, "metrics": {"temperature_c": 0}})
        for range_hours in (24, 168, 720):
            status, response = self.request("GET", endpoint + f"?hours={range_hours}", headers=headers)
            self.assertEqual(status.status, 200)
            row = next(item for item in json.loads(response)["nodes"] if item["id"] == "meshtastic:!abcdef12")
            self.assertEqual(row["latest"]["temperature_c"]["value"], 0)
            self.assertEqual(len(row["history"]), 1)
        status, response = self.request("GET", endpoint + "?history=0", headers=headers)
        self.assertEqual(status.status, 200)
        self.assertEqual(json.loads(response)["nodes"][0]["history"], [])
        self.assertEqual(self.request("POST", endpoint, {"node_id": "bad"},
            {"Content-Type": "application/json"})[0].status, 401)

    def test_reading_a_nodes_weather_needs_confirmation(self):
        asked = []

        async def read(key, public_key):
            asked.append(public_key)
            return {"id": "meshcore:" + public_key}

        headers = {"X-Mesh-Token": TOKEN, "Content-Type": "application/json"}
        body = {"radio": "meshcore:usb:COM4", "node_id": "ab" * 32}
        with mock.patch.object(bridge, "read_meshcore_weather", read):
            for confirm in ({}, {"confirm": False}, {"confirm": "yes"}):
                response, data = self.request("POST", "/api/weather", {**body, **confirm}, headers)
                self.assertEqual(response.status, 400)
                self.assertIn("Confirm", json.loads(data)["error"])
            self.assertEqual(asked, [])
            self.assertEqual(self.request("POST", "/api/weather", {**body, "confirm": True}, headers)[0].status, 200)
        self.assertEqual(asked, ["ab" * 32])

    def test_tracking_requires_access_and_confirmed_history_removal(self):
        endpoint = "/api/tracking"
        tracker_id = "meshtastic:!10203040"
        json_headers = {"Content-Type": "application/json"}
        headers = {"X-Mesh-Token": TOKEN, **json_headers}
        self.assertEqual(self.request("GET", endpoint)[0].status, 401)
        self.assertEqual(self.request("POST", endpoint, {"op": "save", "id": tracker_id}, json_headers)[0].status, 401)
        save = {"op": "save", "id": tracker_id, "label": "QA tracker", "stale_minutes": 10, "retention_days": 7}
        self.assertEqual(self.request("POST", endpoint, save, headers)[0].status, 200)
        try:
            status, response = self.request("GET", endpoint + "?hours=1", headers=headers)
            self.assertEqual(status.status, 200)
            trackers = json.loads(response)["trackers"]
            saved = next(tracker for tracker in trackers if tracker["id"] == tracker_id)
            self.assertEqual(saved["label"], "QA tracker")
            self.assertIsNone(saved["latest"])
            remove = {"op": "remove", "id": tracker_id}
            self.assertEqual(self.request("POST", endpoint, remove, headers)[0].status, 400)
            self.assertTrue(bridge.dashboard.is_tracking(tracker_id))
        finally:
            self.request("POST", endpoint, {"op": "remove", "id": tracker_id, "confirm": True}, headers)

    def test_tracking_api_exposes_only_unwatched_discovered_nodes(self):
        endpoint = "/api/tracking"
        headers = {"X-Mesh-Token": TOKEN, "Content-Type": "application/json"}
        tracker_id = "meshtastic:!00112233"
        now = int(bridge.time())
        with mock.patch.object(bridge, "tracker_discovery", bridge.TrackerDiscovery()):
            bridge.tracker_discovery.observe(tracker_id, "meshtastic:usb:COM3", now, role="Tracker", reason="Tracker role", label="QA discovered")
            status, body = self.request("GET", endpoint, headers=headers)
            self.assertEqual(status.status, 200)
            self.assertEqual(json.loads(body)["discovered"][0]["id"], tracker_id)
            self.assertEqual(self.request("GET", endpoint)[0].status, 401)
            try:
                status, _ = self.request("POST", endpoint, {"op": "save", "id": tracker_id, "label": "QA tracker"}, headers)
                self.assertEqual(status.status, 200)
                _, body = self.request("GET", endpoint, headers=headers)
                self.assertEqual(json.loads(body)["discovered"], [])
            finally:
                self.request("POST", endpoint, {"op": "remove", "id": tracker_id, "confirm": True}, headers)

    def test_tracking_records_lo_ra_reports_across_receivers_without_browser_polling(self):
        tracker_id = "meshtastic:!10203041"
        first_radio = ("meshtastic", "usb", "COM3")
        second_radio = ("meshtastic", "usb", "COM4")
        now = int(bridge.time())
        position = {"from": 0x10203041, "id": 917, "decoded": {"portnum": "POSITION_APP", "position": {
            "latitudeI": 294502000, "longitudeI": -984200000, "timestamp": now - 200, "precisionBits": 15
        }}}
        telemetry = {"from": 0x10203041, "decoded": {"portnum": "TELEMETRY_APP",
                     "telemetry": {"deviceMetrics": {"batteryLevel": 67}}}}
        bridge.dashboard.save_tracker(tracker_id, "QA field tracker")
        try:
            with mock.patch.object(bridge, "watched_trackers", frozenset({tracker_id})):
                bridge.track_meshtastic_packet(first_radio, position)
                bridge.track_meshtastic_packet(second_radio, position)
                bridge.track_meshtastic_packet(first_radio, {**position, "viaMqtt": True, "id": 918})
                bridge.track_meshtastic_packet(first_radio, telemetry)
            trackers = bridge.dashboard.tracking_snapshot()["trackers"]
            saved = next(tracker for tracker in trackers if tracker["id"] == tracker_id)
            self.assertEqual(len(saved["history"]), 1)
            self.assertEqual(saved["latest"]["receivers"], ["meshtastic:usb:COM3", "meshtastic:usb:COM4"])
            self.assertEqual(saved["latest"]["timestamp"], now - 200)
            self.assertGreater(saved["last_heard"], saved["latest"]["timestamp"])
            self.assertEqual(saved["battery_percent"], 67)
        finally:
            bridge.dashboard.remove_tracker(tracker_id)

    def test_map_library_is_served_without_the_key(self):
        for path, kind in (("/vendor/leaflet/leaflet.js", "text/javascript; charset=utf-8"),
                           ("/vendor/leaflet/leaflet.css", "text/css; charset=utf-8")):
            with self.subTest(path=path):
                response, data = self.request("GET", path)
                self.assertEqual(response.status, 200)
                self.assertEqual(data, (Path(bridge.__file__).parent / path[1:]).read_bytes())
                self.assertEqual(response.getheader("Content-Type"), kind)
                for name, value in {**bridge.SECURITY_HEADERS, "Cross-Origin-Resource-Policy": "same-origin"}.items():
                    self.assertEqual(response.getheader(name), value, name)

    def test_only_the_listed_library_files_are_served(self):
        paths = ["/vendor/leaflet/LICENSE", "/vendor/leaflet/", "/vendor/leaflet", "/vendor/", "/vendor",
                 "/vendor/leaflet/leaflet.js.map", "/vendor/leaflet/LEAFLET.JS", "/vendor/leaflet/leaflet.js/",
                 "/vendor/leaflet/./leaflet.js", "/vendor/leaflet/../../bridge.py", "/vendor/leaflet/../leaflet/leaflet.js",
                 "/vendor/leaflet/%2e%2e/%2e%2e/bridge.py", "/vendor%2fleaflet%2fleaflet.js",
                 "/vendor/leaflet/leaflet.js%00", "/index.html", "/bridge.py", "/VERSION"]
        for path in paths:
            for headers in ({}, {"X-Mesh-Token": TOKEN}):
                with self.subTest(path=path, key=bool(headers)):
                    response, data = self.request("GET", path, headers=headers)
                    self.assertEqual(response.status, 404 if headers else 401)
                    self.assertIn("error", json.loads(data))

    def test_map_library_is_refused_to_other_sites(self):
        response, data = self.request("GET", "/vendor/leaflet/leaflet.js", headers={"Origin": "http://evil.example"})
        self.assertEqual(response.status, 403)
        self.assertNotIn(b"Leaflet", data)
        response, _ = self.request("GET", "/vendor/leaflet/leaflet.js", headers={"Host": f"evil.example:{bridge.PORT}"})
        self.assertEqual(response.status, 403)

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

    def test_diagnostics_is_protected_and_does_not_open_a_radio(self):
        url = "/api/diagnostics?radio=meshcore%3Ausb%3ACOM99"
        response, _ = self.request("GET", url)
        self.assertEqual(response.status, 401)
        with mock.patch.object(bridge, "connect", new_callable=mock.AsyncMock) as connect:
            response, data = self.request("GET", url, headers={"X-Mesh-Token": TOKEN})
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data), {"connected": False, "packets": [], "samples": []})
        connect.assert_not_awaited()

    def test_room_host_setup_needs_access_key_and_explicit_confirmation_to_write(self):
        response, _ = self.request("GET", "/api/room-host/ports")
        self.assertEqual(response.status, 401)
        response, data = self.request("POST", "/api/room-host", {"operation": "save", "address": "COM99"},
                                      {"X-Mesh-Token": TOKEN, "Content-Type": "application/json"})
        self.assertEqual(response.status, 400)
        self.assertIn("Confirm", json.loads(data)["error"])

    def test_room_host_setup_targets_only_the_verified_usb_port(self):
        key = "ab" * 32
        headers = {"X-Mesh-Token": TOKEN, "Content-Type": "application/json"}
        request = {"operation": "save", "address": "com99", "expected_key": key, "confirm": True,
                   "changes": {"name": "Test room"}}
        with (mock.patch.dict(bridge.connection_targets, clear=True),
              mock.patch.object(bridge, "configure_room_host", return_value={"room_key": key}) as save):
            response, data = self.request("POST", "/api/room-host", request, headers)
            self.assertEqual((response.status, json.loads(data)), (200, {"room_key": key}))
            save.assert_called_once_with("COM99", key, {"name": "Test room"})
            bridge.connection_targets[("usb", "COM99")] = SimpleNamespace()
            response, data = self.request("POST", "/api/room-host", request, headers)
            self.assertEqual(response.status, 400)
            self.assertIn("Disconnect", json.loads(data)["error"])
            save.assert_called_once()

    def test_diagnostics_samples_an_idle_connected_radio_once_for_multiple_reads(self):
        key = ("meshcore", "usb", "COM99")
        commands = SimpleNamespace(
            get_stats_radio=mock.AsyncMock(return_value=Event(EventType.STATS_RADIO, {
                "noise_floor": -113, "tx_air_secs": 12, "rx_air_secs": 58,
            })),
            get_stats_core=mock.AsyncMock(return_value=Event(EventType.STATS_CORE, {"uptime_secs": 320})),
        )
        device = SimpleNamespace(is_connected=True, commands=commands)
        url = "/api/diagnostics?radio=meshcore%3Ausb%3ACOM99"
        with (mock.patch.dict(bridge.radios, {key: device}, clear=True),
              mock.patch.dict(bridge.locks, clear=True),
              mock.patch.object(bridge, "diagnostics", bridge.RadioDiagnostics())):
            for _ in range(2):
                response, data = self.request("GET", url, headers={"X-Mesh-Token": TOKEN})
                self.assertEqual(response.status, 200)
                snapshot = json.loads(data)
                self.assertTrue(snapshot["connected"])
                self.assertEqual(len(snapshot["samples"]), 1)
                self.assertEqual(snapshot["samples"][0]["noise_floor"], -113)
                self.assertNotIn("tx_airtime", snapshot["samples"][0])
        commands.get_stats_radio.assert_awaited_once()
        commands.get_stats_core.assert_awaited_once()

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

    def test_local_restart_checks_access_key_origin_and_confirmation(self):
        path = "/api/updates/restart"
        headers = {"Content-Type": "application/json", "X-Mesh-Token": TOKEN}
        with mock.patch.object(bridge.updates, "start_restart", wraps=bridge.updates.start_restart) as restart:
            response, _ = self.request("POST", path, {"confirm": True}, {"Content-Type": "application/json"})
            self.assertEqual(response.status, 401)
            response, _ = self.request("POST", path, {"confirm": True}, {**headers, "Origin": "https://example.org"})
            self.assertEqual(response.status, 403)
            restart.assert_not_called()
            response, data = self.request("POST", path, {"confirm": False}, headers)
            self.assertEqual(response.status, 400)
            self.assertIn("Confirm", json.loads(data)["error"])
        with mock.patch.object(bridge.updates, "start_restart") as restart:
            response, data = self.request("POST", path, {"confirm": True}, headers)
        self.assertEqual((response.status, json.loads(data)), (202, {"accepted": True}))
        restart.assert_called_once_with(True)

    def test_radio_changes_need_confirmation_and_reads_do_not(self):
        started = []

        async def execute(key, action, args, **options):
            started.append(action)
            return {"event": "ok"}

        headers = {"Content-Type": "application/json", "X-Mesh-Token": TOKEN}
        changes = [("set_lora_settings", "meshtastic:usb:/dev/ttyACM0"),
                   ("set_editable_settings", "meshtastic:usb:COM4"),
                   ("set_editable_settings", "meshcore:usb:COM4"),
                   ("load_library_channel", "meshcore:usb:COM4"),
                   ("unload_library_channel", "meshtastic:ble:AA:BB:CC:DD:EE:FF"),
                   ("send_chan_msg", "meshcore:usb:COM4"), ("get_msg", "meshtastic:usb:COM4"),
                   ("scan_nodes", "meshcore:usb:COM4"), ("req_status_sync", "meshcore:usb:COM4")]
        reads = [("get_lora_settings", "meshtastic:usb:/dev/ttyACM0"), ("scan_channel_library", "meshcore:usb:COM4"),
                 ("get_editable_settings", "meshtastic:usb:COM4"), ("get_editable_settings", "meshcore:usb:COM4"),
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

    def test_disconnect_and_connect_need_no_confirmation_and_background_reads_stay_reads(self):
        calls = []

        async def execute(key, action, args, **options):
            calls.append((action, options))
            return {"event": "ok"}

        headers = {"Content-Type": "application/json", "X-Mesh-Token": TOKEN}

        def send(**body):
            response, data = self.request("POST", "/api/action", {"radio": "meshtastic:ble:AA:BB:CC:DD:EE:FF", **body},
                                          headers)
            return response.status, json.loads(data)

        with mock.patch.object(bridge, "execute", execute):
            self.assertEqual(send(action="disconnect")[0], 200)
            self.assertEqual(send(action="overview", resume=True)[0], 200)  # Connect
            status, reply = send(action="get_msg", background=True)
            self.assertEqual(status, 400)
            self.assertIn("Confirm", reply["error"], "Reading the inbox consumes messages, in the background too")
            self.assertEqual(send(action="get_msg", background=True, confirm=True)[0], 200)
            status, reply = send(action="send_msg", background=True, confirm=True)
            self.assertEqual(status, 400)
            self.assertIn("can run in the background", reply["error"])
            self.assertEqual(send(action="overview", background="yes")[0], 200)
        self.assertEqual(calls, [("disconnect", {"background": False, "resume": False}),
                                 ("overview", {"background": False, "resume": True}),
                                 ("get_msg", {"background": True, "resume": False}),
                                 ("overview", {"background": False, "resume": False})])

    def test_removing_a_profile_requires_confirmation_and_stops_stale_reads(self):
        removed, surviving = "meshcore:usb:COM15", "meshcore:usb:COM16"
        bridge.dashboard.set_profile(removed, "Old USB")
        bridge.dashboard.set_profile(surviving, "New USB")
        bridge.dashboard.set_preferences({"radio.dashboard.selected": removed})
        headers = {"Content-Type": "application/json", "X-Mesh-Token": TOKEN}
        request = {"op": "remove_profile", "id": removed}
        response, _ = self.request("POST", "/api/dashboard-state", request, headers)
        self.assertEqual(response.status, 400)
        self.assertIn(removed, bridge.dashboard.snapshot()["profiles"])
        response, data = self.request("POST", "/api/dashboard-state", {**request, "confirm": True}, headers)
        self.assertEqual(response.status, 200)
        snapshot = json.loads(data)
        self.assertNotIn(removed, snapshot["profiles"])
        self.assertIn(surviving, snapshot["profiles"])
        self.assertEqual(snapshot["preferences"]["radio.dashboard.selected"], next(iter(snapshot["profiles"])))
        with mock.patch.object(bridge, "execute_command", new_callable=mock.AsyncMock) as execute:
            action = {"action": "overview", "radio": removed}
            response, data = self.request("POST", "/api/action", {**action, "background": True}, headers)
            self.assertEqual((response.status, json.loads(data)), (200, {"skipped": True}))
            response, data = self.request("POST", "/api/action", {**action, "resume": True}, headers)
            self.assertEqual(response.status, 400)
            self.assertIn("removed", json.loads(data)["error"])
            execute.assert_not_awaited()

    def test_node_map_is_a_read_that_can_run_in_the_background(self):
        calls = []

        async def execute(key, action, args, **options):
            calls.append((key[0], action, options["background"]))
            return {"event": "node_map"}

        headers = {"Content-Type": "application/json", "X-Mesh-Token": TOKEN}
        with mock.patch.object(bridge, "execute", execute):
            for radio in ("meshcore:usb:COM4", "meshtastic:ble:AA:BB:CC:DD:EE:FF"):
                body = {"action": "node_map", "radio": radio, "background": True}
                response, _ = self.request("POST", "/api/action", body, headers)
                self.assertEqual(response.status, 200)
        self.assertEqual(calls, [("meshcore", "node_map", True), ("meshtastic", "node_map", True)])
        for actions in (bridge.ACTIONS, bridge.MESHTASTIC_ACTIONS, bridge.READ):
            self.assertNotIn("node_map", actions, "The map read is not a command of its own in the command tabs")

    def test_trace_path_requires_foreground_confirmation_for_each_protocol(self):
        headers = {"Content-Type": "application/json", "X-Mesh-Token": TOKEN}
        with mock.patch.object(bridge, "execute", new_callable=mock.AsyncMock) as execute:
            execute.return_value = {"event": "trace_path", "data": {"outbound": [], "inbound": []}}
            for radio, destination in (("meshcore:usb:COM4", "aa" * 32),
                                       ("meshtastic:ble:AA:BB:CC:DD:EE:FF", "!00000002")):
                body = {"action": "trace_path", "radio": radio, "args": {"destination_id": destination}}
                response, _ = self.request("POST", "/api/action", body, headers)
                self.assertEqual(response.status, 400)
                response, _ = self.request("POST", "/api/action", {**body, "background": True, "confirm": True}, headers)
                self.assertEqual(response.status, 400)
                response, _ = self.request("POST", "/api/action", {**body, "confirm": True}, headers)
                self.assertEqual(response.status, 200)
            self.assertEqual(execute.await_count, 2)

    def test_radio_status_needs_the_key(self):
        path = "/api/status?radio=meshtastic:ble:AA:BB:CC:DD:EE:FF"
        with mock.patch.object(bridge, "paused_endpoints", set()), mock.patch.object(bridge, "connection_targets", {}), \
                mock.patch.object(bridge, "radios", {}):
            response, data = self.request("GET", path)
            self.assertEqual(response.status, 401)
            self.assertTrue(json.loads(data)["auth_required"])
            response, data = self.request("GET", path, headers={"X-Mesh-Token": TOKEN})
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(data), {"connected": False, "reconnecting": False, "manual_disconnect": False,
                                            "address": "AA:BB:CC:DD:EE:FF", "protocol": "meshtastic"})

    def test_telemetry_requires_the_key_and_selects_one_radio(self):
        usb = "meshcore:usb:COM4"
        headers = {"X-Mesh-Token": TOKEN}
        path = f"/api/telemetry?radio={usb}&minutes=60"
        with tempfile.TemporaryDirectory() as folder:
            store = DashboardStore(Path(folder) / "dashboard.sqlite3")
            store.record_radio_result(usb, "overview", {}, {
                "get_stats_radio": {"event": "stats_radio", "data": {"last_rssi": -78, "noise_floor": -113}},
                "get_stats_packets": {"event": "stats_packets", "data": {"recv": 22}},
            })
            with mock.patch.object(bridge, "dashboard", store):
                response, _ = self.request("GET", path)
                self.assertEqual(response.status, 401)
                response, data = self.request("GET", path, headers=headers)
                self.assertEqual(response.status, 200)
                sample, = json.loads(data)["samples"]
                self.assertIs(type(sample.pop("time")), int)
                self.assertEqual(sample, {"rssi": -78, "noise_floor": -113, "received": 22})
                other = "/api/telemetry?radio=meshtastic:usb:COM5&minutes=60"
                response, data = self.request("GET", other, headers=headers)
                self.assertEqual((response.status, json.loads(data)), (200, {"samples": []}))
                response, _ = self.request("GET", path.replace("60", "1441"), headers=headers)
                self.assertEqual(response.status, 400)

    def test_connection_history_requires_the_key_and_can_filter_by_radio(self):
        path = "/api/connection-history"
        usb = "meshcore:usb:COM4"
        bluetooth = "meshtastic:ble:AA:BB:CC:DD:EE:FF"
        headers = {"X-Mesh-Token": TOKEN}
        with tempfile.TemporaryDirectory() as folder:
            store = DashboardStore(Path(folder) / "dashboard.sqlite3")
            store.set_profile(usb, "Desk radio")
            store.record_connection_event(usb, "connected", occurred_at=100)
            store.record_connection_event(bluetooth, "lost", "The radio link dropped.", occurred_at=200)
            with mock.patch.object(bridge, "dashboard", store):
                response, data = self.request("GET", path)
                self.assertEqual(response.status, 401)
                self.assertTrue(json.loads(data)["auth_required"])
                response, data = self.request("GET", path, headers=headers)
                self.assertEqual(response.status, 200)
                self.assertEqual([(row["radio"], row["event"]) for row in json.loads(data)["events"]],
                                 [(bluetooth, "lost"), (usb, "connected")])
                response, data = self.request("GET", f"{path}?radio={usb}", headers=headers)
                self.assertEqual(response.status, 200)
                rows = json.loads(data)["events"]
                self.assertEqual([(row["radio"], row["label"]) for row in rows], [(usb, "Desk radio")])
                response, _ = self.request("GET", f"{path}?radio=unknown", headers=headers)
                self.assertEqual(response.status, 400)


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

    def test_close_that_runs_out_of_time_says_so_plainly(self):
        failing = bridge.MeshtasticRadio.__new__(bridge.MeshtasticRadio)
        failing.close = mock.Mock(side_effect=TimeoutError("Meshtastic Bluetooth operation timed out."))
        log = io.StringIO()
        with mock.patch("sys.stderr", log), mock.patch.object(threading, "excepthook") as unhandled:
            asyncio.run(asyncio.wait_for(bridge.release(failing), 2))
        unhandled.assert_not_called()
        self.assertEqual(log.getvalue().strip(),
                         "A Meshtastic radio did not finish disconnecting: Meshtastic Bluetooth operation timed out.")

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

    def test_two_automatic_import_requests_scan_and_save_a_new_radio_once(self):
        radio_id = "meshcore:usb:COM4"
        key = bridge.profile(radio_id)
        commands = FakeCommands([("Public", bytes(16)), ("Club", bytes(range(16))), ("", bytes(16))])

        async def import_channels():
            results = await asyncio.gather(*(
                bridge.execute(key, "scan_channel_library", {"on_add": True}) for _ in range(2)
            ))
            imported, skipped = results
            self.assertEqual(imported["imported"], 2)
            self.assertEqual(skipped, {"skipped": True})
            self.assertEqual(commands.reads, [0, 1, 2])
            self.assertEqual({entry["name"] for entry in imported["saved"]}, {"Public", "Club"})
            self.assertNotIn(bytes(range(16)).hex(), json.dumps(imported))

        added = bridge.update_dashboard({"op": "profile", "id": radio_id, "label": "New radio"})
        self.assertTrue(added["channel_import_pending"])
        with mock.patch.object(bridge, "connect", new_callable=mock.AsyncMock,
                               return_value=SimpleNamespace(commands=commands)) as connect:
            asyncio.run(import_channels())
            connect.assert_awaited_once_with(key)
        self.assertFalse(bridge.update_dashboard({"op": "profile", "id": radio_id,
                                                  "label": "Renamed radio"})["channel_import_pending"])

    def test_remote_node_that_does_not_reply_is_named(self):
        # The library returns None when the other node sends no reply, or when the radio refuses to send the request.
        class Commands:
            async def req_status_sync(self, contact, timeout=0, min_timeout=0):
                return None

            async def req_telemetry_sync(self, contact, timeout=0, min_timeout=0):
                return None

        async def connected(key):
            return SimpleNamespace(commands=Commands(), contacts={"ab" * 32: {"adv_name": "Hilltop"}})

        key = ("meshcore", "usb", "COM4")
        with mock.patch.object(bridge, "connect", connected):
            for action in ("req_status_sync", "req_telemetry_sync"):
                with self.subTest(action=action), self.assertRaisesRegex(RuntimeError, r"^No reply from Hilltop\."):
                    asyncio.run(bridge.execute(key, action, {"contact": "AB" * 32}))
            with self.assertRaisesRegex(RuntimeError, r"^No reply from contact cdcdcdcdcdcd\."):
                asyncio.run(bridge.execute(key, "req_status_sync", {"contact": "cd" * 32}))

    def test_a_room_servers_post_counters_are_not_shown_as_airtime(self):
        status = {**parse_status(bytes(56), pubkey_prefix="abababababab"), "rx_airtime": 4 << 16 | 3}

        class Commands:
            async def req_status_sync(self, contact, timeout=0, min_timeout=0):
                return status

        async def connected(key):
            return SimpleNamespace(commands=Commands(), contacts={"ab" * 32: {"type": 3}, "cd" * 32: {"type": 2}})

        def request(contact):
            return asyncio.run(bridge.execute(("meshcore", "usb", "COM4"), "req_status_sync", {"contact": contact}))["data"]

        with mock.patch.object(bridge, "connect", connected):
            room, repeater = request("AB" * 32), request("cd" * 32)
        self.assertEqual((room["total_posts"], room["post_deliveries"]), (3, 4))
        self.assertNotIn("rx_airtime", room)
        self.assertEqual(repeater, status)

    def test_remote_replies_come_back_as_events(self):
        status = parse_status(bytes(56), pubkey_prefix="abababababab")
        readings = [{"channel": 1, "type": "voltage", "value": 4.1}]

        class Commands:
            async def req_status_sync(self, contact, timeout=0, min_timeout=0):
                return status

            async def req_telemetry_sync(self, contact, timeout=0, min_timeout=0):
                return readings

        async def connected(key):
            return SimpleNamespace(commands=Commands(), contacts={})

        key, args = ("meshcore", "usb", "COM4"), {"contact": "ab" * 32}
        with mock.patch.object(bridge, "connect", connected):
            self.assertEqual(asyncio.run(bridge.execute(key, "req_status_sync", dict(args))),
                             {"event": "status_response", "data": status})
            self.assertEqual(asyncio.run(bridge.execute(key, "req_telemetry_sync", dict(args))),
                             {"event": "telemetry_response", "data": {"readings": readings}})

    def setUp(self):
        bridge.locks.clear()
        self.folder = tempfile.TemporaryDirectory()
        self.enterContext(mock.patch.object(bridge, "dashboard", DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")))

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

            def __init__(self, transport, address, on_message=None, **options):
                self.on_message, self.closed = on_message, False

            def close(self):
                self.closed = True

            def just_connected_lora_settings(self):
                return "settings"

        old = Radio("usb", key[2])
        bridge.radios[key] = old
        try:
            with mock.patch.object(bridge, "MeshtasticRadio", Radio), mock.patch.object(bridge, "connection_targets", {}), \
                    mock.patch.object(bridge, "record_connection_event"):
                device = asyncio.run(bridge.reconnect_meshtastic_config(key))
        finally:
            bridge.radios.pop(key, None)
        self.assertTrue(old.closed)
        self.assertIsNot(device, old)
        self.assertEqual(device.just_connected_lora_settings(), "settings")
        saved = device.on_message({"event": "contact_message", "data": {"pubkey_prefix": "!0000abcd", "text": "after"}})
        self.assertEqual(saved["saved_message"]["text"], "after")


class SlowConnectTest(unittest.TestCase):
    """A connection can take longer than the request that started it, as with weak Bluetooth or a large node
    list. The radio it opens must be kept for the next request or closed, never left connected and owned by nothing."""

    RADIO = "meshtastic:ble:A59352A5-5136-A15A-2293-D8FD6529DB2F"
    KEY = bridge.profile(RADIO)

    def setUp(self):
        self.release = threading.Event()  # Set it to let the fake radio finish connecting.
        self.failure = None
        self.started, self.opened, self.roles_written = [], [], []
        test = self

        class SlowRadio:
            def __init__(self, transport, address, on_message=None, **options):
                test.started.append(threading.current_thread())
                if not test.release.wait(5):
                    raise TimeoutError("The test never let the radio connect.")
                if test.failure:
                    raise test.failure
                self.closed = False
                test.opened.append(self)

            @property
            def is_connected(self):
                return not self.closed

            def close(self):
                self.closed = True

            def run(self, action, **args):
                return {"event": "battery_info", "data": {"radio": test.opened.index(self)}}

            def write_lora_settings(self, **settings):
                return {"settings": settings}, True

            def read_lora_settings(self):
                raise RuntimeError("The radio is restarting.")  # A LoRa change restarts the radio.

            def read_device_settings(self):
                if test.roles_written:
                    raise RuntimeError("The radio is restarting.")  # A role change restarts the radio too.
                return "current"

            def device_config_view(self, config):
                return {"revision": config, "settings": {"role": config}}

            def write_device_settings(self, current, role, rebroadcast_mode, revision):
                test.roles_written.append(role)
                return True

        # Run the radio loop on its own thread, as run_server does. HttpTest may already run bridge.loop; this
        # test uses a loop of its own, so neither depends on the order the tests run in.
        self.loop = asyncio.new_event_loop()
        runner = threading.Thread(target=self.loop.run_forever, daemon=True)
        runner.start()
        # A failed connection is logged. Keep that out of the test output; tests that check it read self.log.
        self.log = io.StringIO()
        for name, value in (("loop", self.loop), ("MeshtasticRadio", SlowRadio), ("REQUEST_TIMEOUT", 0.2),
                            ("dashboard", None), ("stopping", False)):
            patcher = mock.patch.object(bridge, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("sys.stderr", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)
        for state in (bridge.radios, bridge.locks, bridge.connecting, bridge.unwanted, bridge.disconnecting,
                      bridge.connection_targets, bridge.paused_endpoints, bridge.meshtastic_inboxes):
            state.clear()
        self.addCleanup(self.stop_loop, runner)

    def stop_loop(self, runner):
        self.release.set()
        self.wait_until(lambda: not bridge.connecting and not bridge.disconnecting and not bridge.pending_closes)
        self.loop.call_soon_threadsafe(self.loop.stop)
        runner.join(2)
        self.loop.close()
        for state in (bridge.radios, bridge.locks, bridge.unwanted, bridge.connection_targets, bridge.paused_endpoints,
                      bridge.meshtastic_inboxes):
            state.clear()

    def wait_until(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            if time.monotonic() > deadline:
                self.fail("Timed out waiting for the bridge")
            time.sleep(0.01)

    def request(self, action="get_bat", radio=None, args=None, **extra):
        """Send an action the way the page does. The handler answers 504 and cancels the work after REQUEST_TIMEOUT."""
        replies = []
        handler = bridge.Handler.__new__(bridge.Handler)
        handler.path = "/api/action"
        handler.reply = lambda data, status=200: replies.append((status, data))
        handler.apply_request({"action": action, "radio": radio or self.RADIO, "args": args or {}, "confirm": True, **extra})
        return replies[0]

    def test_fast_connection_answers_its_own_request(self):
        bridge.REQUEST_TIMEOUT = 5
        self.release.set()
        self.assertEqual(self.request(), (200, {"event": "battery_info", "data": {"radio": 0}}))
        self.assertIs(bridge.radios[self.KEY], self.opened[0])
        self.assertEqual(bridge.connecting, {})

    def test_radio_that_connects_after_its_request_timed_out_is_kept(self):
        status, reply = self.request()
        self.assertEqual(status, 504)
        self.release.set()
        self.wait_until(lambda: self.KEY in bridge.radios)
        self.assertIn("still connecting", reply["error"])
        self.assertEqual(self.request(), (200, {"event": "battery_info", "data": {"radio": 0}}))
        self.assertEqual(len(self.started), 1, "The next request must use the radio that connected")

    def test_retry_waits_for_the_connection_still_opening(self):
        self.assertEqual(self.request()[0], 504)
        self.assertEqual(self.request()[0], 504)
        self.assertEqual(len(self.started), 1, "Connections to one radio must never overlap")
        bridge.REQUEST_TIMEOUT = 5
        threading.Timer(0.1, self.release.set).start()
        self.assertEqual(self.request(), (200, {"event": "battery_info", "data": {"radio": 0}}))
        self.assertEqual(len(self.started), 1)

    def test_disconnect_answers_at_once_and_closes_the_radio_once_connected(self):
        self.assertEqual(self.request()[0], 504)
        # A retry waiting for the connection holds the radio's lock. Disconnect must not wait for it.
        lock = bridge.locks[self.KEY[1:]]
        asyncio.run_coroutine_threadsafe(lock.acquire(), self.loop).result(1)
        self.addCleanup(self.loop.call_soon_threadsafe, lock.release)
        bridge.REQUEST_TIMEOUT = 1
        self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
        self.release.set()
        self.wait_until(lambda: self.opened and self.opened[0].closed)
        self.wait_until(lambda: not bridge.connecting)
        self.assertNotIn(self.KEY, bridge.radios)

    def test_disconnect_on_the_other_firmware_closes_the_connection_opening_on_its_port(self):
        # A port is one radio, whichever firmware profile is connecting to it, as "still connecting" already says.
        self.assertEqual(self.request(radio="meshtastic:usb:/dev/ttyACM0")[0], 504)
        lock = bridge.locks[("usb", "/dev/ttyACM0")]
        asyncio.run_coroutine_threadsafe(lock.acquire(), self.loop).result(1)  # A request waiting for it.
        self.addCleanup(self.loop.call_soon_threadsafe, lock.release)
        bridge.REQUEST_TIMEOUT = 1
        self.assertEqual(self.request("disconnect", radio="meshcore:usb:/dev/ttyACM0"), (200, {"connected": False}))
        self.release.set()
        self.wait_until(lambda: self.opened and self.opened[0].closed)
        self.wait_until(lambda: not bridge.connecting)
        self.assertEqual(bridge.radios, {})

    def test_requests_waiting_when_disconnect_is_pressed_do_not_connect_the_radio_again(self):
        self.assertEqual(self.request()[0], 504)
        bridge.REQUEST_TIMEOUT = 5
        replies = []
        # Reads from another browser: one waits for the connection, the next for its turn.
        waiting = [threading.Thread(target=lambda: replies.append(self.request())) for _ in range(2)]
        for thread in waiting:
            thread.start()
        lock = bridge.locks[self.KEY[1:]]
        self.wait_until(lambda: lock.locked() and len(lock._waiters or ()) == 1)
        self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
        self.release.set()
        for thread in waiting:
            thread.join(5)
        self.assertEqual(replies, [(400, {"error": "The radio was disconnected before it finished connecting."})] * 2)
        self.assertEqual(len(self.started), 1)
        self.assertTrue(self.opened[0].closed)
        self.wait_until(lambda: not bridge.connecting and not bridge.disconnecting and not bridge.pending_closes)
        self.assertNotIn(self.KEY, bridge.radios)
        self.assertNotIn("Could not connect", self.log.getvalue(), "A radio that Disconnect closed is not a failure")

    def test_explicit_connect_after_disconnect_opens_usb_again(self):
        usb = "meshtastic:usb:/dev/ttyACM0"
        self.assertEqual(self.request(radio=usb)[0], 504)
        self.assertEqual(self.request("disconnect", radio=usb), (200, {"connected": False}))
        bridge.REQUEST_TIMEOUT = 5
        threading.Timer(0.1, self.release.set).start()
        # It waits for the declined connection to close, then connects from scratch.
        self.assertEqual(self.request("overview", radio=usb, resume=True)[0], 200)
        self.assertEqual(self.request(radio=usb), (200, {"event": "battery_info", "data": {"radio": 1}}))
        self.assertTrue(self.opened[0].closed)

    def test_disconnect_while_the_old_radio_closes_starts_no_connection(self):
        # Before it connects, an attempt closes the radio's old connection, which can take a while.
        old_closed = threading.Event()

        async def disconnect_slowly():
            await asyncio.to_thread(old_closed.wait, 5)

        bridge.radios[self.KEY] = SimpleNamespace(is_connected=False, disconnect=disconnect_slowly)
        self.release.set()  # The new connection would open at once if it started.
        self.assertEqual(self.request()[0], 504)
        self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
        old_closed.set()
        self.wait_until(lambda: not bridge.connecting)
        self.assertEqual(self.started, [], "A connection that Disconnect declined must not start")
        self.assertNotIn(self.KEY, bridge.radios)

    def test_disconnect_waiting_its_turn_pauses_usb_before_the_lock_is_released(self):
        # A read queued ahead of Disconnect must observe the pause before trying to open the radio.
        usb = "meshtastic:usb:/dev/ttyACM0"
        lock = bridge.locks.setdefault(("usb", "/dev/ttyACM0"), asyncio.Lock())
        asyncio.run_coroutine_threadsafe(lock.acquire(), self.loop).result(1)
        replies = {}
        bridge.REQUEST_TIMEOUT = 1
        reading = threading.Thread(target=lambda: replies.update(read=self.request(radio=usb)))
        reading.start()
        self.wait_until(lambda: len(lock._waiters or ()) == 1)  # The read is queued for the lock.
        disconnecting = threading.Thread(target=lambda: replies.update(disconnect=self.request("disconnect", radio=usb)))
        disconnecting.start()
        self.wait_until(lambda: len(lock._waiters or ()) == 2)  # Disconnect is queued behind it.
        self.loop.call_soon_threadsafe(lock.release)
        reading.join(5)
        disconnecting.join(5)
        self.assertEqual(replies["read"], (400, {"error": bridge.CONNECTION_PAUSED}))
        self.assertEqual(replies["disconnect"], (200, {"connected": False}))
        self.assertEqual(self.started, [])
        self.assertEqual(bridge.radios, {})

    def test_disconnect_as_the_connection_finishes_closes_the_radio(self):
        # A finished connection is forgotten a moment later. A Disconnect in between must still close the radio.
        forget = bridge.forget
        with mock.patch.object(bridge, "forget", lambda *args: self.loop.call_later(0.5, forget, *args)):
            self.assertEqual(self.request()[0], 504)
            self.release.set()
            self.wait_until(lambda: self.KEY in bridge.radios)
            bridge.REQUEST_TIMEOUT = 1
            self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
            self.assertTrue(self.opened[0].closed)
        self.wait_until(lambda: not bridge.connecting)
        self.assertNotIn(self.KEY, bridge.radios)

    def test_exit_closes_a_radio_that_finishes_connecting_later(self):
        self.assertEqual(self.request()[0], 504)
        closing = asyncio.run_coroutine_threadsafe(bridge.disconnect_radios(), self.loop)
        with self.assertRaises(TimeoutError):
            closing.result(0.2)  # It waits for the connection, for as long as its caller allows.
        closing.cancel()  # run_server stops waiting after a few seconds.
        self.release.set()
        self.wait_until(lambda: self.opened and self.opened[0].closed)
        self.assertNotIn(self.KEY, bridge.radios)

    def test_exit_with_requests_waiting_opens_no_radio(self):
        self.assertEqual(self.request()[0], 504)
        bridge.REQUEST_TIMEOUT = 5
        replies = []
        # Page reads: one waits for the connection, the next for its turn.
        waiting = [threading.Thread(target=lambda: replies.append(self.request())) for _ in range(2)]
        for thread in waiting:
            thread.start()
        lock = bridge.locks[self.KEY[1:]]
        self.wait_until(lambda: lock.locked() and len(lock._waiters or ()) == 1)
        closing = asyncio.run_coroutine_threadsafe(bridge.disconnect_radios(), self.loop)
        self.release.set()
        closing.result(2)
        for thread in waiting:
            thread.join(5)
        self.assertEqual(len(self.started), 1, "Once exit has begun, no request may open the radio")
        self.assertEqual(replies, [(400, {"error": "The dashboard is stopping."})] * 2)
        self.assertEqual((bridge.connecting, bridge.radios), ({}, {}))

    def test_connection_thread_cannot_delay_exit(self):
        from concurrent.futures import thread as pool
        self.assertEqual(self.request()[0], 504)
        self.wait_until(lambda: self.started)
        # Python joins these threads when it exits, even daemon ones, so a connection that never finished would hang it.
        self.assertFalse([thread for thread in self.started if thread in pool._threads_queues])

    def test_library_exit_while_connecting_is_reported(self):
        class Exits:
            def __init__(self, transport, address, on_message=None, **options):
                raise SystemExit(1)  # The Meshtastic library calls sys.exit() on some errors.

        bridge.REQUEST_TIMEOUT = 5
        with mock.patch.object(bridge, "MeshtasticRadio", Exits):
            status, reply = self.request()
        self.assertEqual(status, 400)
        self.assertIn("stopped while connecting", reply["error"])
        self.assertTrue(self.loop.is_running(), "sys.exit() in the library must not stop the radio loop")

    def test_failed_connection_after_a_timeout_leaves_nothing_behind(self):
        unhandled = []
        self.loop.set_exception_handler(lambda loop, context: unhandled.append(context["message"]))
        self.failure = RuntimeError("The radio refused the connection.")
        self.assertEqual(self.request()[0], 504)
        self.release.set()
        self.wait_until(lambda: not bridge.connecting)
        asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), self.loop).result(1)
        gc.collect()
        self.assertEqual(unhandled, [], "A failure nobody waited for must not be logged as unhandled")
        logged = [line for line in self.log.getvalue().splitlines() if line.startswith("Could not connect")]
        self.assertEqual(logged, [f"Could not connect to {self.RADIO}: The radio refused the connection."])
        self.failure = None
        bridge.REQUEST_TIMEOUT = 5
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(len(self.started), 2)

    def test_retry_waiting_for_a_failed_connection_reports_why(self):
        self.failure = RuntimeError("The Meshtastic radio connected over Bluetooth but didn't send its settings. "
                                    "Restart it, then try again.")
        self.assertEqual(self.request()[0], 504)
        bridge.REQUEST_TIMEOUT = 5
        threading.Timer(0.1, self.release.set).start()
        self.assertEqual(self.request(), (400, {"error": str(self.failure)}))
        self.assertEqual(len(self.started), 1, "A retry that waited for the connection must not start another")

    def test_meshcore_connection_that_outlasts_its_request_is_kept(self):
        radio = "meshcore:usb:/dev/ttyACM0"
        opened = []

        class Commands:
            async def get_bat(self):
                return {"level": 3900}

        async def create_serial(address):
            await asyncio.to_thread(self.release.wait, 5)  # A request that times out must not stop this partway.
            opened.append(SimpleNamespace(is_connected=True, commands=Commands(),
                                          set_keep_channel_secrets=lambda keep: None))
            return opened[-1]

        with mock.patch.object(bridge, "connect_meshcore_serial", create_serial):
            self.assertEqual(self.request(radio=radio)[0], 504)
            self.release.set()
            self.wait_until(lambda: bridge.profile(radio) in bridge.radios)
            self.assertEqual(self.request(radio=radio), (200, {"level": 3900}))
        self.assertEqual(len(opened), 1)

    def test_other_firmware_on_the_same_port_waits_for_the_connection(self):
        seen = []

        class Commands:
            async def get_bat(self):
                return {"level": 3900}

        async def create_serial(address):
            seen.append([radio.closed for radio in self.opened])
            return SimpleNamespace(is_connected=True, commands=Commands(), set_keep_channel_secrets=lambda keep: None)

        self.assertEqual(self.request(radio="meshtastic:usb:/dev/ttyACM0")[0], 504)
        with mock.patch.object(bridge, "connect_meshcore_serial", create_serial):
            # The port is still busy with the Meshtastic connection, whichever firmware the request is for.
            status, reply = self.request(radio="meshcore:usb:/dev/ttyACM0")
            self.assertEqual((status, reply["error"]), (504, "The radio is still connecting. Try again in a minute."))
            bridge.REQUEST_TIMEOUT = 5
            threading.Timer(0.1, self.release.set).start()
            self.assertEqual(self.request(radio="meshcore:usb:/dev/ttyACM0"), (200, {"level": 3900}))
        self.assertEqual(seen, [[True]], "MeshCore must open the port only after the Meshtastic radio closed")

    def test_lora_change_whose_reconnect_outlasts_its_request_keeps_the_radio(self):
        bridge.REQUEST_TIMEOUT = 5
        self.release.set()
        self.assertEqual(self.request()[0], 200)
        # The radio restarts after a LoRa change, and reconnecting takes longer than the request.
        self.release.clear()
        bridge.REQUEST_TIMEOUT = 0.5
        settings = {"region": 1, "preset": 0, "frequency_slot": 0, "clear_frequency_override": False, "revision": "r"}
        status, reply = self.request("set_lora_settings", args=settings)
        self.assertEqual(status, 504)
        self.assertIn("still connecting", reply["error"])
        self.assertIn("read its LoRa settings", reply["error"])
        self.release.set()
        self.wait_until(lambda: len(self.opened) == 2 and bridge.radios.get(self.KEY) is self.opened[1])
        self.assertTrue(self.opened[0].closed)
        bridge.REQUEST_TIMEOUT = 5
        self.assertEqual(self.request(), (200, {"event": "battery_info", "data": {"radio": 1}}))
        self.assertEqual(len(self.started), 2)

    def test_device_settings_change_whose_reconnect_outlasts_its_request_says_to_check_it(self):
        bridge.REQUEST_TIMEOUT = 5
        self.release.set()
        self.assertEqual(self.request()[0], 200)
        # A role change restarts the radio too, and reconnecting takes longer than the request.
        self.release.clear()
        bridge.REQUEST_TIMEOUT = 0.5
        settings = {"role": "ROUTER", "rebroadcast_mode": "ALL", "revision": "current"}
        status, reply = self.request("set_meshtastic_device_config", args=settings)
        self.assertEqual((status, self.roles_written), (504, ["ROUTER"]))
        self.assertIn("still connecting", reply["error"])
        self.assertIn("read its device settings to check whether the change was saved", reply["error"])
        self.release.set()
        self.wait_until(lambda: len(self.opened) == 2 and bridge.radios.get(self.KEY) is self.opened[1])


class TransportWordingTest(unittest.TestCase):
    """Errors say what to check for how the radio is connected: a USB cable, or Bluetooth range."""

    def test_timeout_names_what_to_check_for_the_connection_type(self):
        with mock.patch.dict(bridge.connecting, clear=True), mock.patch.dict(bridge.radios, clear=True):
            usb = bridge.timed_out(("meshcore", "usb", "/dev/ttyACM0"), "get_bat")
            ble = bridge.timed_out(("meshcore", "ble", "AA:BB:CC:DD:EE:FF"), "get_bat")
        self.assertIn("/dev/ttyACM0", usb)
        self.assertNotIn("Bluetooth", usb)
        self.assertIn("Bluetooth", ble)

    def test_timeout_on_a_connected_radio_says_it_may_be_busy(self):
        # A request can wait its turn behind a long one, such as a channel library scan, and run out of time.
        key = ("meshcore", "usb", "/dev/ttyACM0")
        with mock.patch.dict(bridge.connecting, clear=True), \
                mock.patch.dict(bridge.radios, {key: SimpleNamespace(is_connected=True)}, clear=True):
            reply = bridge.timed_out(key, "get_bat")
        self.assertIn("busy with another request", reply)
        self.assertIn("/dev/ttyACM0", reply)

    def test_timeout_reply_survives_a_connection_finishing_meanwhile(self):
        # The reply is worded on the request's thread, while the radio loop adds and removes connections.
        finished = ("meshcore", "ble", "AA:BB:CC:DD:EE:FF")

        class Key(tuple):
            def __getitem__(self, item):
                bridge.connecting.pop(finished, None)  # The radio loop forgets a finished connection meanwhile.
                return tuple.__getitem__(self, item)

        opening = {Key(("meshtastic", "usb", "COM7")): None, finished: None}
        with mock.patch.dict(bridge.connecting, opening, clear=True), mock.patch.dict(bridge.radios, clear=True):
            reply = bridge.timed_out(("meshcore", "usb", "/dev/ttyACM0"), "get_bat")
        self.assertIn("didn't answer in time", reply)

    def test_radio_that_does_not_connect_names_what_to_check(self):
        usb = self.open_fails("meshcore:usb:/dev/ttyACM0")
        self.assertIn("/dev/ttyACM0", usb)
        self.assertNotIn("Bluetooth", usb)
        self.assertIn("Bluetooth pairing", self.open_fails("meshcore:ble:AA:BB:CC:DD:EE:FF"))

    def open_fails(self, radio):
        """Open a radio whose firmware doesn't answer, as when a Meshtastic radio is added as MeshCore."""
        async def nothing(*args, **kwargs):
            return None  # MeshCore gives up after its retries.

        with mock.patch.object(bridge, "connect_meshcore_serial", nothing), \
                mock.patch.object(bridge, "connect_meshcore_ble", nothing), \
                mock.patch.dict(bridge.radios, clear=True), mock.patch.object(bridge, "unwanted", set()), \
                self.assertRaises(RuntimeError) as caught:
            asyncio.run(bridge.open_radio(bridge.profile(radio)))
        return str(caught.exception)

    def test_failed_lora_read_names_what_to_check_for_the_connection_type(self):
        usb = self.lora_read_fails("meshtastic:usb:/dev/ttyACM0")
        self.assertIn("USB cable on /dev/ttyACM0", usb)
        self.assertNotIn("Bluetooth", usb)
        self.assertIn("Bluetooth", self.lora_read_fails("meshtastic:ble:AA:BB:CC:DD:EE:FF"))

    def lora_read_fails(self, radio):
        """Read LoRa settings from a radio that stopped answering and doesn't reconnect."""
        device = SimpleNamespace(read_lora_settings=mock.Mock(side_effect=RuntimeError("No reply.")))

        async def connect(key):
            return device

        async def reconnect(key):
            raise RuntimeError("The radio did not connect.")

        with mock.patch.object(bridge, "connect", connect), \
                mock.patch.object(bridge, "reconnect_meshtastic_config", reconnect), \
                self.assertRaises(RuntimeError) as caught:
            asyncio.run(bridge.meshtastic_lora_settings(bridge.profile(radio), "get_lora_settings", {}))
        return str(caught.exception)


class EditableSettingsBridgeTest(unittest.TestCase):
    def test_reconnect_verifies_an_attempted_save_without_resending(self):
        key = bridge.profile("meshtastic:ble:AA:BB:CC:DD:EE:FF")
        original, reconnected, pending = object(), object(), object()
        reply = {"section": "display", "fields": [], "revision": "verified"}
        interrupted = bridge.EditableSettingsReadError("Link interrupted", pending=pending)
        with mock.patch.object(bridge, "connect", return_value=original), \
                mock.patch.object(bridge, "reconnect_meshtastic_config", return_value=reconnected), \
                mock.patch.object(bridge, "editable_settings", side_effect=interrupted) as save, \
                mock.patch.object(bridge, "finish_editable_settings", return_value=reply) as verify:
            result = asyncio.run(bridge.editable_radio_settings(key, "set_editable_settings", {
                "section": "display", "revision": "snapshot", "changes": {"screen_on_secs": 30},
            }))
        self.assertEqual(result, reply)
        save.assert_called_once_with(original, section="display", revision="snapshot", changes={"screen_on_secs": 30})
        verify.assert_called_once_with(reconnected, pending, from_handshake=True)

    def test_cancelled_save_holds_the_endpoint_until_verification_finishes(self):
        async def scenario():
            key = bridge.profile("meshcore:usb:COM4")
            started, finish = asyncio.Event(), asyncio.Event()

            async def save(*args, **kwargs):
                started.set()
                await finish.wait()

            with mock.patch.object(bridge, "locks", {}), \
                    mock.patch.object(bridge, "dashboard", None), \
                    mock.patch.object(bridge, "connect", return_value=SimpleNamespace(commands=object())), \
                    mock.patch.object(bridge, "write_meshcore_editor", side_effect=save):
                task = asyncio.create_task(bridge.execute(key, "set_editable_settings", {
                    "section": "device", "revision": "snapshot", "changes": {"name": "Desk"},
                }))
                await asyncio.wait_for(started.wait(), 2)
                try:
                    task.cancel()
                    await asyncio.sleep(0)
                    self.assertTrue(bridge.locks[key[1:]].locked())
                finally:
                    finish.set()
                    await asyncio.gather(task, return_exceptions=True)
                self.assertFalse(bridge.locks[key[1:]].locked())

        asyncio.run(scenario())


class LoRaSettingsBridgeTest(unittest.TestCase):
    def test_firmware_adjustment_returns_read_back_values_with_a_warning(self):
        key = bridge.profile("meshtastic:usb:COM4")
        lora_type = config_pb2.Config.LoRaConfig
        requested = lora_type(hop_limit=0, tx_enabled=False, tx_power=0)
        reported = lora_type(hop_limit=3, tx_enabled=True, tx_power=22)
        device = SimpleNamespace(
            write_lora_settings=mock.Mock(return_value=(bridge.lora_config_view(requested), True)),
            read_lora_settings=mock.Mock(return_value=reported),
        )
        with mock.patch.object(bridge, "connect", return_value=device), mock.patch.object(bridge.asyncio, "sleep"):
            reply = asyncio.run(bridge.meshtastic_lora_settings(
                key, "set_lora_settings", {"hop_limit": 0, "tx_enabled": False, "tx_power": 0},
            ))
        self.assertEqual(reply["settings"], bridge.lora_config_view(reported)["settings"])
        for setting in ("hop limit", "transmit enabled", "transmit power"):
            self.assertIn(setting, reply["warning"])
        device.write_lora_settings.assert_called_once()
        self.assertEqual(device.read_lora_settings.call_count, 2)


class DeviceSettingsBridgeTest(unittest.TestCase):
    """A device settings save is read back, and the reply says what the radio reports now."""

    KEY = bridge.profile("meshtastic:usb:COM4")

    def save(self, after, send_error=None):
        """Change CLIENT/ALL to CLIENT_MUTE/LOCAL_ONLY on a radio that reports `after` once the save is sent."""
        device, sent = meshtastic_device("2.7.15")
        current = device_config()
        reads = iter([current, after, after])
        device.read_device_settings = lambda: next(reads)
        if send_error is not None:
            device.interface.localNode._sendAdmin = mock.Mock(side_effect=send_error)

        async def connect(key, **options):
            return device

        args = {"role": "CLIENT_MUTE", "rebroadcast_mode": "LOCAL_ONLY",
                "revision": device.device_config_view(current)["revision"]}
        with mock.patch.object(bridge, "connect", connect):
            return asyncio.run(bridge.meshtastic_device_settings(self.KEY, "set_meshtastic_device_config", args)), sent

    def test_save_is_verified_by_reading_it_back(self):
        result, sent = self.save(device_config("CLIENT_MUTE", "LOCAL_ONLY"))
        self.assertEqual(len(sent), 1)
        self.assertEqual(result["settings"], {"role": "CLIENT_MUTE", "rebroadcast_mode": "LOCAL_ONLY"})
        self.assertNotIn("warning", result)

    def test_radio_that_kept_other_values_is_reported(self):
        result, _ = self.save(device_config())
        self.assertEqual(result["settings"], {"role": "CLIENT", "rebroadcast_mode": "ALL"})
        self.assertIn("reported different values", result["warning"])

    def test_save_cut_off_before_the_radio_took_it_says_so(self):
        # The radio still reports what it had, so the save never arrived. Say so, instead of calling it a mismatch.
        with self.assertRaisesRegex(RuntimeError, "connection was interrupted.*still reports its previous settings"):
            self.save(device_config(), send_error=OSError("Bluetooth link lost"))

    def test_save_whose_reply_was_lost_is_verified_by_reading_it_back(self):
        result, _ = self.save(device_config("CLIENT_MUTE", "LOCAL_ONLY"), send_error=OSError("Bluetooth link lost"))
        self.assertEqual(result["settings"], {"role": "CLIENT_MUTE", "rebroadcast_mode": "LOCAL_ONLY"})
        self.assertNotIn("warning", result)

    def test_device_settings_are_refused_for_meshcore(self):
        async def connect(key, **options):
            raise AssertionError("A MeshCore radio was opened for Meshtastic device settings.")

        with mock.patch.object(bridge, "connect", connect), self.assertRaisesRegex(ValueError, "Choose a Meshtastic radio"):
            asyncio.run(bridge.meshtastic_device_settings(bridge.profile("meshcore:usb:COM4"),
                                                          "set_meshtastic_device_config", {}))


class SettingsReadTest(unittest.TestCase):
    """The Settings view reads every listed radio in the background. It reads only radios that are connected."""

    def test_settings_read_of_a_radio_that_is_not_connected_is_skipped_without_connecting(self):
        async def connect(key, **options):
            raise AssertionError("A settings read opened a connection")

        absent, dropped = bridge.profile("meshcore:usb:COM4"), bridge.profile("meshtastic:usb:COM5")
        with mock.patch.object(bridge, "connect", connect), \
                mock.patch.object(bridge, "radios", {dropped: SimpleNamespace(is_connected=False)}):
            for key in (absent, dropped):
                with self.subTest(key=key):
                    self.assertEqual(asyncio.run(bridge.read_radio_settings(key)), {"skipped": True})

    def test_blank_and_non_finite_values_are_left_out_and_units_added(self):
        section = bridge.settings_section("LoRa", ("Name", "  "), ("Missing", None), ("Bad", float("nan")),
                                          ("Inf", float("inf")), ("Freq", 869.525, "MHz"), ("Off", False),
                                          ("Zero", 0), ("List", [1]))
        self.assertEqual(section["fields"], [{"label": "Freq", "value": "869.525 MHz"},
                                             {"label": "Off", "value": False}, {"label": "Zero", "value": 0}])

    def test_meshcore_settings_drop_empty_sections_and_refuse_a_missing_profile(self):
        class Commands:
            def __init__(self, profile):
                self.profile = profile

            async def send_appstart(self):
                return self.profile

            async def send_device_query(self):
                return Event(EventType.ERROR, {})

            async def get_autoadd_config(self):
                return None

            async def get_tuning(self):
                return Event(EventType.ERROR, {})

        device = SimpleNamespace(is_connected=True,
                                 commands=Commands(Event(EventType.SELF_INFO, {"name": "Base", "radio_freq": 910.525})))
        key = bridge.profile("meshcore:usb:COM4")
        with mock.patch.object(bridge, "radios", {key: device}):
            result = asyncio.run(bridge.read_radio_settings(key))
            self.assertEqual([section["name"] for section in result["data"]["sections"]], ["Device", "LoRa"])
            device.commands = Commands(Event(EventType.ERROR, {}))
            with self.assertRaisesRegex(RuntimeError, "did not return its current settings"):
                asyncio.run(bridge.read_radio_settings(key))

    def test_meshtastic_settings_show_a_region_newer_than_the_library(self):
        # Firmware newer than the installed library can use a region the library doesn't name yet.
        config = localonly_pb2.LocalConfig()
        config.lora.region = 250
        config.lora.use_preset = True
        device, _ = meshtastic_device("2.7.15")
        device.interface.getMyNodeInfo = lambda: {"user": {"longName": "Hilltop", "shortName": "HT"}}
        device.interface.localNode.localConfig = config
        device.interface.localNode.channels = [None] * 8
        device.read_lora_settings = lambda: config.lora
        sections = {section["name"]: section["fields"] for section in bridge.meshtastic_settings_sections(device)}
        self.assertIn({"label": "Node name", "value": "Hilltop"}, sections["Device"])
        self.assertIn({"label": "Region", "value": "250"}, sections["LoRa"])

    def test_settings_name_the_hardware_and_firmware_plainly(self):
        # Both settings boards use the names the Firmware and hardware readings use.
        config = localonly_pb2.LocalConfig()
        config.lora.use_preset = True
        device, _ = meshtastic_device("2.7.15")
        replies = {"send_appstart": {"name": "Hilltop"}, "send_device_query": {"model": "T-Beam", "ver": "2.7.15"}}
        device.run = lambda name: {"data": replies[name]}
        device.interface.localNode.localConfig = config
        device.interface.localNode.channels = [None] * 8
        device.read_lora_settings = lambda: config.lora
        meshtastic = {section["name"]: section["fields"] for section in bridge.meshtastic_settings_sections(device)}

        class Commands:
            async def send_appstart(self):
                return Event(EventType.SELF_INFO, {"name": "Base"})

            async def send_device_query(self):
                return Event(EventType.DEVICE_INFO, {"model": "RAK4631", "ver": "1.17.1"})

            async def get_autoadd_config(self):
                return None

            async def get_tuning(self):
                return None

        meshcore = {section["name"]: section["fields"]
                    for section in asyncio.run(bridge.meshcore_settings_sections(Commands()))}
        for device_fields, model, firmware in ((meshtastic["Device"], "T-Beam", "2.7.15"),
                                               (meshcore["Device"], "RAK4631", "1.17.1")):
            with self.subTest(model=model):
                self.assertIn({"label": "Hardware model", "value": model}, device_fields)
                self.assertIn({"label": "Firmware version", "value": firmware}, device_fields)


class CommandLabelTest(unittest.TestCase):
    def test_readings_use_the_overview_card_titles(self):
        # Readings lists these commands. The same reading must not have two names.
        page = (support.ROOT / "index.html").read_text("utf-8")
        cards = re.search(r"(?m)^const cards=\{(.*?)\};", page)
        self.assertIsNotNone(cards, "The page's reading card titles are missing")
        titles = dict(re.findall(r"(\w+):'([^']+)'", cards.group(1)))
        self.assertEqual(len(titles), 6)
        for command, title in titles.items():
            with self.subTest(command=command):
                self.assertEqual(bridge.LABELS.get(command), title)

    def test_commands_are_not_shown_by_their_library_names(self):
        # Library names are shortened ("loc", "advert", "stats"); the command lists spell them out.
        for firmware in ("meshcore", "meshtastic"):
            for entry in bridge.catalog(firmware):
                with self.subTest(firmware=firmware, command=entry["id"]):
                    self.assertNotRegex(entry["label"], r"(?i)\b(?:get stats|stats|req|sync|coords|tx|autoadd|freq|vars?|"
                                                        r"loc|env|base|multi|acks|advert|self|msg)\b")
                    self.assertNotIn("_", entry["label"])

    def test_every_command_has_a_chosen_name(self):
        # Only these library names already read as plain English, so they may be shown as they are.
        plain = {"get_channel", "set_channel", "get_contacts", "reset_path", "remove_contact", "set_name", "set_time",
                 "set_radio", "set_tuning", "set_path_hash_mode", "reboot"}
        listed = set()
        for firmware in ("meshcore", "meshtastic"):
            for entry in bridge.catalog(firmware):
                listed.add(entry["id"])
                with self.subTest(firmware=firmware, command=entry["id"]):
                    self.assertTrue(entry["id"] in bridge.LABELS or entry["id"] in plain)
        self.assertLessEqual(plain, listed, "A plain name is listed for a command the catalog no longer has")


class LibraryExitTest(unittest.TestCase):
    def setUp(self):
        bridge.locks.clear()

    def test_library_exit_in_a_command_fails_only_that_request(self):
        radio = bridge.MeshtasticRadio.__new__(bridge.MeshtasticRadio)
        radio.run = mock.Mock(side_effect=SystemExit(1))  # The library calls sys.exit() on some bad values.

        async def connected(key):
            return radio

        with mock.patch.object(bridge, "connect", connected), mock.patch.object(bridge, "dashboard", None), \
                self.assertRaises(RuntimeError):
            asyncio.run(bridge.execute(("meshtastic", "usb", "/dev/ttyACM0"), "get_bat", {}))



class BluetoothRetryHarness(unittest.TestCase):
    """Fake Meshtastic radios on a radio loop of their own, as in SlowConnectTest, with connection retries."""

    RADIO = "meshtastic:ble:A59352A5-5136-A15A-2293-D8FD6529DB2F"
    KEY = bridge.profile(RADIO)

    def setUp(self):
        self.release = threading.Event()  # Clear it to hold the fake radio while it connects.
        self.release.set()
        self.failure = None
        self.started, self.opened = [], []
        self.missing_ports = set()
        test = self

        class FakeRadio:
            def __init__(self, transport, address, on_message=None, *, messages=None, on_packet=None):
                test.started.append((transport, address))
                if not test.release.wait(5):
                    raise TimeoutError("The test never let the radio connect.")
                if test.failure:
                    raise test.failure
                self.closed = False
                self.messages = messages
                test.opened.append(self)

            @property
            def is_connected(self):
                return not self.closed

            def close(self):
                self.closed = True

            def run(self, action, **args):
                return {"event": "battery_info", "data": {"radio": test.opened.index(self)}}

        self.loop = asyncio.new_event_loop()
        runner = threading.Thread(target=self.loop.run_forever, daemon=True)
        runner.start()
        self.log = io.StringIO()
        self.folder = tempfile.TemporaryDirectory()
        updates = UpdateManager(Path(self.folder.name), None, None, None, None)
        for name, value in (("loop", self.loop), ("MeshtasticRadio", FakeRadio), ("REQUEST_TIMEOUT", 5),
                            ("dashboard", None), ("stopping", False), ("updates", updates),
                            ("CONNECTION_CHECK_INTERVAL", 0.05), ("missing_usb_ports", self.missing_ports.intersection)):
            patcher = mock.patch.object(bridge, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch("sys.stderr", self.log)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.clear()
        self.watcher = None
        self.addCleanup(self.stop, runner)

    def clear(self):
        for state in (bridge.radios, bridge.locks, bridge.connecting, bridge.unwanted, bridge.disconnecting,
                      bridge.connection_targets, bridge.paused_endpoints, bridge.meshtastic_inboxes):
            state.clear()

    def stop(self, runner):
        self.release.set()
        if self.watcher is not None:
            self.watcher.cancel()
            self.wait_until(self.watcher.done)
            asyncio.run_coroutine_threadsafe(asyncio.sleep(0.05), self.loop).result(1)
        self.wait_until(lambda: not (bridge.connecting or bridge.disconnecting or bridge.pending_closes
                                    or bridge.connection_log_tasks))
        self.loop.call_soon_threadsafe(self.loop.stop)
        runner.join(2)
        self.loop.close()
        self.clear()
        self.folder.cleanup()

    def wait_until(self, condition, seconds=5):
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() > deadline:
                self.fail("Timed out waiting for the bridge")
            time.sleep(0.01)

    def request(self, action="get_bat", radio=None, **extra):
        replies = []
        handler = bridge.Handler.__new__(bridge.Handler)
        handler.path = "/api/action"
        handler.reply = lambda data, status=200: replies.append((status, data))
        handler.apply_request({"action": action, "radio": radio or self.RADIO, "args": {}, "confirm": True, **extra})
        return replies[0]

    def watch(self):
        self.watcher = asyncio.run_coroutine_threadsafe(bridge.watch_connections(), self.loop)

    def drop(self):
        """The radio drops the Bluetooth link by itself."""
        self.opened[-1].closed = True


class PauseTest(BluetoothRetryHarness):
    def test_disconnect_pauses_bluetooth_until_connect(self):
        self.assertEqual(self.request()[0], 200)
        self.assertIn(self.KEY[1:], bridge.connection_targets)
        self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
        self.assertTrue(self.opened[0].closed)
        self.assertEqual(bridge.radio_status(self.KEY),
                         {"connected": False, "reconnecting": False, "manual_disconnect": True})
        self.assertEqual(self.request(), (400, {"error": bridge.CONNECTION_PAUSED}))
        self.assertEqual(self.request("overview", background=True), (200, {"skipped": True}))
        self.assertEqual(self.request("overview", resume=True, background=True), (200, {"skipped": True}))
        self.assertEqual(len(self.started), 1)
        status, _ = self.request("overview", resume=True)  # Connect
        self.assertEqual(status, 200)
        self.assertEqual(len(self.started), 2)
        self.assertEqual(bridge.radio_status(self.KEY),
                         {"connected": True, "reconnecting": False, "manual_disconnect": False})

    def test_request_while_paused_is_refused_at_once(self):
        # Disconnect during a slow retry: the declined connection still holds the radio's turn while it opens.
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.release.clear()
        self.watch()
        self.wait_until(lambda: len(self.started) == 2)
        self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
        started = time.monotonic()
        self.assertEqual(self.request(), (400, {"error": bridge.CONNECTION_PAUSED}))
        self.assertLess(time.monotonic() - started, 1, "A paused radio's request waited for the declined connection")
        self.release.set()

    def test_request_sent_right_after_connect_is_not_refused(self):
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
        # Connect waits its turn for the radio, here behind another request, and a read follows it.
        lock = bridge.locks.setdefault(self.KEY[1:], asyncio.Lock())
        asyncio.run_coroutine_threadsafe(lock.acquire(), self.loop).result(1)
        replies = {}
        connecting = threading.Thread(target=lambda: replies.update(connect=self.request("overview", resume=True)))
        connecting.start()
        self.wait_until(lambda: len(lock._waiters or ()) == 1)
        reading = threading.Thread(target=lambda: replies.update(read=self.request()))
        reading.start()
        self.wait_until(lambda: len(lock._waiters or ()) == 2 or "read" in replies)
        self.loop.call_soon_threadsafe(lock.release)
        connecting.join(5)
        reading.join(5)
        self.assertEqual(replies["connect"][0], 200)
        self.assertEqual(replies["read"], (200, {"event": "battery_info", "data": {"radio": 1}}))
        self.assertEqual(len(self.started), 2)

    def test_usb_disconnect_pauses_until_connect(self):
        usb = "meshtastic:usb:/dev/ttyACM0"
        self.assertEqual(self.request(radio=usb)[0], 200)
        self.assertEqual(self.request("disconnect", radio=usb), (200, {"connected": False}))
        self.assertTrue(self.opened[0].closed)
        self.assertIn(bridge.profile(usb)[1:], bridge.paused_endpoints)
        self.assertNotIn(bridge.profile(usb)[1:], bridge.connection_targets)
        self.assertEqual(self.request(radio=usb), (400, {"error": bridge.CONNECTION_PAUSED}))
        self.assertEqual(self.request("overview", radio=usb, background=True), (200, {"skipped": True}))
        self.assertEqual(len(self.started), 1)
        self.assertEqual(self.request("overview", radio=usb, resume=True)[0], 200)
        self.assertEqual(self.request(radio=usb)[0], 200)
        self.assertEqual(len(self.started), 2)

    def test_disconnect_behind_a_long_request_still_closes_the_radio(self):
        self.assertEqual(self.request()[0], 200)
        # A channel library scan from another tab holds the radio's turn for longer than a request waits.
        lock = bridge.locks[self.KEY[1:]]
        asyncio.run_coroutine_threadsafe(lock.acquire(), self.loop).result(1)
        bridge.REQUEST_TIMEOUT = 0.3
        status, reply = self.request("disconnect")
        self.assertEqual(status, 504)
        self.assertIn("disconnects as soon as that finishes", reply["error"])
        self.loop.call_soon_threadsafe(lock.release)  # The scan finishes.
        self.wait_until(lambda: self.opened[0].closed and self.KEY not in bridge.radios)
        self.assertEqual(bridge.radio_status(self.KEY),
                         {"connected": False, "reconnecting": False, "manual_disconnect": True})

    def test_disconnect_closes_either_firmware_profile_on_the_address(self):
        self.assertEqual(self.request()[0], 200)
        other = "meshcore:ble:A59352A5-5136-A15A-2293-D8FD6529DB2F"
        self.assertEqual(self.request("disconnect", radio=other), (200, {"connected": False}))
        self.assertTrue(self.opened[0].closed)
        self.assertEqual(bridge.radios, {})


class RemoveRadioTest(BluetoothRetryHarness):
    def test_removal_closes_the_named_profile_and_stops_its_bluetooth_retry(self):
        store = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")
        store.set_profile(self.RADIO, "Old Bluetooth")
        other = "meshtastic:usb:COM12"
        store.set_profile(other, "USB")
        with mock.patch.object(bridge, "dashboard", store):
            self.assertEqual(self.request()[0], 200)
            self.assertEqual(self.request(radio=other)[0], 200)
            self.watch()
            removed = asyncio.run_coroutine_threadsafe(bridge.remove_radio_profile(self.KEY), self.loop).result(2)
            self.assertEqual(removed["profiles"], {other: "USB"})
            self.assertTrue(self.opened[0].closed)
            self.assertFalse(self.opened[1].closed)
            self.assertNotIn(self.KEY[1:], bridge.connection_targets)
            self.assertEqual(self.request("overview", background=True), (200, {"skipped": True}))
            self.assertEqual(len(self.started), 2)
            store.set_profile(self.RADIO, "Bluetooth again")
            self.assertEqual(self.request()[0], 200)
            self.assertEqual(len(self.started), 3)

    def test_removing_an_old_profile_preserves_the_current_firmware_on_its_address(self):
        store = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")
        retired = ("meshcore", *self.KEY[1:])
        store.set_profile(":".join(retired), "Old firmware")
        store.set_profile(self.RADIO, "Current firmware")
        with mock.patch.object(bridge, "dashboard", store):
            self.assertEqual(self.request()[0], 200)
            snapshot = asyncio.run_coroutine_threadsafe(bridge.remove_radio_profile(retired), self.loop).result(2)
            self.assertEqual(snapshot["profiles"], {self.RADIO: "Current firmware"})
            self.assertEqual(bridge.connection_targets[self.KEY[1:]].key, self.KEY)
            self.assertFalse(self.opened[0].closed)

    def update(self, **request):
        """Change the shared dashboard data the way the page does."""
        replies = []
        handler = bridge.Handler.__new__(bridge.Handler)
        handler.path = "/api/dashboard-state"
        handler.reply = lambda data, status=200: replies.append((status, data))
        handler.apply_request(request)
        return replies[0]

    def hold_radio(self):
        """Hold the radio with a long request, such as a channel library scan. Set the returned event to end it."""
        free, held = threading.Event(), threading.Event()

        async def long_request():
            async with bridge.locks.setdefault(self.KEY[1:], asyncio.Lock()):
                held.set()
                while not free.is_set():
                    await asyncio.sleep(0.01)

        holding = asyncio.run_coroutine_threadsafe(long_request(), self.loop)
        self.assertTrue(held.wait(2))
        self.addCleanup(lambda: (free.set(), holding.result(2)))
        return free

    def test_a_radio_added_again_while_its_removal_waits_is_kept(self):
        store = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")
        store.set_profile(self.RADIO, "Desk")
        with mock.patch.object(bridge, "dashboard", store):
            self.assertEqual(self.request()[0], 200)
            free = self.hold_radio()
            bridge.REQUEST_TIMEOUT = 0.3
            status, reply = self.update(op="remove_profile", id=self.RADIO, confirm=True)
            self.assertEqual((status, reply["error"]),
                             (504, "The radio is busy. Removal will finish when it becomes available."))
            # The profile leaves the shared list at once, so the page and other browsers can add it again.
            self.assertEqual(store.snapshot()["profiles"], {})
            self.assertEqual(self.update(op="profile", id=self.RADIO, label="Desk again")[0], 200)

            async def after_the_removal():
                async with bridge.locks[self.KEY[1:]]:
                    pass

            turn = asyncio.run_coroutine_threadsafe(after_the_removal(), self.loop)
            free.set()
            turn.result(2)
            self.assertEqual(store.snapshot()["profiles"], {self.RADIO: "Desk again"})
            self.assertFalse(store.is_profile_removed(self.RADIO))
            self.assertFalse(self.opened[0].closed)
            self.assertEqual(bridge.connection_targets[self.KEY[1:]].key, self.KEY)
            bridge.REQUEST_TIMEOUT = 5
            self.assertEqual(self.request()[0], 200)
            self.assertEqual(len(self.started), 1)

    def test_a_removal_overtaken_by_adding_the_radio_again_says_so(self):
        store = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")
        store.set_profile(self.RADIO, "Desk")
        with mock.patch.object(bridge, "dashboard", store):
            self.assertEqual(self.request()[0], 200)
            free = self.hold_radio()
            removal = []
            remover = threading.Thread(
                target=lambda: removal.append(self.update(op="remove_profile", id=self.RADIO, confirm=True)))
            remover.start()
            self.wait_until(lambda: store.is_profile_removed(self.RADIO))
            self.assertEqual(self.update(op="profile", id=self.RADIO, label="Desk")[0], 200)  # Another browser
            free.set()
            remover.join(5)
            self.assertEqual(removal, [(400, {"error": "This radio was added again while it was being removed."})])
            self.assertEqual(store.snapshot()["profiles"], {self.RADIO: "Desk"})
            self.assertFalse(self.opened[0].closed)
            # A profile that was never saved has nothing to remove, so that isn't reported as added again.
            unsaved = ":".join(("meshcore", *self.KEY[1:]))
            self.assertEqual(self.update(op="remove_profile", id=unsaved, confirm=True)[0], 200)
            self.assertFalse(self.opened[0].closed)

    def test_two_removals_waiting_together_record_one_removal(self):
        # Two browsers press Remove at almost the same time while a long request holds the radio.
        store = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")
        store.set_profile(self.RADIO, "Desk")
        with mock.patch.object(bridge, "dashboard", store):
            self.assertEqual(self.request()[0], 200)
            free = self.hold_radio()
            # Each removal may look at the saved list before the other one writes to it.
            is_removed, update, reads, both_read = store.is_profile_removed, store.update_with_db, [], threading.Event()

            def read(radio):
                reads.append(radio)
                if len(reads) >= 2:
                    both_read.set()
                return is_removed(radio)

            def write(edit):
                both_read.wait(0.5)
                return update(edit)

            async def remove_twice():
                return await asyncio.gather(bridge.remove_radio_profile(self.KEY), bridge.remove_radio_profile(self.KEY))

            with mock.patch.object(store, "is_profile_removed", read), mock.patch.object(store, "update_with_db", write):
                removals = asyncio.run_coroutine_threadsafe(remove_twice(), self.loop)
                self.wait_until(lambda: is_removed(self.RADIO) and len(reads) >= 2)
                free.set()
                snapshots = removals.result(5)
            self.assertEqual([snapshot["profiles"] for snapshot in snapshots], [{}, {}])
            self.assertTrue(self.opened[0].closed)
            self.wait_until(lambda: not bridge.connection_log_tasks)
            events = [entry["event"] for entry in store.connection_history(self.RADIO)]
            self.assertEqual(events.count("removed"), 1, events)


class RetryTest(BluetoothRetryHarness):
    """Dropped Bluetooth links reconnect through connect(), the one place connections start."""

    def test_dropped_radio_reconnects_through_connect(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.assertTrue(bridge.radio_status(self.KEY)["reconnecting"])
        self.assertEqual(self.request("overview", background=True), (200, {"skipped": True}))
        self.watch()
        self.wait_until(lambda: len(self.opened) == 2 and bridge.connected(self.KEY))
        self.assertTrue(self.opened[0].closed)
        self.assertIs(bridge.radios[self.KEY], self.opened[1])
        self.assertFalse(bridge.radio_status(self.KEY)["reconnecting"])
        self.assertEqual(bridge.updates.operations, 0)

    def test_retry_waits_for_a_connection_still_opening(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.release.clear()
        bridge.REQUEST_TIMEOUT = 0.2
        self.assertEqual(self.request()[0], 504)  # A request left a connection opening, and released the lock.
        self.watch()
        time.sleep(0.4)  # Several watcher rounds.
        self.assertEqual(len(self.started), 2, "A retry must not overlap a connection still opening")
        self.release.set()
        self.wait_until(lambda: bridge.connected(self.KEY))
        time.sleep(0.2)
        self.assertEqual(len(self.started), 2)

    def test_disconnect_during_a_retry_answers_at_once_and_stops_retrying(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.release.clear()
        self.watch()
        self.wait_until(lambda: len(self.started) == 2)  # The retry is connecting.
        bridge.REQUEST_TIMEOUT = 1
        started = time.monotonic()
        self.assertEqual(self.request("disconnect"), (200, {"connected": False}))
        self.assertLess(time.monotonic() - started, 0.5, "Disconnect waits for the retry")
        self.release.set()
        self.wait_until(lambda: len(self.opened) == 2 and self.opened[1].closed)
        self.wait_until(lambda: not bridge.connecting)
        time.sleep(0.3)
        self.assertEqual(len(self.started), 2)
        self.assertEqual(bridge.radios, {})
        self.assertNotIn(self.KEY[1:], bridge.connection_targets)
        self.assertNotIn("Could not connect", self.log.getvalue())

    def test_exit_stops_retries_and_closes_one_connecting(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.release.clear()
        self.watch()
        self.wait_until(lambda: len(self.started) == 2)
        closing = asyncio.run_coroutine_threadsafe(bridge.disconnect_radios(), self.loop)
        with self.assertRaises(TimeoutError):
            closing.result(0.2)
        closing.cancel()
        self.release.set()
        self.wait_until(lambda: len(self.opened) == 2 and self.opened[1].closed)
        self.wait_until(lambda: self.watcher.done())
        time.sleep(0.2)
        self.assertEqual(len(self.started), 2)
        self.assertEqual(bridge.radios, {})

    def test_retry_holds_no_update_operation_and_waits_for_a_restart(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.release.clear()
        self.watch()
        self.wait_until(lambda: len(self.started) == 2)
        self.assertEqual(bridge.updates.operations, 0, "An update must not wait for a retry")
        self.release.set()
        self.wait_until(lambda: bridge.connected(self.KEY))
        bridge.updates.phase = "restarting"
        self.drop()
        time.sleep(0.3)
        self.assertEqual(len(self.started), 2, "No retry starts while an update restarts the dashboard")

    def test_failed_retries_back_off_and_say_why_once(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.failure = RuntimeError("The Meshtastic radio isn't advertising over Bluetooth.")
        with mock.patch.object(bridge, "record_connection_event") as record:
            self.watch()
            target = bridge.connection_targets[self.KEY[1:]]
            self.wait_until(lambda: target.failures == 1)
            time.sleep(0.5)
            self.assertEqual(len(self.started), 2, "The next retry waits 4 seconds")
            target.retry_at = 0  # Don't wait for it.
            self.wait_until(lambda: target.failures == 2)
            self.assertEqual([call.args[1] for call in record.call_args_list], ["lost", "failed"])
        self.assertEqual(self.log.getvalue().count("Could not connect"), 1, "A radio out of range fills the log")

    def test_failed_retries_back_off_up_to_a_minute(self):
        # A radio out of range isn't scanned for nonstop, and one switched off overnight is still found within a
        # minute of coming back.
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.failure = RuntimeError("The Meshtastic radio isn't advertising over Bluetooth.")
        endpoint = self.KEY[1:]
        target = bridge.connection_targets[endpoint]
        delays = []
        with mock.patch.object(bridge, "monotonic", lambda: 1000.0):
            for _ in range(7):
                asyncio.run_coroutine_threadsafe(bridge.retry_connection(endpoint, target), self.loop).result(5)
                delays.append(target.retry_at - 1000.0)
        self.assertEqual(delays, [4, 8, 16, 32, 60, 60, 60])

    def test_radio_that_reconnects_starts_its_backoff_again(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        reason = "The Meshtastic radio isn't advertising over Bluetooth."
        self.failure = RuntimeError(reason)
        self.watch()
        target = bridge.connection_targets[self.KEY[1:]]
        self.wait_until(lambda: target.failures == 1)
        self.failure = None  # Back in range.
        self.loop.call_soon_threadsafe(setattr, target, "retry_at", 0)
        self.wait_until(lambda: bridge.connected(self.KEY))
        time.sleep(0.3)  # Several watcher rounds while it stays connected.
        self.failure = RuntimeError(reason)
        self.drop()  # Out of range again.
        self.wait_until(lambda: len(self.started) == 4 and target.task.done())
        self.assertLessEqual(target.retry_at - time.monotonic(), 4, "The next retry waits as after a first failure")
        self.assertEqual(self.log.getvalue().count("Could not connect"), 2,
                         "Say why the first retry after a reconnect failed")

    def test_slow_failing_retry_is_not_queued_again_meanwhile(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.release.clear()
        self.failure = RuntimeError("The Meshtastic radio isn't advertising over Bluetooth.")
        self.watch()
        target = bridge.connection_targets[self.KEY[1:]]
        self.wait_until(lambda: len(self.started) == 2)  # The retry is connecting, slowly.
        time.sleep(0.3)  # Several watcher rounds.
        self.release.set()
        self.wait_until(lambda: target.failures >= 1)
        time.sleep(0.5)
        self.assertEqual(len(self.started), 2, "Retries queued meanwhile ran one after another, ignoring the backoff")

    def test_failed_retries_say_why_again_when_the_reason_changes(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        reasons = ["The Meshtastic radio isn't advertising over Bluetooth.",
                   "The Meshtastic radio connected over Bluetooth but didn't send its settings."]
        self.failure = RuntimeError(reasons[0])
        self.watch()
        target = bridge.connection_targets[self.KEY[1:]]
        self.wait_until(lambda: target.failures == 1)
        self.failure = RuntimeError(reasons[1])  # Back in range, but failing differently.
        for failures in (2, 3):
            # Don't wait for the backoff. Clear it on the radio loop, so the failed retry has set it already.
            self.loop.call_soon_threadsafe(setattr, target, "retry_at", 0)
            self.wait_until(lambda n=failures: target.failures == n)
        logged = [line.split(": ", 1)[1] for line in self.log.getvalue().splitlines()
                  if line.startswith("Could not connect")]
        self.assertEqual(logged, reasons, "Say why again when the reason changes, and only then")

    def test_connection_cut_off_during_setup_fails_plainly_and_backs_off(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        # The library's setup can end with a cancellation from its Bluetooth loop.
        self.failure = concurrent.futures.CancelledError()
        self.watch()
        target = bridge.connection_targets[self.KEY[1:]]
        self.wait_until(lambda: target.failures == 1)
        time.sleep(0.3)
        self.assertEqual(len(self.started), 2, "The next retry waits 4 seconds")
        logged = [line for line in self.log.getvalue().splitlines() if line.startswith("Could not connect")]
        self.assertEqual(len(logged), 1, logged)
        self.assertIn("closed during setup", logged[0])
        status, reply = self.request()
        self.assertEqual(status, 400)
        self.assertIn("closed during setup. Check that the radio is on and in Bluetooth range", reply["error"])

    def test_retry_whose_connection_ends_cancelled_still_backs_off(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        attempts = []

        async def ends_cancelled(key):
            attempts.append(key)
            raise asyncio.CancelledError()  # Nothing cancelled the retry itself.

        with mock.patch.object(bridge, "open_meshtastic", ends_cancelled):
            self.watch()
            target = bridge.connection_targets[self.KEY[1:]]
            self.wait_until(lambda: target.failures == 1)
            time.sleep(0.3)
        self.assertEqual(len(attempts), 1, "The next retry waits 4 seconds")

    def test_request_whose_connection_fails_after_a_failed_retry_says_why(self):
        self.assertEqual(self.request()[0], 200)
        self.drop()
        self.failure = RuntimeError("The Meshtastic radio isn't advertising over Bluetooth.")
        self.watch()
        target = bridge.connection_targets[self.KEY[1:]]
        self.wait_until(lambda: target.failures == 1)  # The next retry waits 4 seconds.
        # A request's connection outlives the request, then fails for another reason.
        self.release.clear()
        self.failure = RuntimeError("The Meshtastic radio connected over Bluetooth but didn't send its settings.")
        bridge.REQUEST_TIMEOUT = 0.2
        self.assertEqual(self.request()[0], 504)
        self.release.set()
        self.wait_until(lambda: not bridge.connecting)
        logged = [line for line in self.log.getvalue().splitlines() if line.startswith("Could not connect")]
        self.assertEqual(len(logged), 2, logged)
        self.assertIn("didn't send its settings", logged[1])

    def test_other_profile_takes_the_address_over(self):
        self.assertEqual(self.request()[0], 200)
        other = "meshcore:ble:A59352A5-5136-A15A-2293-D8FD6529DB2F"
        meshcore = SimpleNamespace(is_connected=True, set_keep_channel_secrets=lambda keep: None,
                                   disconnect=mock.AsyncMock(),
                                   commands=SimpleNamespace(get_bat=mock.AsyncMock(return_value={"level": 1})))

        async def open_ble(address):
            return meshcore

        with mock.patch.object(bridge, "connect_meshcore_ble", open_ble):
            self.assertEqual(self.request(radio=other), (200, {"level": 1}))
        self.assertTrue(self.opened[0].closed)
        self.assertEqual(bridge.connection_targets[self.KEY[1:]].key, bridge.profile(other))
        self.assertEqual(self.request("overview", background=True), (200, {"skipped": True}))


class UsbRetryTest(BluetoothRetryHarness):
    RADIO = "meshtastic:usb:COM12"
    KEY = bridge.profile(RADIO)

    def test_unplugged_port_is_detected_and_reconnects_when_it_returns(self):
        bluetooth = BluetoothRetryHarness.RADIO
        with mock.patch.object(bridge, "record_connection_event") as record:
            self.assertEqual(self.request()[0], 200)
            self.assertEqual(self.request(radio=bluetooth)[0], 200)
            old_radio = self.opened[0]
            self.missing_ports.add("COM12")
            self.watch()

            self.wait_until(lambda: bridge.radio_status(self.KEY)["reconnecting"])
            self.assertTrue(old_radio.is_connected, "The SDK may still believe its port is open")
            self.assertFalse(bridge.connected(self.KEY))
            self.assertEqual(self.request("overview", background=True), (200, {"skipped": True}))
            self.assertEqual(self.request(radio=bluetooth), (200, {"event": "battery_info", "data": {"radio": 1}}))
            self.assertEqual(self.started.count(("usb", "COM12")), 1, "Do not reopen an absent port")

            self.missing_ports.remove("COM12")
            self.wait_until(lambda: bridge.connected(self.KEY))
            self.assertTrue(old_radio.closed)
            self.assertEqual(len(self.opened), 3)
            self.assertEqual([call.args[1] for call in record.call_args_list if call.args[0] == self.KEY],
                             ["connected", "lost", "reconnected"])

    def test_never_connected_usb_radio_does_not_keep_retrying(self):
        self.failure = OSError("The port is busy.")
        self.assertEqual(self.request()[0], 400)
        self.watch()
        time.sleep(0.2)
        self.assertEqual(self.started, [("usb", "COM12")])
        self.assertFalse(bridge.radio_status(self.KEY)["reconnecting"])


class UsbPortPresenceTest(unittest.TestCase):
    def test_windows_checks_saved_com_port_without_opening_it(self):
        with mock.patch.object(bridge.sys, "platform", "win32"), \
                mock.patch.object(bridge.list_ports, "comports", return_value=[SimpleNamespace(device="COM12")]):
            self.assertEqual(bridge.missing_usb_ports(["com12", "COM5"]), {"COM5"})

    def test_unix_checks_saved_device_paths_including_symlinks(self):
        by_id = "/dev/serial/by-id/usb-radio"
        with mock.patch.object(bridge.sys, "platform", "linux"), \
                mock.patch.object(bridge.os.path, "exists", side_effect=lambda path: path == by_id):
            self.assertEqual(bridge.missing_usb_ports([by_id, "/dev/ttyACM0"]), {"/dev/ttyACM0"})


class RunServerTest(unittest.TestCase):
    def test_dashboard_watches_radio_links_while_it_serves(self):
        loop = asyncio.new_event_loop()
        watched_on = []
        watching = threading.Event()

        async def watch():
            watched_on.append(asyncio.get_running_loop())
            watching.set()

        class Server:
            """Serves until Ctrl+C, without opening a port."""

            def __init__(self, address, handler):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *error):
                return False

            def serve_forever(self):
                watching.wait(2)
                raise KeyboardInterrupt

            def shutdown(self):
                pass

        def stop_loop():
            loop.call_soon_threadsafe(loop.stop)
            deadline = time.monotonic() + 2
            while loop.is_running() and time.monotonic() < deadline:
                time.sleep(0.01)
            loop.close()

        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.addCleanup(stop_loop)
        # No sign-in addresses, so the access key isn't printed.
        with mock.patch.multiple(bridge, DashboardServer=Server, watch_connections=watch, loop=loop,
                                 DATA_DIR=Path(folder.name), SIGN_IN_URLS=(), signal=mock.Mock(), stopping=False,
                                 dashboard=None, updates=None, token=None, radios={}, connecting={}, unwanted=set()), \
                mock.patch.dict(os.environ):
            os.environ.pop("MESH_DASHBOARD_UPDATE_REQUEST", None)
            os.environ.pop("MESH_DASHBOARD_UPDATE_ACTIVATION", None)
            self.assertEqual(bridge.run_server(), 0)
        self.assertEqual(watched_on, [loop], "Dropped Bluetooth links would never reconnect")


class InboxTest(unittest.TestCase):
    """Meshtastic texts are saved once, on arrival, and the radio's inbox outlives a reconnect."""

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        patcher = mock.patch.object(bridge, "dashboard", DashboardStore(Path(self.folder.name) / "d.sqlite3"))
        patcher.start()
        self.addCleanup(patcher.stop)
        bridge.locks.clear()

    def interface(self, local=0x1234):
        return SimpleNamespace(myInfo=SimpleNamespace(my_node_num=local) if local else None, localNode=None,
                               getMyNodeInfo=lambda: {}, nodes={"!0000abcd": {"user": {"longName": "Hilltop"}}})

    def radio(self, interface, messages, on_message=None):
        device = meshtastic_radio.MeshtasticRadio.__new__(meshtastic_radio.MeshtasticRadio)
        device.messages, device.on_message, device.interface = messages, on_message, interface
        return device

    def packet(self, text="hi"):
        return {"from": 0xABCD, "fromId": "!0000abcd", "to": 0x1234, "rxTime": 1700000000, "decoded": {"text": text}}

    def saved_count(self, radio_id):
        return len(bridge.dashboard.snapshot()["inboxes"].get(radio_id, {}).get("messages", []))

    def test_queued_text_survives_a_reconnect_and_is_saved_once(self):
        key = ("meshtastic", "ble", "AA:BB:CC:DD:EE:FF")
        radio_id = ":".join(key)
        inbox = Queue()
        old = self.radio(self.interface(), inbox, bridge.journal_received(radio_id))
        old.receive(self.packet(), old.interface)
        self.assertEqual(self.saved_count(radio_id), 1)
        new = self.radio(self.interface(), inbox, bridge.journal_received(radio_id))
        # A late text from the old link reaches both radios' listeners. Only the old one takes it.
        late = self.packet("late")
        old.receive(late, old.interface)
        new.receive(late, old.interface)
        self.assertEqual(self.saved_count(radio_id), 2)

        async def connected(k):
            return new

        with mock.patch.object(bridge, "connect", connected):
            first = asyncio.run(bridge.execute(key, "get_msg", {}))
            second = asyncio.run(bridge.execute(key, "get_msg", {}))
            third = asyncio.run(bridge.execute(key, "get_msg", {}))
        self.assertEqual([first["data"]["text"], second["data"]["text"], third["event"]],
                         ["hi", "late", "no_more_messages"])
        self.assertEqual(self.saved_count(radio_id), 2)

    def test_text_before_the_node_id_is_saved_once_when_read(self):
        key = ("meshtastic", "ble", "AA:BB:CC:DD:EE:FF")
        radio_id = ":".join(key)
        interface = self.interface(local=None)
        device = self.radio(interface, Queue(), bridge.journal_received(radio_id))
        device.receive(self.packet(), interface)
        self.assertEqual(self.saved_count(radio_id), 0)
        interface.myInfo = SimpleNamespace(my_node_num=0x1234)

        async def connected(k):
            return device

        with mock.patch.object(bridge, "connect", connected):
            message = asyncio.run(bridge.execute(key, "get_msg", {}))
        self.assertIn("saved_message", message)
        self.assertEqual(self.saved_count(radio_id), 1)

    def test_each_meshtastic_radio_keeps_one_inbox(self):
        made = []

        class Radio:
            def __init__(self, transport, address, on_message=None, *, messages=None, on_packet=None):
                made.append(messages)

        with mock.patch.object(bridge, "MeshtasticRadio", Radio), mock.patch.dict(bridge.meshtastic_inboxes, clear=True):
            for key in (("meshtastic", "ble", "AA:BB:CC:DD:EE:FF"), ("meshtastic", "usb", "/dev/ttyACM0"),
                        ("meshtastic", "ble", "AA:BB:CC:DD:EE:FF")):
                asyncio.run(bridge.open_meshtastic(key))
        self.assertIs(made[0], made[2])
        self.assertIsNot(made[0], made[1])


class NodeMapTest(unittest.TestCase):
    MESHCORE = ("meshcore", "usb", "COM4")
    MESHTASTIC = ("meshtastic", "usb", "/dev/ttyACM0")

    def setUp(self):
        bridge.locks.clear()
        self.enterContext(mock.patch.dict(bridge.contact_rosters, clear=True))
        self.enterContext(mock.patch.dict(bridge.direct_trace_routes, clear=True))
        self.saved = mock.patch.object(bridge, "dashboard", mock.Mock(is_profile_removed=mock.Mock(return_value=False)))
        self.saved.start()
        self.addCleanup(self.saved.stop)

    def read(self, key, device):
        async def connect(requested, **options):
            self.assertEqual(requested, key)
            return device

        with mock.patch.object(bridge, "connect", connect):
            result = asyncio.run(bridge.execute(key, "node_map", {}, background=True))
        bridge.dashboard.record_radio_result.assert_not_called()  # A map read is not saved to the history.
        return result

    def test_map_point_keeps_only_real_places(self):
        self.assertEqual(bridge.map_point(45.5, -122.6), {"lat": 45.5, "lon": -122.6})
        self.assertEqual(bridge.map_point(0, 10), {"lat": 0.0, "lon": 10.0})
        self.assertEqual(bridge.map_point(-90, 180), {"lat": -90.0, "lon": 180.0})
        for lat, lon in ((0, 0), (0.0, 0.0), (None, None), (45.5, None), ("45.5", "-122.6"), (True, 10),
                         (float("nan"), 10), (10, float("inf")), (90.1, 0), (-91, 0), (0, 180.5), (0, -181)):
            with self.subTest(lat=lat, lon=lon):
                self.assertIsNone(bridge.map_point(lat, lon))

    def test_meshtastic_place_reports_how_far_off_a_blurred_location_can_be(self):
        place = bridge.meshtastic_place({"latitude": 45.5, "longitude": -122.6, "precisionBits": 13})
        self.assertEqual(place, {"lat": 45.5, "lon": -122.6, "accuracy_m": 2918})
        self.assertEqual(bridge.meshtastic_place({"latitudeI": 455000000, "longitudeI": -1226000000}),
                         {"lat": 45.5, "lon": -122.6, "accuracy_m": None})
        for bits in (32, 0, None, "13", 33):
            with self.subTest(bits=bits):
                place = bridge.meshtastic_place({"latitude": 45.5, "longitude": -122.6, "precisionBits": bits})
                self.assertIsNone(place["accuracy_m"])
        for position in (None, {}, [], {"latitude": 0, "longitude": 0}, {"latitudeI": 1.5, "longitudeI": 2}):
            with self.subTest(position=position):
                self.assertIsNone(bridge.meshtastic_place(position))

    def test_meshtastic_place_recognises_blurring_in_the_saved_node_list(self):
        # The radio's saved node list leaves precisionBits out. The firmware puts a blurred point at its square's centre.
        def blur(value, bits):
            return (value & (-1 << (32 - bits))) + (1 << (31 - bits))

        def position(lat_i, lon_i, **extra):
            return {"latitudeI": lat_i, "longitudeI": lon_i, "latitude": lat_i * 1e-7, "longitude": lon_i * 1e-7, **extra}

        self.assertEqual(bridge.meshtastic_place(position(455344128, -1226571776))["accuracy_m"], 2918)
        for lat_i, lon_i in ((455344127, -1226571777), (-338688197, 1512093000)):
            for bits in range(10, 20):
                with self.subTest(bits=bits, lat_i=lat_i):
                    place = bridge.meshtastic_place(position(blur(lat_i, bits), blur(lon_i, bits)))
                    self.assertEqual(place["accuracy_m"], round(2 ** (32 - bits) * 1e-7 * 111320 / 2))
            with self.subTest(exact=lat_i):
                self.assertIsNone(bridge.meshtastic_place(position(lat_i, lon_i))["accuracy_m"])
        # Both coordinates must sit at a square's centre, and a round number is not a centre.
        for lat_i, lon_i in ((blur(455344127, 13), -1226571777), (455344127, blur(-1226571777, 13)),
                             (3 << 27, -(1 << 30)), (3 << 27, blur(-1226571777, 13))):
            with self.subTest(lat_i=lat_i, lon_i=lon_i):
                self.assertIsNone(bridge.meshtastic_place(position(lat_i, lon_i))["accuracy_m"])
        # A reported precisionBits wins: 32 means exact, even when the coordinates happen to look blurred.
        exact = position(blur(455344127, 13), blur(-1226571777, 13), precisionBits=32)
        self.assertIsNone(bridge.meshtastic_place(exact)["accuracy_m"])

    def test_meshcore_map_reads_only_the_profile_and_saved_contacts(self):
        calls = []
        contacts = {
            "aa" * 32: {"public_key": "aa" * 32, "type": 2, "adv_name": "Hilltop", "adv_lat": 45.51, "adv_lon": -122.68,
                        "out_path_len": -1, "lastmod": 0, "last_advert": 1700000000, "adv_name_raw": "48"},
            "bb" * 32: {"public_key": "bb" * 32, "type": 1, "adv_name": "", "adv_lat": 45.4, "adv_lon": -122.5,
                        "out_path_len": 2, "lastmod": 1700000500, "last_advert": 1700000000},
            "cc" * 32: {"public_key": "cc" * 32, "type": 1, "adv_name": "Nowhere", "adv_lat": 0.0, "adv_lon": 0.0},
        }

        class Commands:
            # Only these two reads exist here, so any other command, such as one that transmits, would fail.
            async def send_appstart(self):
                calls.append("send_appstart")
                return Event(EventType.SELF_INFO, {"name": "Desk", "adv_lat": 45.52, "adv_lon": -122.67,
                                                   "public_key": "dd" * 32})

            async def get_contacts(self):
                calls.append("get_contacts")
                return Event(EventType.CONTACTS, contacts)

        result = self.read(self.MESHCORE, SimpleNamespace(commands=Commands()))
        self.assertEqual(calls, ["send_appstart", "get_contacts"])
        self.assertEqual(result["event"], "node_map")
        data = result["data"]
        self.assertEqual(data["self"], {"name": "Desk", "lat": 45.52, "lon": -122.67, "accuracy_m": None})
        self.assertEqual(data["total"], 3)
        hilltop, other = data["nodes"]
        self.assertEqual({key: hilltop[key] for key in ("id", "name", "role", "hops", "last_heard", "lat", "lon")},
                         {"id": "aa" * 32, "name": "Hilltop", "role": "Repeater", "hops": None,
                          "last_heard": 1700000000, "lat": 45.51, "lon": -122.68})
        self.assertEqual(hilltop["details"]["adv_name"], "Hilltop")
        self.assertEqual((other["name"], other["role"], other["hops"], other["last_heard"]),
                         (None, "Companion", 2, 1700000500))

    def test_meshcore_map_without_an_own_location(self):
        own = {"name": "Desk", "adv_lat": 0.0, "adv_lon": 0.0}
        self.assertEqual(bridge.meshcore_node_map(own, {}),
                         {"self": {"name": "Desk", "lat": None, "lon": None, "accuracy_m": None}, "nodes": [], "total": 0})

    def test_trace_includes_start_of_each_reported_direction(self):
        target = "ab" * 32
        received = [{"id": target, "label": "Repeater", "snr": 4}]
        returned = [{"id": "self", "label": "This radio", "snr": 2}]
        with mock.patch.object(bridge, "connect", new_callable=mock.AsyncMock) as connect, \
                mock.patch.object(bridge, "trace_meshcore", new_callable=mock.AsyncMock) as trace:
            trace.return_value = (received, returned)
            result = asyncio.run(bridge.execute(self.MESHCORE, "trace_path", {"destination_id": target.upper()}))
            trace.assert_awaited_once_with(connect.return_value, target, direct_repeaters=(), contacts=None)
        self.assertEqual(result, {"event": "trace_path", "data": {
            "outbound": [{"id": "self", "label": "This radio", "snr": None}, *received],
            "inbound": [{"id": target, "label": "Repeater", "snr": None}, *returned],
        }})

    def test_trace_declines_invalid_destination_before_connecting(self):
        with mock.patch.object(bridge, "connect", new_callable=mock.AsyncMock) as connect:
            with self.assertRaisesRegex(ValueError, "valid trace destination"):
                asyncio.run(bridge.execute(self.MESHCORE, "trace_path", {"destination_id": "!12345678"}))
            connect.assert_not_awaited()

    def test_trace_reuses_only_the_same_connections_fresh_map_roster(self):
        radio, other_radio = object(), object()
        target = "ab" * 32
        contacts = {target: {"type": 2}}
        with mock.patch.object(bridge, "connect", new=mock.AsyncMock(return_value=radio)), \
                mock.patch.object(bridge, "trace_meshcore", new=mock.AsyncMock(return_value=([], []))) as trace, \
                mock.patch.object(bridge, "monotonic", return_value=100):
            for cached_radio, expires, expected in ((radio, 101, contacts), (other_radio, 101, None), (radio, 99, None)):
                with self.subTest(cached_radio=cached_radio, expires=expires):
                    bridge.contact_rosters[self.MESHCORE] = (cached_radio, expires, contacts)
                    asyncio.run(bridge.execute(self.MESHCORE, "trace_path", {"destination_id": target}))
                    trace.assert_awaited_with(radio, target, direct_repeaters=(), contacts=expected)

    def test_direct_trace_evidence_only_applies_to_the_scanning_connection(self):
        radio = object()
        with mock.patch.dict(bridge.direct_trace_routes, {self.MESHCORE: (radio, 100, {"ab" * 32})}, clear=True), \
                mock.patch.object(bridge, "monotonic", return_value=99) as clock:
            self.assertEqual(bridge.recent_direct_repeaters(self.MESHCORE, radio), {"ab" * 32})
            self.assertEqual(bridge.recent_direct_repeaters(self.MESHTASTIC, radio), ())
            clock.return_value = 101
            self.assertEqual(bridge.recent_direct_repeaters(self.MESHCORE, radio), ())
            bridge.direct_trace_routes[self.MESHCORE] = (radio, 200, {"ab" * 32})
            self.assertEqual(bridge.recent_direct_repeaters(self.MESHCORE, object()), ())

    def test_meshcore_map_fails_plainly_when_the_radio_does_not_answer(self):
        class Commands:
            async def send_appstart(self):
                return Event(EventType.SELF_INFO, {"name": "Desk"})

            async def get_contacts(self):
                return Event(EventType.ERROR, {"reason": "busy"})

        with self.assertRaises(RuntimeError) as caught:
            self.read(self.MESHCORE, SimpleNamespace(commands=Commands()))
        self.assertIn("Refresh map", str(caught.exception))

    def test_meshtastic_map_reads_the_node_list_without_sending(self):
        own = {"num": 1, "user": {"id": "!00000001", "longName": "Base"}}
        nodes = {
            1: own,
            2: {"num": 2, "user": {"id": "!00000002", "longName": "Blurred", "role": "CLIENT"}, "hopsAway": 1, "snr": 6.5,
                "lastHeard": 1700000000, "position": {"latitude": 45.5, "longitude": -122.6, "precisionBits": 13,
                                                      "raw": object(), "altitude": float("nan")}},
            3: {"num": 3, "user": {"id": "!00000003", "longName": "No fix"}, "position": {}},
            4: {"num": 4, "user": {"id": "!00000004", "shortName": "MQ"}, "viaMqtt": True,
                "position": {"latitudeI": 400000000, "longitudeI": -1000000000, "precisionBits": 32}},
        }
        device, sent = meshtastic_device("2.7.26")
        device.interface.myInfo = SimpleNamespace(my_node_num=1)
        device.interface.nodesByNum = nodes
        device.interface.getMyNodeInfo = lambda: nodes[1]
        data = self.read(self.MESHTASTIC, device)["data"]
        self.assertEqual(sent, [])
        self.assertEqual(data["self"], {"name": "Base", "lat": None, "lon": None, "accuracy_m": None})
        self.assertEqual(data["total"], 3)
        blurred, mqtt = data["nodes"]
        self.assertEqual((blurred["id"], blurred["name"], blurred["hops"], blurred["snr"], blurred["accuracy_m"]),
                         ("!00000002", "Blurred", 1, 6.5, 2918))
        # The library keeps its protobuf copy in "raw"; Details shows only plain values.
        self.assertEqual(blurred["details"]["position"],
                         {"latitude": 45.5, "longitude": -122.6, "precisionBits": 13, "altitude": None})
        self.assertEqual((mqtt["name"], mqtt["via_mqtt"], mqtt["lat"], mqtt["lon"], mqtt["accuracy_m"]),
                         ("MQ", True, 40.0, -100.0, None))
        nodes[1]["position"] = {"latitude": 45.52, "longitude": -122.67}
        self.assertEqual(self.read(self.MESHTASTIC, device)["data"]["self"],
                         {"name": "Base", "lat": 45.52, "lon": -122.67, "accuracy_m": None})

    def test_map_choices_are_kept_as_preferences(self):
        values = {"radio.dashboard.nearbyMap": "true", "radio.dashboard.streetMap": "false",
                  "radio.dashboard.nearbyMapZoom": "true", "radio.dashboard.streetMap.x": "false"}
        self.assertEqual(bridge.validated_preferences(values),
                         {"radio.dashboard.nearbyMap": "true", "radio.dashboard.streetMap": "false"})
        self.assertEqual(bridge.validated_preferences({"radio.dashboard.nearbyMap": "yes"}), {})


if __name__ == "__main__":
    unittest.main()


class AutomaticTrackerDiscoveryTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = DashboardStore(Path(directory) / "tracking.sqlite3")
        self.enterContext(mock.patch.object(bridge, "dashboard", self.store))
        self.enterContext(mock.patch.object(bridge, "tracker_discovery", bridge.TrackerDiscovery()))
        self.enterContext(mock.patch.object(bridge, "watched_trackers", frozenset()))
        self.enterContext(mock.patch.dict(bridge.radios, clear=True))
        self.now = int(bridge.time())

    def test_meshtastic_detects_tracker_role_and_position_without_tracking(self):
        key = ("meshtastic", "usb", "COM3")
        role = {"from": 0x10203041, "decoded": {"portnum": "NODEINFO_APP", "user": {
            "role": "TRACKER", "longName": "Hiker"}}}
        position = {"from": 0x10203041, "id": 77, "decoded": {"portnum": "POSITION_APP", "position": {
            "latitudeI": 294500000, "longitudeI": -984200000, "timestamp": self.now}}}
        bridge.track_meshtastic_packet(key, role)
        bridge.track_meshtastic_packet(key, position)
        bridge.track_meshtastic_packet(key, {**role, "from": 0x10203042, "viaMqtt": True})
        bridge.track_meshtastic_packet(key, {"from": 0x10203041, "decoded": {"portnum": "TELEMETRY_APP",
            "telemetry": {"deviceMetrics": {"batteryLevel": 65}}}})
        row, = bridge.tracker_discovery.snapshot(self.now)
        self.assertEqual(row["label"], "Hiker")
        self.assertEqual(row["role"], "Tracker")
        self.assertEqual(row["classification"], "tracker")
        self.assertEqual(row["battery_percent"], 65)
        self.assertEqual(row["latest"]["lat"], 29.45)
        self.assertEqual(self.store.tracking_snapshot(), {"trackers": []})
        bridge.tracking_request({"op": "save", "id": row["id"], "label": row["label"]})
        saved, = self.store.tracking_snapshot()["trackers"]
        self.assertEqual(saved["latest"]["source"], "cached")
        self.assertEqual(saved["history"], [])
        self.assertEqual(saved["battery_percent"], 65)
        self.assertEqual(bridge.tracker_discovery.snapshot(self.now, {saved["id"]}), [])
        bridge.track_meshtastic_packet(key, {**position, "id": 78})
        saved, = self.store.tracking_snapshot()["trackers"]
        self.assertEqual(len(saved["history"]), 1)

    def test_meshcore_detects_signed_advert_and_rejects_unknown_or_tampered_roles(self):
        key = ("meshcore", "usb", "COM5")
        raw = advert(b"\x94" + pack("<ii", 29450000, -98420000) + b"Hill tracker", time=self.now)
        bridge.track_meshcore_packet(key, {"adv_key": TRACKER_PUBLIC_KEY, "payload": raw[:-1] + b"X"})
        self.assertEqual(bridge.tracker_discovery.snapshot(self.now), [])
        bridge.track_meshcore_packet(key, {"adv_key": TRACKER_PUBLIC_KEY, "payload": raw})
        row, = bridge.tracker_discovery.snapshot(self.now)
        self.assertEqual(row["label"], "Hill tracker")
        self.assertEqual(row["reason"], "Sensor advert")
        self.assertEqual(row["classification"], "possible_tracker")
        self.assertEqual(row["latest"]["lat"], 29.45)
        self.assertEqual(self.store.tracking_snapshot(), {"trackers": []})

    def test_cached_nodes_are_marked_cached_and_old_and_mqtt_nodes_excluded(self):
        key = ("meshtastic", "usb", "COM3")
        position = {"latitudeI": 294500000, "longitudeI": -984200000}
        node = {"id": "!10203041", "role": "TRACKER", "name": "Cached hiker", "last_heard": self.now,
                "details": {"position": position}}
        bridge.observe_meshtastic_tracker_cache(key, [node, {**node, "id": "!10203042", "via_mqtt": True},
                                                  {**node, "id": "!10203043", "last_heard": self.now - 90000}])
        row, = bridge.tracker_discovery.snapshot(self.now)
        self.assertTrue(row["cached"])
        self.assertEqual(row["latest"]["source"], "cached")
        bridge.observe_meshcore_tracker_roster(("meshcore", "usb", "COM4"), {TRACKER_PUBLIC_KEY: {
            "type": 4, "adv_name": "Cached sensor", "last_advert": self.now - 60, "adv_lat": 0, "adv_lon": 0}})
        self.assertEqual(len(bridge.tracker_discovery.snapshot(self.now)), 2)

    def test_meshtastic_position_nodes_are_not_configured_trackers_and_role_changes_apply(self):
        key = ("meshtastic", "usb", "COM3")
        for sender, role in ((1, "CLIENT"), (2, 2), (3, "REPEATER"), (4, "SENSOR"),
                             (5, "TRACKER"), (6, 10), (7, None)):
            bridge.track_meshtastic_packet(key, {"from": sender, "id": sender, "decoded": {
                "portnum": "POSITION_APP", "position": {"latitudeI": 295000000, "longitudeI": -985000000}}})
            if role is not None:
                bridge.track_meshtastic_packet(key, {"from": sender, "decoded": {
                    "portnum": "NODEINFO_APP", "user": {"role": role, "longName": str(sender)}}})
        rows = {row["id"]: row for row in bridge.tracker_discovery.snapshot(self.now)}
        self.assertEqual([rows[f"meshtastic:!{i:08x}"]["classification"] for i in range(1, 8)],
                         ["other", "other", "other", "other", "tracker", "tracker", "unknown"])
        self.assertEqual(rows["meshtastic:!00000002"]["role"], "Router")
        # A live User message omitting the default role is CLIENT, not a tracker.
        bridge.track_meshtastic_packet(key, {"from": 5, "decoded": {
            "portnum": "NODEINFO_APP", "user": {"longName": "Former tracker"}}})
        former = bridge.tracker_discovery.get("meshtastic:!00000005", self.now)
        self.assertEqual((former["classification"], former["role"]), ("other", "Client"))
        self.assertIsNotNone(former["latest"])
        # An old cached role must not promote the device again.
        bridge.observe_meshtastic_tracker_cache(key, [{"id": "!00000005", "role": "TRACKER",
            "last_heard": self.now, "details": {}}])
        self.assertEqual(bridge.tracker_discovery.get(former["id"], self.now)["classification"], "other")

    def test_meshcore_roles_distinguish_sensors_from_position_reporting_radios(self):
        key = ("meshcore", "usb", "COM4")
        for role, expected in ((1, "other"), (2, "other"), (3, "other"), (4, "possible_tracker")):
            raw = advert(bytes([0x90 | role]) + pack("<ii", 29500000, -98500000) + b"Test", time=self.now)
            bridge.track_meshcore_packet(key, {"adv_key": TRACKER_PUBLIC_KEY, "payload": raw})
            row, = bridge.tracker_discovery.snapshot(self.now)
            self.assertEqual(row["classification"], expected)
        bridge.observe_meshcore_tracker_roster(key, {"aa" * 32: {"type": 2, "adv_name": "Repeater",
            "last_advert": self.now, "adv_lat": 29.5, "adv_lon": -98.5}})
        cached = bridge.tracker_discovery.get("meshcore:" + "aa" * 32, self.now)
        self.assertEqual((cached["role"], cached["classification"]), ("Repeater", "other"))

    def test_incomplete_cache_cannot_override_explicit_tracker_role_from_another_receiver(self):
        first = ("meshtastic", "usb", "COM3")
        second = ("meshtastic", "usb", "COM4")
        record = {"id": "!10203042", "last_heard": self.now - 4, "role": "TRACKER",
                  "details": {"user": {"id": "!10203042", "role": "TRACKER"},
                              "position": {"latitudeI": 295000000, "longitudeI": -985000000}}}
        missing = {**record, "last_heard": self.now, "role": None,
                   "details": {**record["details"], "user": {"id": "!10203042"}}}
        bridge.observe_meshtastic_tracker_cache(first, [missing])
        bridge.observe_meshtastic_tracker_cache(second, [record])
        bridge.observe_meshtastic_tracker_cache(first, [missing])
        row, = bridge.tracker_discovery.snapshot(self.now)
        self.assertEqual((row["role"], row["classification"]), ("Tracker", "tracker"))
        self.assertEqual(len(row["receivers"]), 2)
