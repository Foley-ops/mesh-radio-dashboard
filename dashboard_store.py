# SPDX-License-Identifier: GPL-3.0-only
"""Shared dashboard profiles, preferences, and message journal on this PC."""
from collections import Counter
from contextlib import closing
import json
import sqlite3
import time
from uuid import uuid4


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def inbox_for(state, radio):
    return state["inboxes"].setdefault(radio, {
        "channels": {}, "contacts": {}, "emptySlots": [], "channelScanComplete": False, "messages": []
    })


def message_signature(message):
    return (message.get("channel"), message.get("peer"), message.get("text"),
            message.get("time"), bool(message.get("out")))


class DashboardStore:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # When each MeshCore radio's inbox was last read empty, in milliseconds. A message read later arrived after it.
        self.inbox_empty_at = {}
        initial = {"profiles": {}, "preferences": {}, "inboxes": {}, "migrations": []}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS dashboard (revision INTEGER NOT NULL, value TEXT NOT NULL)")
            db.execute("INSERT INTO dashboard SELECT 0, ? WHERE NOT EXISTS (SELECT 1 FROM dashboard)",
                       (encode(initial),))
            db.execute("CREATE TABLE IF NOT EXISTS scope_resets (radio TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS saved_channels (
                radio TEXT NOT NULL, id TEXT PRIMARY KEY, name TEXT NOT NULL, settings BLOB NOT NULL,
                scope TEXT NOT NULL DEFAULT '', UNIQUE(radio, name, settings)
            )""")

    def backup(self, destination):
        with closing(sqlite3.connect(self.path)) as db, closing(sqlite3.connect(destination)) as copy:
            db.backup(copy)
            if copy.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise RuntimeError("The dashboard backup could not be verified.")

    def snapshot(self, since=None):
        with closing(sqlite3.connect(self.path)) as db:
            revision, raw = db.execute("SELECT revision, value FROM dashboard").fetchone()
        if revision == since:
            return {"revision": revision, "unchanged": True}
        return {"revision": revision, **json.loads(raw)}

    def update(self, edit):
        return self.update_with_db(lambda state, db: edit(state))

    def update_with_db(self, edit):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            revision, raw = db.execute("SELECT revision, value FROM dashboard").fetchone()
            state = json.loads(raw)
            result = edit(state, db)
            updated = encode(state)
            if updated != raw:
                revision += 1
                db.execute("UPDATE dashboard SET revision=?, value=?", (revision, updated))
        return revision, result

    def migrate(self, client, profiles, preferences, inboxes):
        """Import one browser's saved data once. Returns the radios it added."""
        def merge(state):
            if client in state["migrations"]:
                return []
            added = [radio for radio in profiles if radio not in state["profiles"]]
            for radio, label in profiles.items():
                state["profiles"].setdefault(radio, label)
            for key, value in preferences.items():
                state["preferences"].setdefault(key, value)
            for radio, history in inboxes.items():
                target = inbox_for(state, radio)
                if not (target["channels"] or target["emptySlots"]):
                    for key in ("channels", "emptySlots", "channelScanComplete"):
                        if key in history:
                            target[key] = history[key]
                if not target["contacts"]:
                    target["contacts"] = history.get("contacts", {})
                previous = Counter(map(message_signature, target["messages"]))
                encountered = Counter()
                existing_ids = {message["id"] for message in target["messages"]}
                for entry in history.get("messages", []):
                    fingerprint = message_signature(entry)
                    encountered[fingerprint] += 1
                    if entry.get("id") in existing_ids or encountered[fingerprint] <= previous[fingerprint]:
                        continue
                    record = {**entry, "id": uuid4().hex}
                    target["messages"].append(record)
            state["migrations"].append(client)
            return added
        return self.update(merge)[1]

    def set_preferences(self, updates):
        return self.update(lambda state: state["preferences"].update(updates))[0]

    def set_profile(self, radio, label):
        return self.update(lambda state: state["profiles"].update({radio: label}))[0]

    def remove_profile(self, radio):
        """Forget the radio's label. Its messages, channels, library and scope reset stay, so adding it again restores them."""
        return self.update(lambda state: state["profiles"].pop(radio, None))[0]

    def forget_inbox_window(self, radio):
        """Forget when the radio's inbox was last read empty. A new connection can be another radio on the same port."""
        self.inbox_empty_at.pop(radio, None)

    def set_channel_scope(self, radio, slot, name, scope):
        def edit(state):
            history = state["inboxes"].get(radio, {})
            if history.get("channels", {}).get(slot) != name:
                raise ValueError("This channel has changed. Import channels and contacts, then choose its scope again.")
            scopes = history.setdefault("channelScopes", {})
            if scope:
                scopes[slot] = {"name": name, "scope": scope}
            else:
                scopes.pop(slot, None)
        return self.update(edit)[0]

    def channel_scope(self, radio, slot):
        history = self.snapshot()["inboxes"].get(radio, {})
        return history.get("channelScopes", {}).get(str(slot))

    def scope_reset_pending(self, radio):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM scope_resets WHERE radio=?", (radio,)).fetchone() is not None

    def mark_scope_reset(self, radio, pending):
        statement = ("INSERT OR IGNORE INTO scope_resets VALUES (?)" if pending
                     else "DELETE FROM scope_resets WHERE radio=?")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(statement, (radio,))

    def channel_library(self, radio):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN")
            revision, raw = db.execute("SELECT revision, value FROM dashboard").fetchone()
            history = json.loads(raw)["inboxes"].get(radio, {})
            saved = db.execute("SELECT id, name FROM saved_channels WHERE radio=? ORDER BY name COLLATE NOCASE, rowid",
                               (radio,)).fetchall()
        return {"revision": revision, "capacity": history.get("slotCapacity"), "slots": history.get("librarySlots", {}),
                "checked_at": history.get("libraryCheckedAt"),
                "saved": [{"id": channel_id, "name": name} for channel_id, name in saved]}

    def saved_channel(self, radio, channel_id):
        with closing(sqlite3.connect(self.path)) as db:
            found = db.execute("SELECT name, settings FROM saved_channels WHERE radio=? AND id=?",
                               (radio, channel_id)).fetchone()
        if found is None:
            raise ValueError("Choose a saved channel for this radio.")
        return found

    def retain_channels(self, radio, entries, network_key=None):
        """Keep channel settings in a separate table that never enters the dashboard snapshot."""
        def keep(state, db):
            history = inbox_for(state, radio)
            known = history.get("librarySlots", {})
            scopes = history.get("channelScopes", {})
            ids = {}
            added = 0
            for slot, (name, settings) in entries.items():
                index = str(slot)
                known_id = known.get(index, {}).get("id")
                if network_key is None:
                    matching = db.execute("SELECT id, settings FROM saved_channels WHERE radio=? AND name=? AND settings=?",
                                          (radio, name, settings)).fetchall()
                else:
                    key = network_key(settings)
                    candidates = db.execute("SELECT id, settings FROM saved_channels WHERE radio=? AND name=? ORDER BY rowid",
                                            (radio, name)).fetchall()
                    matching = [(candidate_id, saved) for candidate_id, saved in candidates if network_key(saved) == key]
                if matching:
                    exact = next((row for row in matching if row[1] == settings), None)
                    same_slot = next((row for row in matching if row[0] == known_id), None)
                    channel_id, saved = exact or same_slot or matching[0]
                    if slot is not None and saved != settings:
                        db.execute("UPDATE saved_channels SET settings=? WHERE id=?", (settings, channel_id))
                else:
                    channel_id = uuid4().hex
                    db.execute("INSERT INTO saved_channels (radio, id, name, settings) VALUES (?, ?, ?, ?)",
                               (radio, channel_id, name, settings))
                    added += 1
                if slot is not None and (known_id == channel_id or (
                        known_id is None and history["channels"].get(index) == name)):
                    db.execute("UPDATE saved_channels SET scope=? WHERE id=?",
                               (scopes.get(index, {}).get("scope", ""), channel_id))
                ids[slot] = channel_id
            if added:
                history["savedChannelCount"] = history.get("savedChannelCount", 0) + added
            return ids, added
        return self.update_with_db(keep)[1]

    def verify_channel_destination(self, radio, slot, name, channel_id):
        history = self.snapshot()["inboxes"].get(radio, {})
        index = str(slot)
        entry = history.get("librarySlots", {}).get(index)
        current = history.get("channels", {}).get(index)
        if (entry and (entry.get("unverified") or entry["name"] != name)
                or current is not None and current != name
                or slot in history.get("emptySlots", [])
                or channel_id is not None and (entry or {}).get("id") != channel_id):
            raise ValueError("The channel in this slot changed. Refresh the channel list and choose a destination before sending.")

    def record_library_slots(self, radio, slots, capacity=None, *, archived=None, partial=False):
        """Record slot read-back without clearing other rows during a partial check."""
        def save(state, db):
            history = inbox_for(state, radio)
            recorded = history.setdefault("librarySlots", {})
            scopes = history.setdefault("channelScopes", {})
            if capacity is not None:
                history["slotCapacity"] = capacity
                for index in list(recorded):
                    if int(index) >= capacity or (not partial and int(index) not in slots):
                        recorded.pop(index)
                if partial:
                    history["emptySlots"] = [slot for slot in history["emptySlots"] if slot < capacity]
                else:
                    history["libraryCheckedAt"] = int(time.time() * 1000)
                    history["emptySlots"] = []
            for slot, entry in slots.items():
                index = str(slot)
                previous = recorded.pop(index, {})
                previous_name = history["channels"].get(index, "")
                history["emptySlots"] = [empty for empty in history["emptySlots"] if empty != slot]
                if entry is None:
                    recorded[index] = {**previous, "unverified": True}
                    continue
                recorded[index] = entry
                name, channel_id = entry["name"], entry.get("id")
                previous_id = (archived or {}).get(slot, previous.get("id"))
                changed = name != previous_name or (previous_id is not None and previous_id != channel_id)
                if changed:
                    scopes.pop(index, None)
                    if previous_name:
                        archive = {"id": previous_id or uuid4().hex, "name": previous_name}
                        for message in history["messages"]:
                            if message.get("channel") == slot and not message.get("removedChannel"):
                                message["removedChannel"] = archive
                if channel_id:
                    scope, = db.execute("SELECT scope FROM saved_channels WHERE radio=? AND id=?",
                                        (radio, channel_id)).fetchone()
                    if changed and scope:
                        scopes[index] = {"name": name, "scope": scope}
                    for message in history["messages"]:
                        if (message.get("removedChannel") or {}).get("id") == channel_id:
                            message.pop("removedChannel")
                            message["channel"] = slot
                if name:
                    history["channels"][index] = name
                else:
                    history["channels"].pop(index, None)
                    history["emptySlots"].append(slot)
            limit = history.get("slotCapacity", 256)
            history["channels"] = {index: name for index, name in history["channels"].items() if int(index) < limit}
            history["channelScopes"] = {index: scope for index, scope in scopes.items() if index in history["channels"]}
            history["emptySlots"].sort()
            history["channelScanComplete"] = len(recorded) == limit and not any(
                entry.get("unverified") for entry in recorded.values()
            )
        return self.update_with_db(save)[0]

    def record_radio_result(self, radio, action, args, result):
        """Journal a successful radio operation before returning its HTTP response."""
        data = result.get("data") or {}
        event = result.get("event")
        if action == "get_msg" and event == "no_more_messages" and radio.startswith("meshcore:"):
            self.inbox_empty_at[radio] = int(time.time() * 1000)
        if action == "get_msg" and event in {"channel_message", "contact_message"}:
            timestamp = data.get("sender_timestamp")
            now = int(time.time() * 1000)
            record = {
                "channel": data.get("channel_idx"), "peer": data.get("pubkey_prefix"),
                "text": data.get("text") or "", "time": timestamp * 1000 if timestamp else now,
                "hops": data.get("hops"), "directRoute": data.get("directRoute"),
                # It arrived after the radio's inbox was last read empty. A room server sends its saved posts when you
                # log in, so those can be older.
                "waitingSince": self.inbox_empty_at.get(radio) if data.get("txt_type") != 2 else None,
                # The sender's clock can be wrong. Keep when this dashboard read the message.
                "receivedAt": now if radio.startswith("meshcore:") else None,
                # A room server post names its author by the first 4 bytes of their public key.
                "author": data.get("signature") if data.get("txt_type") == 2 else None
            }
        elif (action == "send_msg" and event == "message_sent") or (action == "send_chan_msg" and event == "command_ok"):
            destination = args.get("dst")
            if isinstance(destination, dict):
                destination = destination.get("public_key")
            record = {"channel": args.get("chan"), "peer": destination, "text": args["msg"],
                      "time": int(time.time() * 1000), "out": True}
        else:
            record = None

        if record is not None:
            record = {key: value for key, value in record.items() if value is not None}
        archive = {"id": uuid4().hex, "name": args["channel_name"]} if action == "remove_channel" and event == "command_ok" else None
        device = result.get("send_device_query", result)
        capacity = (device.get("data") or {}).get("max_channels")
        names = []
        if action in {"overview", "send_appstart"}:
            identity = result.get("send_appstart", result).get("data") or {}
            names = list(dict.fromkeys(
                name.strip() for key in ("name", "adv_name", "short_name")
                if isinstance(name := identity.get(key), str) and name.strip()
            ))
        slot_update = (action == "get_channel" and event == "channel_info") or (
            action in {"set_channel", "remove_channel"} and event == "command_ok")
        contacts_update = action == "get_contacts" and event == "contacts"
        contact_import = action == "import_meshcore_contact" and event == "meshcore_contact"
        if record is None and not slot_update and not contacts_update and not contact_import and capacity is None and not names:
            return result
        retired = {}

        def save(state):
            history = inbox_for(state, radio)
            if record is not None:
                record["id"] = uuid4().hex
                history["messages"].append(record)
            if contacts_update:
                history["contacts"] = {
                    key: entry.get("adv_name") or key[:12] for key, entry in data.items()
                }
            if contact_import:
                history["contacts"][data["public_key"]] = data["name"]
            if names:
                history["ownNames"] = names
            if type(capacity) is int and 0 < capacity <= 256:
                history["slotCapacity"] = capacity
            if slot_update:
                slot = data.get("channel_idx", args.get("channel_idx"))
                name = "" if archive is not None else data.get("channel_name", args.get("channel_name"))
                if type(slot) is int and isinstance(name, str):
                    index = str(slot)
                    known = history.get("librarySlots", {})
                    loaded = known.get(index, {})
                    previous = history["channels"].get(index)
                    label = archive
                    if label is None and previous and previous != name:
                        # The slot now holds a different channel. Keep the old conversation apart from it.
                        label = retired["channel"] = {"id": uuid4().hex, "name": previous}
                    if label is not None and loaded.get("id") and loaded.get("name") == label["name"]:
                        # Use the saved channel's id, so loading it from the library restores this conversation.
                        label["id"] = loaded["id"]
                    if action != "get_channel" or loaded.get("name") != name:
                        known.pop(index, None)
                    if not name or previous != name:
                        history.get("channelScopes", {}).pop(index, None)
                    history["emptySlots"] = [i for i in history["emptySlots"] if i != slot]
                    if name:
                        history["channels"][str(slot)] = name
                    else:
                        history["channels"].pop(str(slot), None)
                        history["emptySlots"].append(slot)
                        history["emptySlots"].sort()
                    if label is not None:
                        for message in history["messages"]:
                            if message.get("channel") == slot and not message.get("removedChannel"):
                                message["removedChannel"] = label
            if "slotCapacity" in history:
                limit = history["slotCapacity"]
                if "librarySlots" in history:
                    history["librarySlots"] = {i: entry for i, entry in history["librarySlots"].items() if int(i) < limit}
                history["channels"] = {i: n for i, n in history["channels"].items() if int(i) < limit}
                if "channelScopes" in history:
                    history["channelScopes"] = {i: setting for i, setting in history["channelScopes"].items()
                                                if i in history["channels"]}
                history["emptySlots"] = [i for i in history["emptySlots"] if i < limit]
                history["channelScanComplete"] = len(history["channels"]) + len(history["emptySlots"]) == limit

        revision, _ = self.update(save)
        response = {**result, "dashboard_revision": revision}
        if record is not None:
            response["saved_message"] = record
        if archive is not None:
            response["removed_channel"] = archive
        if retired:
            response["archived_channel"] = retired["channel"]
        return response

