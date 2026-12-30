# SPDX-License-Identifier: GPL-3.0-only
"""Shared dashboard profiles, preferences, and message journal on this PC."""
from collections import Counter
from contextlib import closing
import json
import math
import re
import sqlite3
import time
from uuid import uuid4

from radio_weather import ENVIRONMENT_FIELDS, valid_metrics


SELECTED_RADIO = "radio.dashboard.selected"
CONNECTION_EVENTS = {"connected", "reconnected", "lost", "failed", "disconnected", "removed"}
CONNECTION_HISTORY_RETENTION = 1000
CONNECTION_HISTORY_LIMIT = 200
TELEMETRY_BUCKET_MS = 30_000
TELEMETRY_RETENTION_MINUTES = 24 * 60
TRACKER_ID = re.compile(r"(?:meshcore:[a-f0-9]{64}|meshtastic:![a-f0-9]{8})", re.ASCII | re.IGNORECASE)
TRACKER_SOURCES = {"meshcore": "meshcore_advert", "meshtastic": "meshtastic_position"}
TRACKING_HISTORY_LIMIT = 3000
DAY_SECONDS = 86_400


def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def tracking_id(value):
    if not isinstance(value, str) or TRACKER_ID.fullmatch(value) is None:
        raise ValueError("Choose a MeshCore or Meshtastic tracker with a valid node ID.")
    return value.lower()


def tracking_number(value, low, high):
    return type(value) in (int, float) and low <= value <= high


def tracking_time(value):
    if not tracking_number(value, 1, 8_640_000_000_000):
        raise ValueError("Tracking reports require a valid timestamp.")
    return value


def tracking_point(tracker_id, point, receiver):
    if not isinstance(point, dict):
        raise ValueError("Tracking reports require a position.")
    lat, lon = point.get("lat"), point.get("lon")
    if not tracking_number(lat, -90, 90) or not tracking_number(lon, -180, 180) or (lat, lon) == (0, 0):
        raise ValueError("Tracking reports require valid latitude and longitude.")
    protocol, _ = tracker_id.split(":", 1)
    source, report_id = point.get("source"), point.get("report_id")
    if source not in ("cached", TRACKER_SOURCES[protocol]):
        raise ValueError("The position source does not match the tracker firmware.")
    if not isinstance(report_id, str) or not report_id or len(report_id) > 256:
        raise ValueError("Tracking reports require a valid report ID.")
    if not isinstance(receiver, str) or not receiver or len(receiver) > 256:
        raise ValueError("Tracking reports require a receiving radio.")
    data = {
        "report_id": report_id, "lat": lat, "lon": lon, "source": source,
        "timestamp": tracking_time(point.get("timestamp")),
        "received_at": tracking_time(point.get("received_at")),
        "receivers": [receiver],
    }
    for field, low, high in (
        ("accuracy_m", 0, 40_100_000), ("altitude_m", -100_000, 1_000_000), ("speed_mps", 0, 10_000),
    ):
        value = point.get(field)
        if tracking_number(value, low, high):
            data[field] = value
    if type(point.get("fix_time_known")) is bool:
        data["fix_time_known"] = point["fix_time_known"]
    return data


def inbox_for(state, radio):
    return state["inboxes"].setdefault(radio, {
        "channels": {}, "contacts": {}, "emptySlots": [], "channelScanComplete": False, "messages": []
    })


def message_signature(message):
    return (message.get("channel"), message.get("peer"), message.get("text"),
            message.get("time"), bool(message.get("out")), message.get("room"), message.get("roomAuthor"))


