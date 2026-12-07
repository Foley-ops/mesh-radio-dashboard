# SPDX-License-Identifier: GPL-3.0-only
import tempfile
import time
import unittest
from pathlib import Path

import support  # noqa: F401
from dashboard_store import DashboardStore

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

    def test_meshcore_message_keeps_when_it_was_read(self):
        # The sender's clock can be wrong, so the time this dashboard read the message is kept as well.
        result = {"event": "contact_message",
                  "data": {"pubkey_prefix": "abcdef123456", "text": "hi", "sender_timestamp": 1600000000}}
        before = int(time.time() * 1000)
        saved = self.store.record_radio_result(RADIO, "get_msg", {}, result)["saved_message"]
        after = int(time.time() * 1000)
        self.assertEqual(saved["time"], 1600000000 * 1000)
        self.assertLessEqual(before, saved["receivedAt"])
        self.assertLessEqual(saved["receivedAt"], after)
        self.assertEqual(self.messages(), [saved])
        # Meshtastic already gives the time its radio received the message.
        meshtastic = self.store.record_radio_result("meshtastic:usb:COM4", "get_msg", {}, result)["saved_message"]
        self.assertEqual(meshtastic["time"], 1600000000 * 1000)
        self.assertNotIn("receivedAt", meshtastic)

    def test_meshcore_message_keeps_when_the_inbox_was_last_empty(self):
        # A message read after the radio's inbox was read empty arrived after that, so a sender time long before it
        # comes from a wrong clock.
        message = {"event": "contact_message", "data": {"pubkey_prefix": "abcdef123456", "text": "hi"}}
        empty = {"event": "no_more_messages", "data": {}}
        first = self.store.record_radio_result(RADIO, "get_msg", {}, message)["saved_message"]
        self.assertNotIn("waitingSince", first)  # Not known until the inbox was read empty once.
        revision = self.store.snapshot()["revision"]
        before = int(time.time() * 1000)
        self.assertEqual(self.store.record_radio_result(RADIO, "get_msg", {}, empty), empty)
        after = int(time.time() * 1000)
        self.assertEqual(self.store.snapshot()["revision"], revision)  # An empty inbox writes nothing.
        later = self.store.record_radio_result(RADIO, "get_msg", {}, message)["saved_message"]
        self.assertLessEqual(before, later["waitingSince"])
        self.assertLessEqual(later["waitingSince"], after)
        # A room server sends its saved posts when you log in, so a post can be older than that.
        post = {"event": "contact_message", "data": {**message["data"], "txt_type": 2, "signature": "a1b2c3d4"}}
        self.assertNotIn("waitingSince", self.store.record_radio_result(RADIO, "get_msg", {}, post)["saved_message"])
        # Other radios keep their own, and Meshtastic gives the time its radio received the message.
        self.assertNotIn("waitingSince",
                         self.store.record_radio_result("meshcore:usb:COM5", "get_msg", {}, message)["saved_message"])
        tastic = "meshtastic:usb:COM4"
        self.store.record_radio_result(tastic, "get_msg", {}, empty)
        self.assertNotIn("waitingSince", self.store.record_radio_result(tastic, "get_msg", {}, message)["saved_message"])

    def test_room_post_keeps_its_author(self):
        # A room server post names its author by the first 4 bytes of their public key. The room stays the peer.
        result = {"event": "contact_message",
                  "data": {"pubkey_prefix": "112233445566", "txt_type": 2, "signature": "a1b2c3d4", "text": "hi",
                           "sender_timestamp": 1700000000}}
        saved = self.store.record_radio_result(RADIO, "get_msg", {}, result)["saved_message"]
        self.assertEqual(saved["author"], "a1b2c3d4")
        self.assertEqual(saved["peer"], "112233445566")
        self.assertNotIn("txt_type", saved)
        self.assertEqual(self.messages(), [saved])
        plain = {"event": "contact_message",
                 "data": {"pubkey_prefix": "112233445566", "txt_type": 0, "text": "hi", "sender_timestamp": 1700000000}}
        self.assertNotIn("author", self.store.record_radio_result(RADIO, "get_msg", {}, plain)["saved_message"])

    def test_sent_channel_message_is_saved(self):
        response = self.store.record_radio_result(
            RADIO, "send_chan_msg", {"chan": 1, "msg": "hello"}, {"event": "command_ok", "data": {}})
        self.assertTrue(response["saved_message"]["out"])
        self.assertEqual(self.messages()[0]["text"], "hello")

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

    def test_migration_reports_the_radios_it_added(self):
        self.store.set_profile(RADIO, "Desk")
        self.assertEqual(self.store.migrate("browser-1", {RADIO: "Old", "meshcore:usb:COM5": "Bench"}, {}, {}),
                         ["meshcore:usb:COM5"])
        self.assertEqual(self.store.snapshot()["profiles"], {RADIO: "Desk", "meshcore:usb:COM5": "Bench"})
        self.assertEqual(self.store.migrate("browser-1", {"meshcore:usb:COM6": "Late"}, {}, {}), [])  # Once only

    def test_removing_a_profile_keeps_its_history(self):
        self.store.set_profile(RADIO, "Desk")
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Ann: hi", 1700000000))
        self.store.retain_channels(RADIO, {1: ("Club", b"k")})
        self.store.mark_scope_reset(RADIO, True)
        saved = self.store.channel_library(RADIO)["saved"]
        before = self.store.snapshot()["revision"]
        revision = self.store.remove_profile(RADIO)
        self.assertGreater(revision, before)
        self.assertEqual(self.store.snapshot()["profiles"], {})
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(self.store.channel_library(RADIO)["saved"], saved)
        self.assertTrue(self.store.scope_reset_pending(RADIO))
        self.assertEqual(self.store.remove_profile(RADIO), revision)
        self.store.set_profile(RADIO, "Desk")
        self.assertEqual(self.store.snapshot()["profiles"], {RADIO: "Desk"})
        self.assertEqual(self.messages()[0]["text"], "Ann: hi")

    def test_backup_copies_the_database(self):
        self.store.set_profile(RADIO, "Desk")
        destination = Path(self.folder.name) / "backup.sqlite3"
        self.store.backup(destination)
        self.assertEqual(DashboardStore(destination).snapshot()["profiles"], {RADIO: "Desk"})

    def test_imported_contact_name_is_kept_for_the_inbox(self):
        key = "ab" * 32
        self.store.record_radio_result(RADIO, "import_meshcore_contact", {"contact": key},
                                       {"event": "meshcore_contact", "data": {"public_key": key, "name": "Ann"}})
        self.assertEqual(self.store.snapshot()["inboxes"][RADIO]["contacts"], {key: "Ann"})


if __name__ == "__main__":
    unittest.main()
