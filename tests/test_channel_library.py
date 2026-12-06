# SPDX-License-Identifier: GPL-3.0-only
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

import support  # noqa: F401
from meshcore.events import EventType

from channel_library import ChannelLibrary
from dashboard_store import DashboardStore

RADIO = "meshcore:usb:COM4"
KEY = ("meshcore", "usb", "COM4")


def channel_info(slot, name):
    return {"event": "channel_info", "data": {"channel_idx": slot, "channel_name": name}}


def channel_message(slot, text, stamp):
    return {"event": "channel_message", "data": {"channel_idx": slot, "text": text, "sender_timestamp": stamp}}


class FakeCommands:
    """A MeshCore companion with four slots that answers like the SDK."""
    def __init__(self, slots):
        self.slots = slots

    async def send_device_query(self):
        return SimpleNamespace(type=EventType.DEVICE_INFO, payload={"max_channels": len(self.slots)})

    async def get_channel(self, slot):
        name, secret = self.slots[slot]
        return SimpleNamespace(type=EventType.CHANNEL_INFO,
                               payload={"channel_idx": slot, "channel_name": name, "channel_secret": secret})

    async def set_channel(self, slot, name, secret):
        self.slots[slot] = (name, secret)
        return SimpleNamespace(type=EventType.OK, payload={})


class LibraryArchiveTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.store = DashboardStore(Path(self.folder.name) / "dashboard.sqlite3")
        self.radio = FakeCommands([("Public", bytes(range(16))), ("Club", b"\x01" * 16), ("", bytes(16)), ("", bytes(16))])
        self.library = ChannelLibrary(self.store, KEY, SimpleNamespace(commands=self.radio))

    def tearDown(self):
        self.folder.cleanup()

    def inbox(self):
        return self.store.snapshot()["inboxes"][RADIO]

    def run_async(self, work):
        return asyncio.run(work)

    def saved_id(self, name):
        return next(entry["id"] for entry in self.store.channel_library(RADIO)["saved"] if entry["name"] == name)

    def test_unload_and_reload_restores_the_conversation(self):
        self.run_async(self.library.scan())
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Cy: hi", 1700000000))
        club = self.saved_id("Club")
        self.run_async(self.library.change(1, club))
        message, = self.inbox()["messages"]
        self.assertEqual(message["removedChannel"], {"id": club, "name": "Club"})
        # Importing channels afterwards sees an empty slot and must not archive again.
        response = self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, ""))
        self.assertNotIn("archived_channel", response)
        self.run_async(self.library.change(2, "", club))
        message, = self.inbox()["messages"]
        self.assertNotIn("removedChannel", message)
        self.assertEqual(message["channel"], 2)

    def test_channel_replaced_elsewhere_is_archived_under_its_library_id(self):
        self.run_async(self.library.scan())
        club = self.saved_id("Club")
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Cy: hi", 1700000000))
        # Another app puts a different channel in slot 1. Import channels and contacts reads it.
        self.radio.slots[1] = ("Hiking", b"\x02" * 16)
        response = self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "Hiking"))
        self.assertEqual(response["archived_channel"], {"id": club, "name": "Club"})
        self.assertEqual(self.inbox()["messages"][0]["removedChannel"], response["archived_channel"])
        # A library scan of the new channel neither re-archives nor duplicates anything.
        self.run_async(self.library.scan())
        message, = self.inbox()["messages"]
        self.assertEqual(message["removedChannel"]["id"], club)
        # Loading Club into the empty slot brings its conversation back.
        self.run_async(self.library.change(2, "", club))
        message, = self.inbox()["messages"]
        self.assertNotIn("removedChannel", message)
        self.assertEqual(message["channel"], 2)

    def test_removing_a_library_channel_archives_under_its_library_id(self):
        self.run_async(self.library.scan())
        club = self.saved_id("Club")
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Cy: bye", 1700000000))
        response = self.store.record_radio_result(
            RADIO, "remove_channel", {"channel_idx": 1, "channel_name": "Club"},
            {"event": "command_ok", "data": {"channel_idx": 1, "channel_name": ""}})
        self.assertEqual(response["removed_channel"], {"id": club, "name": "Club"})
        self.assertEqual(self.inbox()["messages"][0]["removedChannel"], response["removed_channel"])
        self.assertNotIn("1", self.inbox()["librarySlots"])

    def test_channel_unknown_to_the_library_gets_a_new_archive_id(self):
        self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "Club"))
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Cy: hi", 1700000000))
        response = self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "Hiking"))
        self.assertEqual(response["archived_channel"]["name"], "Club")
        self.assertEqual(len(response["archived_channel"]["id"]), 32)
        self.run_async(self.library.scan())
        self.assertNotIn(response["archived_channel"]["id"],
                         [entry["id"] for entry in self.store.channel_library(RADIO)["saved"]])
        self.assertEqual(self.inbox()["messages"][0]["removedChannel"], response["archived_channel"])

    def test_library_scan_archives_a_channel_changed_elsewhere_once(self):
        self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "Club"))
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Cy: hi", 1700000000))
        self.radio.slots[1] = ("Hiking", b"\x02" * 16)
        self.run_async(self.library.scan())
        message, = self.inbox()["messages"]
        first = message["removedChannel"]
        self.assertEqual(first["name"], "Club")
        response = self.store.record_radio_result(RADIO, "get_channel", {"channel_idx": 1}, channel_info(1, "Hiking"))
        self.assertNotIn("archived_channel", response)
        self.assertEqual(self.inbox()["messages"][0]["removedChannel"], first)

    def test_scanning_a_channel_added_again_restores_its_conversation(self):
        self.run_async(self.library.scan())
        club = self.saved_id("Club")
        self.store.record_radio_result(RADIO, "get_msg", {}, channel_message(1, "Cy: bye", 1700000000))
        self.store.record_radio_result(
            RADIO, "remove_channel", {"channel_idx": 1, "channel_name": "Club"},
            {"event": "command_ok", "data": {"channel_idx": 1, "channel_name": ""}})
        self.radio.slots[1] = ("", bytes(16))
        # Add channel in Messages writes Club back with the same key, then a library scan matches it.
        self.radio.slots[3] = ("Club", b"\x01" * 16)
        self.store.record_radio_result(RADIO, "set_channel", {"channel_idx": 3, "channel_name": "Club"},
                                       {"event": "command_ok", "data": {}})
        self.run_async(self.library.scan())
        message, = self.inbox()["messages"]
        self.assertNotIn("removedChannel", message)
        self.assertEqual(message["channel"], 3)
        self.assertEqual([entry["id"] for entry in self.store.channel_library(RADIO)["saved"]].count(club), 1)


if __name__ == "__main__":
    unittest.main()
