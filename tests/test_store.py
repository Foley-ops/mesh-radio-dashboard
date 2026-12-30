# SPDX-License-Identifier: GPL-3.0-only
from contextlib import closing
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import support  # noqa: F401
from dashboard_store import DashboardStore, SELECTED_RADIO

RADIO = "meshcore:usb:COM4"


def channel_info(slot, name):
    return {"event": "channel_info", "data": {"channel_idx": slot, "channel_name": name}}


def channel_message(slot, text, stamp):
    return {"event": "channel_message", "data": {"channel_idx": slot, "text": text, "sender_timestamp": stamp}}


class StoreTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")

    def tearDown(self):
        self.folder.cleanup()

    def messages(self):
        return self.store.snapshot()["inboxes"][RADIO]["messages"]

    def test_received_message_is_saved_with_sender_time_and_hops(self):
        result = {"event": "contact_message",
                  "data": {"pubkey_prefix": "abcdef123456", "text": "hi", "sender_timestamp": 1700000000, "hops": 2}}
        response = self.store.record_radio_result(RADIO, "get_msg", {}, result)
        saved = response["saved_message"]
        self.assertEqual(saved["peer"], "abcdef123456")
        self.assertEqual(saved["time"], 1700000000 * 1000)
        self.assertEqual(saved["hops"], 2)
        self.assertEqual(len(saved["id"]), 32)
        self.assertEqual(self.messages(), [saved])

    def test_sent_channel_message_is_saved(self):
        response = self.store.record_radio_result(
            RADIO, "send_chan_msg", {"chan": 1, "msg": "hello"}, {"event": "command_ok", "data": {}})
        self.assertTrue(response["saved_message"]["out"])
        self.assertEqual(self.messages()[0]["text"], "hello")

    def test_local_message_order_is_independent_of_reported_timestamp(self):
        day = 86_400
        now = 1_797_171_800
        with patch("dashboard_store.time.time_ns", side_effect=[(now + offset) * 10**9 for offset in range(4)]):
            self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(0, "future clock", now + day * 2))
            self.store.record_radio_result(RADIO, "send_chan_msg", {"chan": 0, "msg": "local reply"},
                                           {"event": "command_ok", "data": {}})
            self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(0, "past clock", now - day))
            self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(0, "no clock", None))
        messages = self.messages()
        self.assertEqual([m["text"] for m in messages], ["future clock", "local reply", "past clock", "no clock"])
        self.assertEqual([m["loggedAt"] for m in messages], [(now + offset) * 1000 for offset in range(4)])
        self.assertEqual([m["time"] for m in messages],
                         [(now + day * 2) * 1000, (now + 1) * 1000, (now - day) * 1000, (now + 3) * 1000])

    def test_slot_holding_a_new_channel_archives_the_old_conversation(self):
        self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "#bayarea"))
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Ann: old news", 1700000000))
        response = self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "#hiking"))
        archived = response["archived_channel"]
        self.assertEqual(archived["name"], "#bayarea")
        old, = self.messages()
        self.assertEqual(old["removedChannel"], archived)
        self.assertEqual(self.store.snapshot()["inboxes"][RADIO]["channels"], {"1": "#hiking"})
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Bo: new trail", 1700000100))
        self.assertNotIn("removedChannel", self.messages()[1])

    def test_rereading_the_same_channel_keeps_its_history(self):
        self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "#bayarea"))
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Ann: hi", 1700000000))
        response = self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "#bayarea"))
        self.assertNotIn("archived_channel", response)
        self.assertNotIn("removedChannel", self.messages()[0])

    def test_slot_emptied_elsewhere_archives_its_conversation(self):
        self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 2}, channel_info(2, "Club"))
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(2, "Cy: meeting", 1700000000))
        response = self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 2}, channel_info(2, ""))
        self.assertEqual(response["archived_channel"]["name"], "Club")
        self.assertEqual(self.messages()[0]["removedChannel"]["name"], "Club")
        self.assertIn(2, self.store.snapshot()["inboxes"][RADIO]["emptySlots"])

    def test_removing_a_channel_archives_under_the_requested_name(self):
        self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 3}, channel_info(3, "Club"))
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(3, "Cy: bye", 1700000000))
        response = self.store.record_radio_result(
            RADIO, "remove_channel", {"channel_idx": 3, "channel_name": "Club"},
            {"event": "command_ok", "data": {"channel_idx": 3, "channel_name": ""}})
        self.assertEqual(response["removed_channel"]["name"], "Club")
        self.assertNotIn("archived_channel", response)
        self.assertEqual(self.messages()[0]["removedChannel"], response["removed_channel"])

    def test_snapshot_reports_unchanged_revision(self):
        revision = self.store.set_preferences({"radio.dashboard.operatorMode": "true"})
        self.assertEqual(self.store.snapshot(revision), {"revision": revision, "unchanged": True})
        self.assertEqual(self.store.snapshot(revision - 1)["preferences"], {"radio.dashboard.operatorMode": "true"})

    def test_migration_runs_once_per_browser_and_skips_duplicates(self):
        message = {"text": "hi", "time": 1, "peer": "ab"}
        inbox = {"channels": {}, "contacts": {}, "emptySlots": [], "channelScanComplete": False,
                 "messages": [message, dict(message)]}
        self.store.migrate("browser-1", {RADIO: "Desk"}, {}, {RADIO: inbox})
        self.store.migrate("browser-1", {RADIO: "Desk"}, {}, {RADIO: inbox})
        self.assertEqual(len(self.messages()), 2)
        self.store.migrate("browser-2", {RADIO: "Desk"}, {}, {RADIO: inbox})
        self.assertEqual(len(self.messages()), 2)

    def test_backup_copies_the_database(self):
        self.store.set_profile(RADIO, "Desk")
        self.store.record_connection_event(RADIO, "connected")
        destination = Path(self.folder.name) / "backup.sqlite3"
        self.store.backup(destination)
        backup = DashboardStore(destination)
        self.assertEqual(backup.snapshot()["profiles"], {RADIO: "Desk"})
        self.assertEqual(backup.connection_history(), self.store.connection_history())

    def test_connection_history_survives_removal_without_changing_dashboard_revisions(self):
        other = "meshtastic:ble:00:11:22:33:44:55"
        self.store.set_profile(RADIO, "Desk")
        revision = self.store.set_profile(other, "Mobile")
        self.store.record_connection_event(RADIO, "connected", occurred_at=1000)
        self.store.record_connection_event(other, "failed", "Adapter\n unavailable", occurred_at=2500)
        self.store.record_connection_event(RADIO, "lost", occurred_at=2000)
        self.assertEqual(self.store.snapshot(revision), {"revision": revision, "unchanged": True})
        self.store.remove_profile(RADIO)
        self.store.record_connection_event(RADIO, "removed", occurred_at=3000)

        history = DashboardStore(self.store.path).connection_history()
        self.assertEqual([event["event"] for event in history], ["removed", "failed", "lost", "connected"])
        self.assertEqual(history[0]["label"], "Desk")
        self.assertEqual(history[1], {"id": history[1]["id"], "radio": other, "label": "Mobile",
                                      "event": "failed", "detail": "Adapter unavailable", "time": 2500})
        self.assertEqual(self.store.connection_history(RADIO), [history[0], *history[2:]])

    def test_connection_history_names_a_radio_removed_during_its_first_connection(self):
        self.store.set_profile(RADIO, "Desk radio")
        self.store.take_profile(RADIO)
        self.store.record_connection_event(RADIO, "failed", "Radio not found")
        self.store.record_connection_event(RADIO, "removed")
        self.assertEqual({(entry["event"], entry["label"]) for entry in self.store.connection_history(RADIO)},
                         {("failed", "Desk radio"), ("removed", "Desk radio")})

    def test_connection_history_limits_repeated_failures_without_hiding_new_incidents(self):
        self.store.record_connection_event(RADIO, "failed", "Port unavailable", occurred_at=1000)
        self.store.record_connection_event(RADIO, "failed", "Port unavailable", occurred_at=2000)
        self.store.record_connection_event(RADIO, "failed", "Port unavailable", occurred_at=61000)
        self.store.record_connection_event(RADIO, "failed", "Connection timed out", occurred_at=62000)
        self.store.record_connection_event(RADIO, "connected", occurred_at=63000)
        self.store.record_connection_event(RADIO, "failed", "Connection timed out", occurred_at=64000)

        self.assertEqual([entry["time"] for entry in self.store.connection_history(RADIO)],
                         [64000, 63000, 62000, 61000, 1000])

    def test_connection_history_retains_latest_events_and_limits_each_read(self):
        with patch("dashboard_store.CONNECTION_HISTORY_RETENTION", 4), patch(
                "dashboard_store.CONNECTION_HISTORY_LIMIT", 3):
            for stamp in (1000, 2000, 5000, 4000, 3000, 500):
                self.store.record_connection_event(RADIO, "connected", occurred_at=stamp)
            self.store.record_connection_event(RADIO, "reconnected", occurred_at=5000)
            events = self.store.connection_history()
        retained = self.store.connection_history()
        self.assertEqual([event["time"] for event in events], [5000, 5000, 4000])
        self.assertEqual(events[0]["event"], "reconnected")
        self.assertEqual([event["time"] for event in retained], [5000, 5000, 4000, 3000])

    def test_overview_telemetry_keeps_latest_sample_per_bucket_without_changing_dashboard_revision(self):
        base = 1_700_000_010_000
        revision = self.store.set_profile(RADIO, "Desk")
        for offset, rssi, received in ((5, -90, 26), (15, -84, 30), (10, -89, 27), (35, -81, 41)):
            result = {
                "get_stats_radio": {"event": "stats_radio", "data": {"last_rssi": rssi, "last_snr": 5.25,
                                                                     "noise_floor": -113}},
                "get_stats_packets": {"event": "stats_packets", "data": {"recv": received}},
                "get_stats_core": {"event": "stats_core", "data": {"uptime_secs": 3456}},
            }
            with patch("dashboard_store.time.time_ns", return_value=(base + offset * 1000) * 1_000_000):
                self.assertEqual(self.store.record_radio_result(RADIO, "overview", {}, result), result)

        reopened = DashboardStore(self.store.path)
        self.assertEqual(reopened.snapshot(revision), {"revision": revision, "unchanged": True})
        self.assertEqual(reopened.telemetry_history(RADIO, 15, now=base + 40_000), [
            {"time": base + 15_000, "rssi": -84, "snr": 5.25, "noise_floor": -113, "received": 30,
             "uptime_secs": 3456},
            {"time": base + 35_000, "rssi": -81, "snr": 5.25, "noise_floor": -113, "received": 41,
             "uptime_secs": 3456},
        ])

    def test_overview_telemetry_uses_only_valid_readings_for_each_protocol(self):
        now = 1_700_000_080_000
        other = "meshtastic:ble:00:11:22:33:44:55"
        result = {
            "get_stats_radio": {"event": "stats_radio", "data": {"last_rssi": 0, "last_snr": 0, "noise_floor": -110,
                                                                 "channel_utilization": 0}},
            "get_stats_core": {"event": "stats_core", "data": {"tx_air_utilization": 1.25, "uptime_secs": True}},
            "get_stats_packets": {"event": "command_error", "data": {"recv": 50}},
        }
        with patch("dashboard_store.time.time_ns", return_value=now * 1_000_000):
            self.store.record_radio_result(RADIO, "overview", {}, result)
            self.store.record_radio_result(other, "overview", {}, result)
        result["get_stats_radio"]["data"]["channel_utilization"] = float("nan")
        result["get_stats_core"]["data"]["tx_air_utilization"] = -1
        with patch("dashboard_store.time.time_ns", return_value=(now + 35_000) * 1_000_000):
            self.store.record_radio_result(other, "overview", {}, result)

        self.assertEqual(self.store.telemetry_history(RADIO, 15, now=now + 35_000), [
            {"time": now, "noise_floor": -110, "channel_utilization": 0},
        ])
        self.assertEqual(self.store.telemetry_history(other, 15, now=now + 35_000), [
            {"time": now, "channel_utilization": 0, "air_util_tx": 1.25},
        ])

    def test_overview_telemetry_keeps_reported_signal_and_channel_use_for_either_firmware(self):
        now = 1_700_000_080_000
        other = "meshtastic:usb:COM7"
        for radio, rssi, usage in ((RADIO, -104, 25), (other, 9, 3.405)):
            result = {"get_stats_radio": {"event": "stats_radio", "data": {
                "last_rssi": rssi, "last_snr": 0, "channel_utilization": usage}}}
            with patch("dashboard_store.time.time_ns", return_value=now * 1_000_000):
                self.store.record_radio_result(radio, "overview", {}, result)
            self.assertEqual(self.store.telemetry_history(radio, 15, now=now), [
                {"time": now, "rssi": rssi, "snr": 0, "channel_utilization": usage},
            ])

        # An older MeshCore companion reports airtime counters without a channel use percentage.
        result = {"get_stats_radio": {"event": "stats_radio", "data": {
            "last_rssi": -87, "tx_air_secs": 12, "rx_air_secs": 34}}}
        with patch("dashboard_store.time.time_ns", return_value=(now + 35_000) * 1_000_000):
            self.store.record_radio_result(RADIO, "overview", {}, result)
        self.assertEqual(self.store.telemetry_history(RADIO, 15, now=now + 35_000)[-1], {
            "time": now + 35_000, "rssi": -87,
        })

    def test_telemetry_prunes_old_samples_across_radios_and_honors_the_requested_window(self):
        base = 1_700_000_010_000
        other = "meshcore:usb:COM5"
        result = {"get_stats_packets": {"event": "stats_packets", "data": {"recv": 10}}}
        for radio, stamp in ((other, base), (RADIO, base + 86_400_001)):
            with patch("dashboard_store.time.time_ns", return_value=stamp * 1_000_000):
                self.store.record_radio_result(radio, "overview", {}, result)

        self.assertEqual(self.store.telemetry_history(other, 15, now=base), [])
        self.assertEqual(self.store.telemetry_history(RADIO, 15, now=base + 86_400_001 + 16 * 60_000), [])
        self.assertEqual(self.store.telemetry_history(RADIO, 60, now=base + 86_400_001 + 16 * 60_000), [
            {"time": base + 86_400_001, "received": 10},
        ])

    def test_first_channel_import_stays_pending_until_a_complete_scan(self):
        self.store.migrate("old-browser", {RADIO: "Existing radio"}, {}, {})
        self.store.set_profile(RADIO, "Same radio renamed")
        self.assertFalse(self.store.channel_import_pending(RADIO))
        other = "meshtastic:usb:COM7"
        self.store.set_profile(other, "New radio")
        reopened = DashboardStore(self.store.path)
        self.assertEqual(reopened.snapshot()["pending_channel_imports"], [other])
        reopened.record_library_slots(other, {0: {"name": "Primary"}, 1: None}, capacity=2)
        reopened.record_library_slots(other, {1: {"name": ""}}, capacity=2, partial=True)
        self.assertTrue(reopened.channel_import_pending(other))
        reopened.record_library_slots(other, {0: {"name": "Primary"}, 1: {"name": ""}}, capacity=2)
        self.assertFalse(reopened.channel_import_pending(other))
        self.assertEqual(reopened.snapshot()["inboxes"][other]["channels"], {"0": "Primary"})
        reopened.remove_profile(other)
        reopened.set_profile(other, "Re-added radio")
        self.assertTrue(reopened.channel_import_pending(other))
        reopened.remove_profile(other)
        self.assertFalse(reopened.channel_import_pending(other))

    def test_remove_selected_profile_keeps_data_for_readding_and_selects_first_remaining(self):
        other, third = "meshtastic:usb:COM7", "meshcore:usb:COM5"
        self.store.set_profile(RADIO, "Desk")
        self.store.set_profile(other, "Mobile")
        self.store.set_profile(third, "Spare")
        listen = "radio.dashboard.listen." + RADIO
        self.store.set_preferences({SELECTED_RADIO: RADIO, listen: "false"})
        self.store.record_radio_result(RADIO, "send_appstart", {}, {
            "event": "self_info", "data": {"name": "Desk Radio"}
        })
        self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "Club"))
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Cy: hi", 1700000000))
        channel_ids, _ = self.store.retain_channels(RADIO, {1: ("Club", b"synthetic configuration")})
        self.store.mark_scope_reset(RADIO, True)
        inbox = self.store.snapshot()["inboxes"][RADIO]

        removed_revision = self.store.remove_profile(RADIO)
        state = self.store.snapshot()
        self.assertEqual(state["revision"], removed_revision)
        self.assertEqual(state["profiles"], {other: "Mobile", third: "Spare"})
        self.assertEqual(state["preferences"], {SELECTED_RADIO: other, listen: "false"})
        self.assertTrue(self.store.is_profile_removed(RADIO))
        self.assertEqual(self.store.remove_profile(RADIO), removed_revision)
        # Only the call that took the profile out says so.
        self.assertEqual(self.store.take_profile(RADIO), (removed_revision, False))

        self.store.set_profile(RADIO, "Desk again")
        self.assertFalse(self.store.is_profile_removed(RADIO))
        restored = self.store.snapshot()
        self.assertEqual(restored["profiles"][RADIO], "Desk again")
        self.assertEqual(restored["preferences"], state["preferences"])
        self.assertEqual(restored["inboxes"][RADIO], inbox)
        self.assertEqual(self.store.saved_channel(RADIO, channel_ids[1]), ("Club", b"synthetic configuration"))
        self.assertTrue(self.store.scope_reset_pending(RADIO))

    def test_last_removed_profile_and_selection_resist_stale_browser_data(self):
        self.store.set_profile(RADIO, "Desk")
        self.store.set_preferences({SELECTED_RADIO: RADIO})
        self.store.remove_profile(RADIO)
        store = DashboardStore(self.store.path)
        legacy_history = {RADIO: {"messages": [{"text": "Message from another browser", "time": 1}]}}
        store.migrate("other-browser", {RADIO: "Old Desk"}, {SELECTED_RADIO: RADIO}, legacy_history)
        store.set_preferences({SELECTED_RADIO: RADIO, "radio.dashboard.operatorMode": "true"})

        state = store.snapshot()
        self.assertTrue(store.is_profile_removed(RADIO))
        self.assertEqual(state["profiles"], {})
        self.assertEqual(state["preferences"], {"radio.dashboard.operatorMode": "true"})
        self.assertEqual(state["inboxes"][RADIO]["messages"][0]["text"], "Message from another browser")

    def test_removing_missing_or_nonselected_profile_preserves_selection(self):
        other = "meshtastic:usb:COM7"
        self.store.set_profile(RADIO, "Desk")
        self.store.set_preferences({SELECTED_RADIO: RADIO})
        revision = self.store.snapshot()["revision"]
        self.assertEqual(self.store.remove_profile(other), revision)
        self.assertFalse(self.store.is_profile_removed(other))

        self.store.migrate("new-browser", {other: "Mobile"}, {}, {})
        self.assertEqual(self.store.snapshot()["profiles"][other], "Mobile")
        self.store.remove_profile(other)
        self.assertEqual(self.store.snapshot()["preferences"][SELECTED_RADIO], RADIO)

    def test_remove_profile_works_on_existing_database(self):
        path = Path(self.folder.name) / "legacy.sqlite3"
        old_state = {"profiles": {RADIO: "Desk"}, "preferences": {SELECTED_RADIO: RADIO},
                     "inboxes": {}, "migrations": []}
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE dashboard (revision INTEGER NOT NULL, value TEXT NOT NULL)")
            db.execute("INSERT INTO dashboard VALUES (?, ?)", (12, json.dumps(old_state)))

        store = DashboardStore(path)
        self.assertEqual(store.snapshot(), {"revision": 12, **old_state})
        self.assertEqual(store.connection_history(), [])
        store.record_connection_event(RADIO, "connected", occurred_at=1000)
        self.assertEqual(store.connection_history()[0]["label"], "Desk")
        self.assertEqual(store.snapshot(), {"revision": 12, **old_state})
        self.assertEqual(store.remove_profile(RADIO), 13)
        self.assertTrue(store.is_profile_removed(RADIO))

    def test_imported_contact_name_is_kept_for_the_inbox(self):
        key = "ab" * 32
        self.store.record_radio_result(RADIO, "import_meshcore_contact", {"contact": key},
                                       {"event": "meshcore_contact", "data": {"public_key": key, "name": "Ann"}})
        self.assertEqual(self.store.snapshot()["inboxes"][RADIO]["contacts"], {key: "Ann"})


if __name__ == "__main__":
    unittest.main()