def overview_metrics(radio, result):
    """Keep the radio's measured fields and drop absent or unsuccessful readings."""
    def stats(section):
        reply = result.get("get_" + section)
        if isinstance(reply, dict) and reply.get("event") == section and isinstance(reply.get("data"), dict):
            return reply["data"]
        return {}

    def finite(value):
        return type(value) is int or (type(value) is float and math.isfinite(value))

    radio_stats = stats("stats_radio")
    core = stats("stats_core")
    meshcore = radio.startswith("meshcore:")
    if not (meshcore or radio.startswith("meshtastic:")):
        return {}

    readings = {}
    utilization = radio_stats.get("channel_utilization")
    if finite(utilization) and 0 <= utilization <= 100:
        readings["channel_utilization"] = utilization

    received = stats("stats_packets").get("recv")
    rssi = radio_stats.get("last_rssi")
    if received != 0 and finite(rssi) and rssi != 0:
        readings["rssi"] = rssi
    snr = radio_stats.get("last_snr")
    if ("rssi" in readings or (meshcore and type(received) is int and received > 0)) and finite(snr):
        readings["snr"] = snr
    if not meshcore:
        airtime = core.get("tx_air_utilization")
        if finite(airtime) and 0 <= airtime <= 100:
            readings["air_util_tx"] = airtime
        return readings

    if type(received) is int and received >= 0:
        readings["received"] = received
        uptime = core.get("uptime_secs")
        if type(uptime) is int and uptime >= 0:
            readings["uptime_secs"] = uptime
    noise = radio_stats.get("noise_floor")
    if finite(noise) and noise != 0:
        readings["noise_floor"] = noise
    return readings


