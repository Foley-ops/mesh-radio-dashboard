# SPDX-License-Identifier: GPL-3.0-only
"""Import shared MeshCore identities without transmitting an advertisement."""
import re
from urllib.parse import parse_qs, urlsplit

from Crypto.Signature import eddsa
from meshcore.events import EventType


PUBLIC_KEY = re.compile(r"[0-9a-fA-F]{64}")
COMPANION = 1
INVALID_CONTACT = "Paste a MeshCore contact link or a full 64-digit hexadecimal public key."
COMPANION_ONLY = "Choose a MeshCore companion contact for direct messages."


def signed_contact(uri):
    # Exported contact cards use a flood advert. The path, if present, precedes its payload.
    if not re.fullmatch(r"(?:[0-9a-fA-F]{2}){103,198}", uri):
        raise ValueError(INVALID_CONTACT)
    packet = bytes.fromhex(uri)
    hash_size = (packet[1] >> 6) + 1
    path_bytes = (packet[1] & 63) * hash_size
    payload = packet[2 + path_bytes:]
    if packet[0] != 0x11 or hash_size > 3 or path_bytes > 64 or not 101 <= len(payload) <= 132:
        raise ValueError("This link has an invalid MeshCore contact card.")

    public_key, app_data = payload[:32], payload[100:]
    try:
        identity = eddsa.import_public_key(public_key)
        if (identity.pointQ * 8).is_point_at_infinity():
            raise ValueError("Small-order key")
        eddsa.new(identity, "rfc8032").verify(payload[:36] + app_data, payload[36:100])
    except ValueError:
        raise ValueError("This MeshCore contact card has an invalid signature.") from None
    flags = app_data[0]
    if flags & 0x0F != COMPANION:
        raise ValueError(COMPANION_ONLY)
    name_offset = 1 + (8 if flags & 0x10 else 0) + (2 if flags & 0x20 else 0) + (2 if flags & 0x40 else 0)
    if len(app_data) < name_offset:
        raise ValueError("This MeshCore contact card is incomplete.")
    name = app_data[name_offset:].decode("utf-8", errors="ignore") if flags & 0x80 else ""
    return public_key.hex(), name


def parse_contact(contact, name=""):
    if not isinstance(contact, str) or len(contact) > 2048:
        raise ValueError(INVALID_CONTACT)
    contact = contact.strip()
    if PUBLIC_KEY.fullmatch(contact):
        public_key = contact.lower()
    else:
        if any(ord(char) < 32 or ord(char) == 127 for char in contact):
            raise ValueError(INVALID_CONTACT)
        try:
            uri = urlsplit(contact)
        except ValueError:
            raise ValueError(INVALID_CONTACT) from None
        if uri.scheme != "meshcore" or uri.fragment:
            raise ValueError(INVALID_CONTACT)
        if uri.netloc.lower() == "contact" and uri.path == "/add":
            if re.search(r"%(?![0-9a-fA-F]{2})", uri.query):
                raise ValueError(INVALID_CONTACT)
            try:
                fields = parse_qs(uri.query, keep_blank_values=True, errors="strict", max_num_fields=12)
            except ValueError:
                raise ValueError(INVALID_CONTACT) from None
            keys = fields.get("public_key", [])
            names = fields.get("name", [""])
            types = fields.get("type", ["1"])
            if len(keys) != 1 or not PUBLIC_KEY.fullmatch(keys[0]) or len(names) != 1 or len(types) != 1:
                raise ValueError(INVALID_CONTACT)
            if types[0] != "1":
                raise ValueError(COMPANION_ONLY)
            public_key, name = keys[0].lower(), names[0]
        elif not uri.path and not uri.query:
            public_key, name = signed_contact(uri.netloc)
        else:
            raise ValueError(INVALID_CONTACT)

    if not isinstance(name, str) or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError("Enter a contact name on one line.")
    # Names are 32 bytes on the radio, including the terminating zero byte.
    try:
        name = name.strip().encode("utf-8")[:31].decode("utf-8", errors="ignore").rstrip()
    except UnicodeEncodeError:
        raise ValueError("Enter a valid contact name.") from None
    return {
        "public_key": public_key, "type": COMPANION, "flags": 0,
        "out_path": "", "out_path_len": -1, "out_path_hash_mode": -1,
        "adv_name": name or f"Contact {public_key[:12]}",
        # Let the radio learn the location and routing from later adverts.
        "last_advert": 0, "adv_lat": 0, "adv_lon": 0,
    }


async def save_contact(device, contact):
    key = contact["public_key"]
    commands = device.commands
    self_info = device.self_info
    if not self_info.get("public_key"):
        reply = await commands.send_appstart()
        if reply is None or reply.type != EventType.SELF_INFO or not reply.payload.get("public_key"):
            raise RuntimeError("Could not read this MeshCore radio’s identity. Connect and try again.")
        self_info = reply.payload
    if self_info["public_key"] == key:
        raise ValueError("Choose someone else’s public key to start a direct message.")

    result = await commands.get_contacts()
    if result is None or result.type != EventType.CONTACTS or not isinstance(result.payload, dict):
        raise RuntimeError("Could not read contacts from the MeshCore radio. Check its connection and try again.")
    contacts = result.payload
    # The pinned SDK holds the count from CONTACT_START separately from CONTACTS.
    if len(contacts) != device._reader.contact_nb:
        raise RuntimeError("The MeshCore contact list was incomplete. Try again before adding a contact.")
    # The companion send command matches a 6-byte prefix, so the full key must identify one target.
    if any(saved != key and saved.startswith(key[:12]) for saved in contacts):
        raise ValueError("This key shares a prefix with another radio contact. MeshCore cannot reliably distinguish them for direct messages.")
    saved = contacts.get(key)
    existing = saved is not None
    if not existing:
        info = await commands.send_device_query()
        if info is None or info.type != EventType.DEVICE_INFO:
            raise RuntimeError("Could not read the MeshCore radio’s contact capacity. Check its connection and try again.")
        capacity = info.payload.get("max_contacts")
        if capacity and len(contacts) >= capacity:
            raise RuntimeError("The MeshCore contact list is full. Free a contact slot and try again.")
        result = await commands.add_contact(contact)
        if result is not None and result.type == EventType.ERROR and result.payload.get("error_code") == 3:
            raise RuntimeError("The MeshCore contact list is full. Free a contact slot and try again.")
        # Read back even if the reply was lost. A retry will preserve a contact that was saved.
        verified = await commands.get_contact_by_key(bytes.fromhex(key))
        if verified is not None and verified.type == EventType.NEXT_CONTACT and verified.payload.get("public_key") == key:
            saved = verified.payload
        else:
            verified = await commands.get_contacts()
            if verified is not None and verified.type == EventType.CONTACTS:
                saved = verified.payload.get(key)
        if saved is None:
            raise RuntimeError("The MeshCore radio did not confirm the contact was saved. Try again when it is connected.")
    if saved.get("type") != COMPANION:
        raise ValueError(COMPANION_ONLY)
    return {"public_key": key, "name": saved.get("adv_name") or key[:12], "existing": existing}
