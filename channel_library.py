# SPDX-License-Identifier: GPL-3.0-only
"""Save restorable channel settings and manage verified secondary radio slots."""
import asyncio
from hashlib import sha256
import re

from meshcore.events import EventType
from meshcore.packets import CommandType
from meshtastic.protobuf import channel_pb2

from meshtastic_radio import channel_key, channel_network_key


ACTIONS = {"scan_channel_library", "read_library_slot", "load_library_channel", "unload_library_channel"}


def save_manual_channel(store, radio, name, secret):
    meshcore = radio.startswith("meshcore:")
    limit = 31 if meshcore else 11
    if not isinstance(name, str) or not name.strip() or "\0" in name or len(name.encode("utf-8")) > limit:
        raise ValueError(f"Enter a channel name of 1–{limit} UTF-8 bytes.")
    if meshcore:
        if name.startswith("#"):
            if not re.fullmatch(r"#[^\s#]+", name) or secret:
                raise ValueError("Enter a hashtag without spaces or a shared key.")
            settings = sha256(name.encode()).digest()[:16]
        else:
            if not isinstance(secret, str) or not re.fullmatch(r"[0-9a-fA-F]{32}", secret):
                raise ValueError("Enter the 32-character hexadecimal channel key.")
            settings = bytes.fromhex(secret)
    else:
        settings = channel_pb2.ChannelSettings(name=name, psk=channel_key(secret)).SerializeToString(deterministic=True)
    ids, added = store.retain_channels(radio, {None: (name, settings)}, None if meshcore else channel_network_key)
    return {**store.channel_library(radio), "imported": added, "saved_id": ids[None]}