class DashboardStore:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        # The names of radios removed since startup. A connection attempt can still end after its radio is removed.
        self.removed_labels = {}
        self._tracking_purge_at = 0
        self._weather_purge_at = 0
        initial = {"profiles": {}, "preferences": {}, "inboxes": {}, "migrations": []}
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS dashboard (revision INTEGER NOT NULL, value TEXT NOT NULL)")
            db.execute("INSERT INTO dashboard SELECT 0, ? WHERE NOT EXISTS (SELECT 1 FROM dashboard)",
                       (encode(initial),))
            db.execute("CREATE TABLE IF NOT EXISTS removed_profiles (radio TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE IF NOT EXISTS scope_resets (radio TEXT PRIMARY KEY)")
            db.execute("""CREATE TABLE IF NOT EXISTS saved_channels (
                radio TEXT NOT NULL, id TEXT PRIMARY KEY, name TEXT NOT NULL, settings BLOB NOT NULL,
                scope TEXT NOT NULL DEFAULT '', UNIQUE(radio, name, settings)
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS connection_history (
                id INTEGER PRIMARY KEY, radio TEXT NOT NULL, label TEXT NOT NULL,
                event TEXT NOT NULL, detail TEXT NOT NULL, time INTEGER NOT NULL
            )""")
            db.execute("CREATE INDEX IF NOT EXISTS connection_history_time ON connection_history (time DESC, id DESC)")
            db.execute("""CREATE TABLE IF NOT EXISTS radio_telemetry (
                radio TEXT NOT NULL, bucket INTEGER NOT NULL, time INTEGER NOT NULL, data TEXT NOT NULL,
                PRIMARY KEY (radio, bucket)
            ) WITHOUT ROWID""")
            db.execute("CREATE INDEX IF NOT EXISTS radio_telemetry_time ON radio_telemetry (time)")
            db.execute("""CREATE TABLE IF NOT EXISTS weather_nodes (
                id TEXT PRIMARY KEY, label TEXT, last_heard REAL NOT NULL, last_reading REAL,
                latest TEXT NOT NULL
            ) WITHOUT ROWID""")
            db.execute("""CREATE TABLE IF NOT EXISTS weather_reports (
                node_id TEXT NOT NULL, report_id TEXT NOT NULL, timestamp REAL NOT NULL, metrics TEXT NOT NULL,
                PRIMARY KEY (node_id, report_id)
            ) WITHOUT ROWID""")
            db.execute("CREATE INDEX IF NOT EXISTS weather_report_time ON weather_reports (node_id, timestamp)")
            db.execute("CREATE INDEX IF NOT EXISTS weather_retention_time ON weather_reports (timestamp)")
            db.execute("""CREATE TABLE IF NOT EXISTS watched_trackers (
                id TEXT PRIMARY KEY, label TEXT NOT NULL, stale_minutes INTEGER NOT NULL,
                retention_days INTEGER NOT NULL, last_heard REAL, battery_percent INTEGER, battery_at REAL
            ) WITHOUT ROWID""")
            tracker_columns = {entry[1] for entry in db.execute("PRAGMA table_info(watched_trackers)")}
            if "battery_percent" not in tracker_columns:
                db.execute("ALTER TABLE watched_trackers ADD COLUMN battery_percent INTEGER")
            if "battery_at" not in tracker_columns:
                db.execute("ALTER TABLE watched_trackers ADD COLUMN battery_at REAL")
            db.execute("""CREATE TABLE IF NOT EXISTS tracking_positions (
                tracker_id TEXT NOT NULL, report_id TEXT NOT NULL, timestamp REAL NOT NULL,
                received_at REAL NOT NULL, source TEXT NOT NULL, point TEXT NOT NULL,
                PRIMARY KEY (tracker_id, report_id)
            ) WITHOUT ROWID""")
            db.execute("""CREATE INDEX IF NOT EXISTS tracking_positions_time
                ON tracking_positions (tracker_id, timestamp DESC, received_at DESC, report_id DESC)""")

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
        def merge(state, db):
            if client in state["migrations"]:
                return
            removed = {radio for radio, in db.execute("SELECT radio FROM removed_profiles")}
            for radio, label in profiles.items():
                if radio not in removed:
                    state["profiles"].setdefault(radio, label)
            for key, value in preferences.items():
                if key != SELECTED_RADIO or value not in removed:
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
        return self.update_with_db(merge)[0]

    def set_preferences(self, updates):
        def edit(state, db):
            selected = updates.get(SELECTED_RADIO)
            if selected is not None and self._profile_removed(db, selected):
                state["preferences"].update({key: value for key, value in updates.items() if key != SELECTED_RADIO})
            else:
                state["preferences"].update(updates)
        return self.update_with_db(edit)[0]

    def set_profile(self, radio, label):
        def edit(state, db):
            if radio not in state["profiles"]:
                state.setdefault("pending_channel_imports", []).append(radio)
            state["profiles"][radio] = label
            db.execute("DELETE FROM removed_profiles WHERE radio=?", (radio,))
        return self.update_with_db(edit)[0]

    def channel_import_pending(self, radio):
        return radio in self.snapshot().get("pending_channel_imports", [])

    @staticmethod
    def _profile_removed(db, radio):
        return db.execute("SELECT 1 FROM removed_profiles WHERE radio=?", (radio,)).fetchone() is not None

    def is_profile_removed(self, radio):
        with closing(sqlite3.connect(self.path)) as db:
            return self._profile_removed(db, radio)

    def record_connection_event(self, radio, event, detail="", *, occurred_at=None):
        """Keep a bounded chronological log separate from the shared dashboard snapshot."""
        if event not in CONNECTION_EVENTS:
            raise ValueError("Unknown connection event.")
        timestamp = time.time_ns() // 1_000_000 if occurred_at is None else occurred_at
        detail = " ".join(detail.split())[:500]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            raw, = db.execute("SELECT value FROM dashboard").fetchone()
            prior = db.execute("""SELECT label, event, detail, time FROM connection_history
                WHERE radio=? ORDER BY time DESC, id DESC LIMIT 1""", (radio,)).fetchone()
            label = (json.loads(raw)["profiles"].get(radio) or self.removed_labels.get(radio)
                     or (prior[0] if prior else radio))
            # Background reads may keep trying an unavailable radio. Keep one recent entry for the same failure.
            if (event == "failed" and prior and prior[:3] == (label, event, detail)
                    and 0 <= timestamp - prior[3] < 60_000):
                return
            db.execute("INSERT INTO connection_history (radio, label, event, detail, time) VALUES (?, ?, ?, ?, ?)",
                       (radio, label, event, detail, timestamp))
            db.execute("""DELETE FROM connection_history WHERE id IN (
                SELECT id FROM connection_history ORDER BY time DESC, id DESC LIMIT -1 OFFSET ?
            )""", (CONNECTION_HISTORY_RETENTION,))

    def connection_history(self, radio=None):
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            if radio is None:
                rows = db.execute("SELECT * FROM connection_history ORDER BY time DESC, id DESC LIMIT ?",
                                  (CONNECTION_HISTORY_LIMIT,))
            else:
                rows = db.execute("""SELECT * FROM connection_history WHERE radio=?
                    ORDER BY time DESC, id DESC LIMIT ?""", (radio, CONNECTION_HISTORY_LIMIT))
            return [dict(row) for row in rows]

    def _record_telemetry(self, radio, readings):
        stamp = time.time_ns() // 1_000_000
        bucket = stamp // TELEMETRY_BUCKET_MS
        cutoff = stamp - TELEMETRY_RETENTION_MINUTES * 60_000
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._profile_removed(db, radio):
                return
            db.execute("""INSERT INTO radio_telemetry (radio, bucket, time, data) VALUES (?, ?, ?, ?)
                ON CONFLICT (radio, bucket) DO UPDATE SET time=excluded.time, data=excluded.data
                WHERE excluded.time >= radio_telemetry.time""", (radio, bucket, stamp, encode(readings)))
            db.execute("DELETE FROM radio_telemetry WHERE time < ?", (cutoff,))

    def telemetry_history(self, radio, minutes, *, now=None):
        """Return measured samples for one radio, ordered by their actual observation time."""
        if type(minutes) is not int or not 1 <= minutes <= TELEMETRY_RETENTION_MINUTES:
            raise ValueError("Choose a telemetry window from 1 to 1440 minutes.")
        end = time.time_ns() // 1_000_000 if now is None else now
        start = end - minutes * 60_000
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("""SELECT time, data FROM radio_telemetry
                WHERE radio=? AND bucket BETWEEN ? AND ? AND time BETWEEN ? AND ? ORDER BY bucket""",
                (radio, start // TELEMETRY_BUCKET_MS, end // TELEMETRY_BUCKET_MS, start, end))
            return [{"time": stamp, **json.loads(data)} for stamp, data in rows]

    def record_weather(self, report):
        if report is None:
            return
        node_id = tracking_id(report["id"])
        metrics = valid_metrics(report.get("metrics"))
        if not metrics:
            return
        stamp, heard = tracking_time(report["timestamp"]), tracking_time(report["received_at"])
        reading = stamp if metrics.keys() & ENVIRONMENT_FIELDS else None
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT label, last_heard, last_reading, latest FROM weather_nodes WHERE id=?",
                             (node_id,)).fetchone()
            label, last_heard, last_reading, latest = row if row else (None, 0, None, "{}")
            if db.execute("SELECT 1 FROM weather_reports WHERE node_id=? AND report_id=?",
                          (node_id, report["report_id"])).fetchone():
                db.execute("UPDATE weather_nodes SET last_heard=MAX(last_heard, ?) WHERE id=?", (heard, node_id))
                return
            latest = json.loads(latest)
            for field, value in metrics.items():
                if field not in latest or stamp >= latest[field]["timestamp"]:
                    latest[field] = {"value": value, "timestamp": stamp}
            if reading is not None:
                last_reading = max(last_reading or 0, reading)
            if report.get("label") and heard >= last_heard:
                label = report["label"]
            db.execute("""INSERT INTO weather_nodes VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET label=excluded.label, last_heard=excluded.last_heard,
                last_reading=excluded.last_reading, latest=excluded.latest""",
                (node_id, label, max(last_heard, heard), last_reading, encode(latest)))
            db.execute("INSERT OR IGNORE INTO weather_reports VALUES (?, ?, ?, ?)",
                       (node_id, report["report_id"], stamp, encode(metrics)))
            db.execute("DELETE FROM weather_reports WHERE node_id=? AND timestamp < ?",
                       (node_id, time.time() - 30 * DAY_SECONDS))

    def weather_snapshot(self, hours=24, *, include_history=True):
        if type(hours) is not int or hours not in (24, 168, 720):
            raise ValueError("Choose a weather history range of 24 hours, 7 days, or 30 days.")
        now = time.time()
        cutoff = now - hours * 3600
        if now >= self._weather_purge_at:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("DELETE FROM weather_reports WHERE timestamp < ?", (now - 30 * DAY_SECONDS,))
            self._weather_purge_at = now + 3600
        nodes = []
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN")
            for node_id, label, heard, reading, latest in db.execute("""SELECT id, label, last_heard,
                last_reading, latest FROM weather_nodes WHERE last_reading IS NOT NULL ORDER BY label, id"""):
                protocol, identifier = node_id.split(":", 1)
                row = {"id": node_id, "protocol": protocol, "node_id": identifier,
                       "label": label or identifier[:12], "last_heard": heard, "last_reading": reading,
                       "latest": json.loads(latest), "history": []}
                if include_history:
                    count, = db.execute("SELECT COUNT(*) FROM weather_reports WHERE node_id=? AND timestamp>=?",
                                        (node_id, cutoff)).fetchone()
                    if count > 20000:
                        # Sample evenly across the full selected range while including the first and last reports.
                        entries = db.execute("""WITH numbered AS (
                            SELECT timestamp, metrics, ROW_NUMBER() OVER (ORDER BY timestamp, report_id) AS n
                            FROM weather_reports WHERE node_id=? AND timestamp>=?)
                            SELECT timestamp, metrics FROM numbered WHERE n=1 OR n=? OR n%?=0 ORDER BY n""",
                            (node_id, cutoff, count, math.ceil(count / 20000))).fetchall()
                    else:
                        entries = db.execute("""SELECT timestamp, metrics FROM weather_reports WHERE node_id=?
                            AND timestamp>=? ORDER BY timestamp, report_id""", (node_id, cutoff)).fetchall()
                    row["history"] = [{"timestamp": stamp, "metrics": json.loads(metrics)} for stamp, metrics in entries]
                    row["history_sampled"] = count > 20000
                nodes.append(row)
        return {"nodes": nodes}

    def save_tracker(self, tracker_id, label, stale_minutes=15, retention_days=7):
        tracker_id = tracking_id(tracker_id)
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 120:
            raise ValueError("Enter a tracker name up to 120 characters.")
        if type(stale_minutes) is not int or not 1 <= stale_minutes <= 10_080:
            raise ValueError("Choose an update threshold from 1 to 10080 minutes.")
        if type(retention_days) is not int or not 1 <= retention_days <= 30:
            raise ValueError("Choose a history retention period from 1 to 30 days.")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("""INSERT INTO watched_trackers (id, label, stale_minutes, retention_days)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (id) DO UPDATE SET label=excluded.label, stale_minutes=excluded.stale_minutes,
                    retention_days=excluded.retention_days""", (tracker_id, label.strip(), stale_minutes, retention_days))
            self._prune_tracker(db, tracker_id, time.time() - retention_days * DAY_SECONDS)
        return tracker_id

    def remove_tracker(self, tracker_id):
        tracker_id = tracking_id(tracker_id)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM tracking_positions WHERE tracker_id=?", (tracker_id,))
            db.execute("DELETE FROM watched_trackers WHERE id=?", (tracker_id,))

    def clear_tracker_history(self, tracker_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM tracking_positions WHERE tracker_id=?", (tracking_id(tracker_id),))

    def tracking_ids(self):
        with closing(sqlite3.connect(self.path)) as db:
            return tuple(row[0] for row in db.execute("SELECT id FROM watched_trackers ORDER BY id"))

    def is_tracking(self, tracker_id):
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM watched_trackers WHERE id=?", (tracking_id(tracker_id),)).fetchone() is not None

    @staticmethod
    def _record_tracker_heard(db, tracker_id, received_at):
        return bool(db.execute("""UPDATE watched_trackers SET last_heard=?
            WHERE id=? AND (last_heard IS NULL OR last_heard < ?)""",
            (received_at, tracker_id, received_at)).rowcount)

    def record_tracker_heard(self, tracker_id, received_at, *, battery_percent=None):
        tracker_id = tracking_id(tracker_id)
        received_at = tracking_time(received_at)
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = self._record_tracker_heard(db, tracker_id, received_at)
            if type(battery_percent) is int and 0 <= battery_percent <= 100:
                changed |= bool(db.execute("""UPDATE watched_trackers SET battery_percent=?, battery_at=?
                    WHERE id=? AND (battery_at IS NULL OR battery_at < ?)""",
                    (battery_percent, received_at, tracker_id, received_at)).rowcount)
            return changed

    @staticmethod
    def _prune_tracker(db, tracker_id, cutoff):
        # One last-known pin is useful even after the rest of the trail expires.
        db.execute("""DELETE FROM tracking_positions WHERE tracker_id=? AND timestamp < ?
            AND report_id <> (SELECT report_id FROM tracking_positions WHERE tracker_id=?
                ORDER BY timestamp DESC, received_at DESC, report_id DESC LIMIT 1)""",
            (tracker_id, cutoff, tracker_id))

    def record_tracker_position(self, tracker_id, point, receiver):
        tracker_id = tracking_id(tracker_id)
        point = tracking_point(tracker_id, point, receiver)
        report_id, source = point["report_id"], point["source"]
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            tracker = db.execute("SELECT retention_days FROM watched_trackers WHERE id=?", (tracker_id,)).fetchone()
            if tracker is None:
                return False
            if source != "cached":
                self._record_tracker_heard(db, tracker_id, point["received_at"])
                db.execute("DELETE FROM tracking_positions WHERE tracker_id=? AND source='cached'", (tracker_id,))
            prior = db.execute("SELECT point FROM tracking_positions WHERE tracker_id=? AND report_id=?",
                               (tracker_id, report_id)).fetchone()
            if prior is not None:
                saved = json.loads(prior[0])
                if receiver in saved["receivers"]:
                    return False
                saved["receivers"] = sorted([*saved["receivers"], receiver])
                db.execute("UPDATE tracking_positions SET point=? WHERE tracker_id=? AND report_id=?",
                           (encode(saved), tracker_id, report_id))
                return True
            if source == "cached" and db.execute(
                "SELECT 1 FROM tracking_positions WHERE tracker_id=? LIMIT 1", (tracker_id,)
            ).fetchone():
                return False
            db.execute("""INSERT INTO tracking_positions (tracker_id, report_id, timestamp, received_at, source, point)
                VALUES (?, ?, ?, ?, ?, ?)""",
                (tracker_id, report_id, point["timestamp"], point["received_at"], source, encode(point)))
            self._prune_tracker(db, tracker_id, time.time() - tracker[0] * DAY_SECONDS)
            return True

    def tracking_snapshot(self, hours=24):
        if type(hours) is not int or not 1 <= hours <= 720:
            raise ValueError("Choose a tracker history window from 1 to 720 hours.")
        now = time.time()
        if now >= self._tracking_purge_at:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                for tracker_id, days in db.execute("SELECT id, retention_days FROM watched_trackers").fetchall():
                    self._prune_tracker(db, tracker_id, now - days * DAY_SECONDS)
            self._tracking_purge_at = now + 3600
        trackers = []
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("BEGIN")
            for tracker_id, label, stale_minutes, days, heard, battery, battery_at in db.execute("""SELECT
                id, label, stale_minutes, retention_days, last_heard, battery_percent, battery_at
                FROM watched_trackers ORDER BY label COLLATE NOCASE, id
            """):
                protocol, node_id = tracker_id.split(":", 1)
                latest = db.execute("""SELECT point FROM tracking_positions WHERE tracker_id=?
                    ORDER BY timestamp DESC, received_at DESC, report_id DESC LIMIT 1""", (tracker_id,)).fetchone()
                points = db.execute("""SELECT point FROM tracking_positions
                    WHERE tracker_id=? AND timestamp >= ? AND source <> 'cached'
                    ORDER BY timestamp DESC, received_at DESC, report_id DESC LIMIT ?""",
                    (tracker_id, now - min(hours * 3600, days * DAY_SECONDS), TRACKING_HISTORY_LIMIT + 1)).fetchall()
                view = {
                    "id": tracker_id, "protocol": protocol, "node_id": node_id, "label": label,
                    "stale_minutes": stale_minutes, "retention_days": days, "last_heard": heard,
                    "latest": json.loads(latest[0]) if latest else None,
                    "history": [json.loads(row[0]) for row in reversed(points[:TRACKING_HISTORY_LIMIT])],
                }
                if len(points) > TRACKING_HISTORY_LIMIT:
                    view["history_truncated"] = True
                if battery is not None:
                    view.update(battery_percent=battery, battery_at=battery_at)
                trackers.append(view)
        return {"trackers": trackers}

    def remove_profile(self, radio):
        """Remove the profile while keeping its inbox and saved channel data."""
        return self.take_profile(radio)[0]

    def take_profile(self, radio):
        """Remove the profile as remove_profile does. Return the revision and whether this call removed it."""
        def edit(state, db):
            profiles = state["profiles"]
            if radio not in profiles:
                return False
            self.removed_labels[radio] = profiles.pop(radio)
            pending = state.get("pending_channel_imports", [])
            if radio in pending:
                pending.remove(radio)
            db.execute("INSERT OR IGNORE INTO removed_profiles VALUES (?)", (radio,))
            preferences = state["preferences"]
            if preferences.get(SELECTED_RADIO) == radio:
                fallback = next(iter(profiles), None)
                if fallback is None:
                    preferences.pop(SELECTED_RADIO)
                else:
                    preferences[SELECTED_RADIO] = fallback
            return True
        return self.update_with_db(edit)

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
            pending = state.get("pending_channel_imports", [])
            if not partial and history["channelScanComplete"] and radio in pending:
                pending.remove(radio)
        return self.update_with_db(save)[0]

    def record_radio_result(self, radio, action, args, result):
        """Journal a successful radio operation before returning its HTTP response."""
        if action == "overview" and (readings := overview_metrics(radio, result)):
            self._record_telemetry(radio, readings)
        data = result.get("data") or {}
        event = result.get("event")
        room_post = action == "room_send" and event == "room_posted"
        room_join = action == "room_join" and event == "room_joined"
        room_message = action == "get_msg" and event == "contact_message" and data.get("room_key")
        room_key = data.get("room_key") if room_post or room_join or room_message else None
        if action == "get_msg" and event in {"channel_message", "contact_message"}:
            timestamp = data.get("sender_timestamp")
            record = {
                "channel": data.get("channel_idx"), "peer": data.get("pubkey_prefix"),
                "text": data.get("text") or "",
                "time": timestamp * 1000 if type(timestamp) in (int, float) and 0 < timestamp <= 8_640_000_000_000 else None,
                "hops": data.get("hops"), "directRoute": data.get("directRoute")
            }
            if room_message:
                record.update(room=room_key, roomAuthor=data.get("room_author"), peer=None)
        elif room_post:
            record = {"room": room_key, "text": args["msg"], "out": True}
        elif (action == "send_msg" and event == "message_sent") or (action == "send_chan_msg" and event == "command_ok"):
            destination = args.get("dst")
            if isinstance(destination, dict):
                destination = destination.get("public_key")
            record = {"channel": args.get("chan"), "peer": destination, "text": args["msg"], "out": True}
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
        if record is None and not room_join and not slot_update and not contacts_update and not contact_import and capacity is None and not names:
            return result
        retired = {}

        def save(state):
            history = inbox_for(state, radio)
            saved = record
            if saved is not None:
                # Record local time in the append transaction. Keep the reported time for display.
                saved["loggedAt"] = time.time_ns() // 1_000_000
                saved.setdefault("time", saved["loggedAt"])
            if room_message:
                # Joining again can replay posts already journaled by this companion radio.
                signature = message_signature(record)
                if any(message.get("room") == room_key and message_signature(message) == signature
                       for message in reversed(history["messages"])):
                    saved = None
            if saved is not None:
                saved["id"] = uuid4().hex
                history["messages"].append(saved)
            if room_key:
                rooms = history.setdefault("rooms", {})
                if name := data.get("room_name"):
                    rooms[room_key] = name
                else:
                    rooms.setdefault(room_key, room_key[:12])
            if contacts_update:
                history["contacts"] = {
                    key: entry.get("adv_name") or key[:12] for key, entry in data.items()
                }
                if radio.startswith("meshcore:"):
                    rooms = {key.lower(): entry.get("adv_name") or key[:12]
                             for key, entry in data.items() if entry.get("type") == 3}
                    if rooms:
                        history.setdefault("rooms", {}).update(rooms)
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
            return saved

        revision, saved = self.update(save)
        response = {**result, "dashboard_revision": revision}
        if saved is not None:
            response["saved_message"] = saved
        if archive is not None:
            response["removed_channel"] = archive
        if retired:
            response["archived_channel"] = retired["channel"]
        return response

