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
        initial = {"profiles": {}, "preferences": {}, "inboxes": {}, "migrations": []}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS dashboard (revision INTEGER NOT NULL, value TEXT NOT NULL)")
            db.execute("INSERT INTO dashboard SELECT 0, ? WHERE NOT EXISTS (SELECT 1 FROM dashboard)",
                       (encode(initial),))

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
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            revision, raw = db.execute("SELECT revision, value FROM dashboard").fetchone()
            state = json.loads(raw)
            result = edit(state)
            updated = encode(state)
            if updated != raw:
                revision += 1
                db.execute("UPDATE dashboard SET revision=?, value=?", (revision, updated))
        return revision, result

    def migrate(self, client, profiles, preferences, inboxes):
        def merge(state):
            if client in state["migrations"]:
                return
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
        return self.update(merge)[0]

    def set_preferences(self, updates):
        return self.update(lambda state: state["preferences"].update(updates))[0]

    def set_profile(self, radio, label):
        return self.update(lambda state: state["profiles"].update({radio: label}))[0]

    def record_radio_result(self, radio, action, args, result):
        """Journal a successful radio operation before returning its HTTP response."""
        data = result.get("data") or {}
        event = result.get("event")
        if action == "get_msg" and event in {"channel_message", "contact_message"}:
            timestamp = data.get("sender_timestamp")
            record = {
                "channel": data.get("channel_idx"), "peer": data.get("pubkey_prefix"),
                "text": data.get("text") or "", "time": timestamp * 1000 if timestamp else int(time.time() * 1000),
                "hops": data.get("hops"), "directRoute": data.get("directRoute")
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
        if record is None and not slot_update and not contacts_update and capacity is None and not names:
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
            if names:
                history["ownNames"] = names
            if type(capacity) is int and 0 < capacity <= 256:
                history["slotCapacity"] = capacity
            if slot_update:
                slot = data.get("channel_idx", args.get("channel_idx"))
                name = "" if archive is not None else data.get("channel_name", args.get("channel_name"))
                if type(slot) is int and isinstance(name, str):
                    previous = history["channels"].get(str(slot))
                    label = archive
                    if label is None and previous and previous != name:
                        # The slot now holds a different channel. Keep the old conversation apart from it.
                        label = retired["channel"] = {"id": uuid4().hex, "name": previous}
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
                history["channels"] = {i: n for i, n in history["channels"].items() if int(i) < limit}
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