class ChannelLibrary:
    def __init__(self, store, key, device):
        self.store = store
        self.radio = ":".join(key)
        self.meshcore = key[0] == "meshcore"
        self.device = device

    async def capacity(self):
        if self.meshcore:
            result = await self.device.commands.send_device_query()
            count = (result.payload or {}).get("max_channels") if result is not None else None
        else:
            result = await asyncio.to_thread(self.device.run, "send_device_query")
            count = (result.get("data") or {}).get("max_channels")
        if type(count) is not int or not 0 < count <= 256:
            raise RuntimeError("The radio did not report its channel capacity.")
        return count

    async def read(self, slot):
        if not self.meshcore:
            return await asyncio.to_thread(self.device.read_library_slot, slot)
        result = await self.device.commands.get_channel(slot)
        data = (result.payload or {}) if result is not None else {}
        name = data.get("channel_name")
        if result is None or result.type != EventType.CHANNEL_INFO or data.get("channel_idx") != slot or not isinstance(name, str):
            raise RuntimeError(f"The radio did not return channel slot {slot}.")
        secret = data.get("channel_secret")
        restorable = isinstance(secret, bytes) and len(secret) == 16
        # The SDK delivers the key in this response even when its receiver cache is disabled.
        restorable = restorable and len(name.encode()) <= 32
        editable = slot != 0 and (not name or restorable)
        return {"name": name, "editable": editable}, secret if restorable and name else None

    async def retain(self, slots):
        entries = {}
        for slot, (entry, settings) in slots.items():
            if not entry or not entry["name"] or settings is None:
                continue
            name = entry["name"]
            if not self.meshcore:
                proto = channel_pb2.ChannelSettings.FromString(settings)
                name = proto.name or "Unnamed channel"
            entries[slot] = (name, settings)
        if not entries:
            return {}, 0
        ids, added = await asyncio.to_thread(self.store.retain_channels, self.radio, entries,
                                             None if self.meshcore else channel_network_key)
        for slot, channel_id in ids.items():
            slots[slot][0]["id"] = channel_id
        return ids, added

    async def state(self):
        return await asyncio.to_thread(self.store.channel_library, self.radio)

    async def verify_slot(self, slot):
        if type(slot) is not int or not 0 <= slot <= 255:
            raise ValueError("Choose a channel slot from 0 to 255.")
        capacity = await self.capacity()
        if slot >= capacity:
            raise ValueError(f"Choose a slot from 0 to {capacity - 1} on this radio.")
        try:
            entry, settings = await self.read(slot)
        except (OSError, RuntimeError, TimeoutError):
            await asyncio.to_thread(self.store.record_library_slots, self.radio, {slot: None}, capacity, partial=True)
            raise RuntimeError(f"Could not verify slot {slot}. Check the radio connection and try Read slot again.") from None
        await self.retain({slot: (entry, settings)})
        await asyncio.to_thread(self.store.record_library_slots, self.radio, {slot: entry}, capacity, partial=True)
        return await self.state()

    async def scan(self):
        capacity = await self.capacity()
        readbacks = {}
        for slot in range(capacity):
            try:
                readbacks[slot] = await self.read(slot)
            except (OSError, RuntimeError, TimeoutError):
                readbacks[slot] = (None, None)
        ids, added = await self.retain(readbacks)
        slots = {slot: entry for slot, (entry, _) in readbacks.items()}
        await asyncio.to_thread(self.store.record_library_slots, self.radio, slots, capacity)
        return {**await self.state(), "imported": added, "matched": len(set(ids.values())) - added}

    async def write(self, slot, name, settings):
        if not self.meshcore:
            return await asyncio.to_thread(self.device.write_library_slot, slot, name, settings)
        commands = self.device.commands
        if name.startswith("#") and settings != sha256(name.encode()).digest()[:16]:
            # Preserve a key imported from another client even when its channel name starts with #.
            packet = bytes((CommandType.SET_CHANNEL.value, slot)) + name.encode().ljust(32, b"\0") + settings
            result = await commands.send(packet, [EventType.OK, EventType.ERROR])
        else:
            result = await commands.set_channel(slot, name, settings if name else bytes(16))
        if result is None or result.type != EventType.OK:
            raise RuntimeError("The radio did not acknowledge the channel change.")
        return await self.read(slot)

    async def change(self, slot, expected, channel_id=None):
        inventory = await self.state()
        if type(slot) is not int or not 1 <= slot < (inventory["capacity"] or 0):
            raise ValueError("Read the radio slots and choose a secondary slot.")
        cached = inventory["slots"].get(str(slot))
        if (not cached or cached.get("unverified") or not cached["editable"]
                or not isinstance(expected, str) or expected != cached.get("id", "")):
            raise ValueError("The slot changed or is unverified. Read the radio slots before trying again.")
        if channel_id is None:
            if not expected:
                raise ValueError("Choose a loaded channel to unload.")
            name, settings = "", None
        else:
            if not isinstance(channel_id, str) or not re.fullmatch(r"[0-9a-f]{32}", channel_id):
                raise ValueError("Choose a saved channel.")
            name, settings = await asyncio.to_thread(self.store.saved_channel, self.radio, channel_id)
            if channel_id == expected:
                raise ValueError("This channel is already loaded in that slot.")
            if any(index != str(slot) and (entry.get("id") == channel_id or entry.get("name") == name)
                   and not entry.get("unverified")
                   for index, entry in inventory["slots"].items()):
                raise ValueError("A channel with this name is already loaded in another slot.")

        try:
            before, previous_settings = await self.read(slot)
        except (OSError, RuntimeError, TimeoutError):
            await asyncio.to_thread(self.store.record_library_slots, self.radio, {slot: None})
            raise RuntimeError("Could not verify the current slot. Read the radio slots before retrying.") from None
        await self.retain({slot: (before, previous_settings)})
        if not before["editable"] or before.get("id", "") != expected:
            await asyncio.to_thread(self.store.record_library_slots, self.radio, {slot: before})
            raise ValueError("The radio slot changed. Review the slot list before trying again.")
        try:
            after, actual_settings = await self.write(slot, name, settings)
            expected_name = name
            if name and not self.meshcore and not channel_pb2.ChannelSettings.FromString(settings).name:
                expected_name = f"Channel {slot}"
            if after["name"] != expected_name or actual_settings != settings or not after["editable"]:
                raise RuntimeError("The radio returned different channel settings.")
        except (Exception, asyncio.CancelledError) as error:
            await asyncio.to_thread(self.store.record_library_slots, self.radio, {slot: None})
            if isinstance(error, asyncio.CancelledError):
                raise
            raise RuntimeError("The radio did not verify the change. The configurations are saved. Read the radio slots before retrying.") from None
        if channel_id is not None:
            after["id"] = channel_id
        await asyncio.to_thread(self.store.record_library_slots, self.radio, {slot: after}, archived={slot: expected})
        return await self.state()
