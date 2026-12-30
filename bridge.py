# SPDX-License-Identifier: GPL-3.0-only
"""Local dashboard and JSON bridge for MeshCore and Meshtastic radios."""
import asyncio
import concurrent.futures
from collections import deque
from dataclasses import dataclass, replace
import hashlib
import hmac
import inspect
import json
from math import isfinite
import os
import re
from pathlib import Path
from queue import Queue
from secrets import randbits
import signal
import socket
import sys
import threading
from time import monotonic, time, time_ns
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlsplit

from bleak import BleakScanner
from meshcore import MeshCore
from meshcore.events import EventType
from serial.tools import list_ports
from bluetooth_signal import BluetoothSignals, advertisement_rssi, bluetooth_radio
from meshcore_ble import connect_meshcore_ble
from meshcore_contacts import parse_contact, save_contact
from meshcore_room_admin import (read_room_admin, room_command_reply, room_post_counters, send_room_command,
                                 verify_room_admin)
from meshcore_room_host import announce_room_host, configure_room_host, read_room_host, sync_room_host_clock
from meshcore_room_remote_settings import RoomCommandTimeout, read_remote_room_settings, save_remote_room_settings
from meshcore_rooms import (ROOM_ACTIONS, ROOM_SETTINGS_ACTIONS, ROOM_TYPE, RoomPostUnconfirmed, companion_clock, join_room,
                            post_to_room, read_room_contacts,
                            room_name_from_roster, room_post_fields, room_public_key, validate_room_text,
                            validated_room_name)
from meshcore_serial import connect_meshcore_serial
from meshcore_settings import read_meshcore_editor, write_meshcore_editor
from meshcore_trace import meshcore_trace_targets, trace_meshcore
from meshtastic_radio import MeshtasticRadio, lora_config_view, ACTIONS as MESHTASTIC_ACTIONS
from meshtastic_settings import EditableSettingsReadError, editable_settings, finish_editable_settings
from meshtastic_trace import trace_meshtastic
from radio_diagnostics import MeshCoreInboxLog, MeshCoreInboxReader, RadioDiagnostics, meshcore_packet, meshtastic_packet
from radio_tracking import (TrackerDiscovery, meshcore_position_report, meshcore_tracker_observation,
                            meshtastic_discovery_role, meshtastic_position_report, meshtastic_tracker_id,
                            tracker_discovery_kind)
from radio_weather import meshcore_weather_report, meshtastic_weather_report
from dashboard_platform import DISTRIBUTION, TARGET, api_token, make_private_dir, match_folder_owner, token_matches
from dashboard_store import DashboardStore, tracking_id
from channel_library import ACTIONS as CHANNEL_LIBRARY_ACTIONS, ChannelLibrary, save_manual_channel
from dashboard_updates import DATA_DIR, RESTART_EXIT_CODE, VERSION, UpdateError, UpdateManager
from user_guide import OFFLINE_FILE, render_user_guide

PORT = int(os.environ.get("MESH_DASHBOARD_PORT", "8765"))
URL = f"http://127.0.0.1:{PORT}"
# Docker sets 0.0.0.0 and lists the names browsers use to reach the published port.
BIND_ADDRESS = os.environ.get("MESH_DASHBOARD_HOST", "127.0.0.1")
CONFIGURED_HOSTS = [host.strip().lower() for host in os.environ.get("MESH_DASHBOARD_ALLOWED_HOSTS", "").split(",")
                    if host.strip()]
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", *CONFIGURED_HOSTS}
# Addresses printed for signing in, such as Docker's published port and LAN names.
SIGN_IN_URLS = [f"http://{host}" for host in dict.fromkeys(CONFIGURED_HOSTS)] or [URL]
ALLOWED_ORIGINS = {None} | {f"http://{host}" for host in ALLOWED_HOSTS}
PAGE_PLATFORM = (TARGET or "linux").split("-")[0]
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}
# Files the page loads besides itself, by exact URL path. Nothing else on disk is served.
STATIC_FILES = {
    "/vendor/leaflet/leaflet.js": ("vendor/leaflet/leaflet.js", "text/javascript; charset=utf-8"),
    "/vendor/leaflet/leaflet.css": ("vendor/leaflet/leaflet.css", "text/css; charset=utf-8"),
}
BLE_ADDRESS = re.compile(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}|[0-9A-F]{8}-(?:[0-9A-F]{4}-){3}[0-9A-F]{12}")
# /dev/serial/by-id names can contain ':' (ESP32 radios use their MAC as the USB serial number).
SERIAL_PORT = re.compile(r"COM[1-9][0-9]*|/dev/(?:[A-Za-z0-9_+-][A-Za-z0-9._+:-]*/)*[A-Za-z0-9_+-][A-Za-z0-9._+:-]*")
GROUPS = {
    "Readings": "send_appstart send_device_query get_bat get_time get_self_telemetry get_stats_core get_stats_radio get_stats_packets get_tuning get_autoadd_config get_allowed_repeat_freq get_path_hash_mode get_custom_vars",
    "Contacts": "get_contacts get_advert_path req_status_sync req_telemetry_sync send_path_discovery_sync reset_path remove_contact",
    "Channels and messages": "get_channel set_channel get_msg send_msg send_chan_msg",
    "Settings": "set_name set_coords set_time set_tx_power set_radio set_tuning set_manual_add_contacts set_advert_loc_policy set_multi_acks set_autoadd_config set_telemetry_mode_base set_telemetry_mode_loc set_telemetry_mode_env set_path_hash_mode set_custom_var",
    "Radio actions": "send_advert reboot",
}
READ = set(GROUPS["Readings"].split()) | {"get_contacts", "get_advert_path", "get_channel"}
LABELS = dict(send_appstart="Node profile", send_device_query="Firmware and hardware", get_bat="Battery and storage", get_time="Radio clock", get_msg="Read next inbox message", send_msg="Send direct message", send_chan_msg="Send channel message", send_advert="Broadcast node announcement")
# Readings share the Overview card titles. The rest say what they read or change instead of the library's names.
LABELS.update(get_stats_radio="Radio signal", get_stats_core="System health", get_stats_packets="Packet activity",
              get_self_telemetry="This radio's telemetry", get_autoadd_config="Auto-add settings",
              get_allowed_repeat_freq="Allowed repeat frequencies", get_custom_vars="Custom variables",
              req_status_sync="Request node status", req_telemetry_sync="Request node telemetry",
              send_path_discovery_sync="Discover path to node", set_coords="Set location",
              set_tx_power="Set transmit power", set_advert_loc_policy="Set advertisement location policy",
              set_multi_acks="Set multiple acknowledgements", set_autoadd_config="Set auto-add settings",
              set_custom_var="Set custom variable", get_tuning="Tuning settings", get_path_hash_mode="Path hash mode",
              get_advert_path="Get advertisement path", set_manual_add_contacts="Set manual contact adding",
              set_telemetry_mode_base="Set basic telemetry mode", set_telemetry_mode_loc="Set location telemetry mode",
              set_telemetry_mode_env="Set environment telemetry mode")
ACTIONS = {name: group for group, names in GROUPS.items() for name in names.split()}
CLOSE_TIMEOUT = 15
# How long a browser request waits for the radio. Keep it under the 75 s an update waits for requests to finish.
REQUEST_TIMEOUT = 65
ROOM_REQUEST_TIMEOUT = 85
ROOM_SETTINGS_TIMEOUT = 60
# Reading every channel slot for the channel library takes longer. An update waits only 75 s for it, then asks to
# try again.
CHANNEL_SCAN_TIMEOUT = 240
OVERVIEW = ("send_appstart", "send_device_query", "get_bat", "get_stats_radio", "get_stats_core", "get_stats_packets")
# Requests answered by another node. The library returns the reply alone, or None when none came.
REMOTE_REQUESTS = {"req_status_sync": "status_response", "req_telemetry_sync": "telemetry_response"}
BACKGROUND_ACTIONS = {"overview", "get_msg", "get_lora_settings", "get_radio_settings", "get_meshtastic_device_config",
                      "node_map"}
CONNECTION_CHECK_INTERVAL = 2
CONNECTION_PAUSED = ("This radio was disconnected. Choose Connect and refresh (Connect in Operator Mode) to connect it "
                     "again.")
loop = asyncio.new_event_loop()
radios = {}
# Connections still opening, by radio. A radio library can't be stopped partway through connecting, so an attempt
# goes on after its request times out, and the radio it opens is kept for the next request.
connecting = {}
# Radios still connecting that Disconnect or exit asked to close. Each is closed as soon as it finishes connecting.
unwanted = set()
# Disconnects that answered at once while a radio was still connecting, by port or Bluetooth address. Each still
# takes its turn for the radio, and the requests ahead of it, which were already waiting, don't connect it again.
disconnecting = {}
# Disconnects waiting for their turn to close a radio. Each runs as a task of its own, so a Disconnect whose request
# runs out of time behind a long one, such as a channel library scan, still closes the radio.
pending_closes = set()
stopping = False  # Set at exit, so no request opens a radio while the dashboard stops.
locks = {}
# Previously connected radios to reconnect, by physical endpoint. Disconnect removes one.
connection_targets = {}
connection_log_tasks = set()
ble_signals = BluetoothSignals()
# Physical endpoints that Disconnect paused. Nothing connects them again until Connect.
paused_endpoints = set()
# Meshtastic texts not yet read by "Read next inbox message", by radio. They are saved on arrival already.
meshtastic_inboxes = {}
node_scans = set()
DISCOVERY_SECONDS = 12
DISCOVERY_TYPES = {1: "Companion", 2: "Repeater", 3: "Room server", 4: "Sensor"}
DIRECT_TRACE_SECONDS = 180
direct_trace_routes = {}
CONTACT_ROSTER_SECONDS = 60
contact_rosters = {}
room_sessions = {}
pending_meshcore_messages = {}
watched_trackers = frozenset()
tracking_preferences_lock = threading.Lock()
tracker_discovery = TrackerDiscovery()
tracker_scan_due = {}
tracker_scan_tasks = {}
TRACKER_SCAN_INTERVAL = 60
WEATHER_POLL_SECONDS = 300
weather_polls = {}
weather_due = {}
weather_active_requests = set()
diagnostics = RadioDiagnostics()
meshcore_inbox_log = MeshCoreInboxLog(DATA_DIR / "meshcore-inbox.log")
dashboard = None
updates = None
token = None


@dataclass
class ConnectionTarget:
    """The profile to reconnect and its pending recovery, if any."""
    key: tuple[str, str, str]
    retry_at: float = 0.0
    failures: int = 0
    task: asyncio.Task | None = None
    reason: str = ""  # The reason last printed for a failed retry.
    dropped: bool = False
    port_missing: bool = False


def profile(value):
    if not value:
        raise ValueError("Add a radio or provide a radio profile first.")
    protocol, transport, address = value.split(":", 2)
    if not address.startswith("/"):
        # Bluetooth addresses and COM ports are case-insensitive. Device paths are not.
        address = address.upper()
    if protocol not in {"meshcore", "meshtastic"}:
        raise ValueError("Choose MeshCore or Meshtastic.")
    if not ((transport == "ble" and BLE_ADDRESS.fullmatch(address))
            or (transport == "usb" and SERIAL_PORT.fullmatch(address))):
        raise ValueError("Enter a Bluetooth address, or a serial port such as COM4 or /dev/ttyACM0.")
    return protocol, transport, address


def active_profile(value):
    if value:
        return value
    state = dashboard.snapshot()
    profiles = state["profiles"]
    selected = state["preferences"].get("radio.dashboard.selected")
    return selected if selected in profiles else next(iter(profiles), None)


def connected(key):
    radio = radios.get(key)  # One lookup: request threads ask too, while the radio loop changes radios.
    target = connection_targets.get(key[1:]) if key else None
    return radio is not None and bool(radio.is_connected) and not (target and target.key == key and target.dropped)


async def close(key):
    direct_trace_routes.pop(key, None)
    tracker_scan_due.pop(key, None)
    scan = tracker_scan_tasks.pop(key, None)
    if scan is not None:
        scan.cancel()
    task = weather_polls.pop(key, None)
    if task is not None and task is not asyncio.current_task():
        task.cancel()
    weather_due.pop(key, None)
    contact_rosters.pop(key, None)
    room_sessions.pop(key, None)
    await release(radios.pop(key, None))


async def release(device):
    """Disconnect a radio that is no longer in radios."""
    if isinstance(device, MeshtasticRadio):
        # Close on a daemon thread with a time limit, so a radio library that never returns can
        # neither hold this radio's lock nor keep the dashboard from exiting.
        closing = threading.Thread(target=close_meshtastic, args=(device,), name="MeshtasticClose", daemon=True)
        closing.start()
        deadline = time() + CLOSE_TIMEOUT
        while closing.is_alive() and time() < deadline:
            await asyncio.sleep(0.05)
        if closing.is_alive():
            print("A Meshtastic radio did not finish disconnecting.", file=sys.stderr, flush=True)
    elif device:
        await device.disconnect()


def close_meshtastic(device):
    try:
        device.close()
    except Exception as error:
        # Bluetooth cleanup has time limits. If the radio still holds the link, its own disconnect finishes the job.
        reason = str(error) or type(error).__name__
        print(f"A Meshtastic radio did not finish disconnecting: {reason}", file=sys.stderr, flush=True)


def clean(value):
    if hasattr(value, "payload") and hasattr(value, "type"):
        return {"event": value.type.value, "data": clean(value.payload)}
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items() if str(k).lower() not in {"ble_pin", "channel_secret", "private_key"}}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, bytes):
        return value.hex()
    return value


def node_details(value):
    """Expose radio-reported fields without SDK copies or authentication fields."""
    if isinstance(value, dict):
        return {str(key): node_details(item) for key, item in value.copy().items()
                if str(key).replace("_", "").casefold() not in {
                    "raw", "blepin", "privatekey", "channelsecret", "channelkey",
                    "psk", "presharedkey", "password", "passkey", "sessionpasskey",
                }}
    if isinstance(value, (list, tuple)):
        return [node_details(item) for item in value]
    if isinstance(value, float) and not isfinite(value):
        return None
    if isinstance(value, (bool, int, float, str, bytes)):
        return clean(value)
    return None


class Disconnected(RuntimeError):
    """Disconnect or exit closed the radio before it finished connecting."""

    def __init__(self):
        super().__init__("The radio was disconnected before it finished connecting.")


class RemovedRadio(ValueError):
    def __init__(self):
        super().__init__("This radio was removed. Add it again to use it.")


async def radio_was_removed(key):
    return dashboard is not None and await asyncio.to_thread(dashboard.is_profile_removed, ":".join(key))


def record_connection_event(key, event, detail=""):
    if dashboard is not None:
        task = asyncio.create_task(save_connection_event(dashboard, ":".join(key), event, detail, time_ns() // 1_000_000))
        connection_log_tasks.add(task)
        task.add_done_callback(connection_log_tasks.discard)


async def save_connection_event(store, radio, event, detail, occurred_at):
    try:
        await asyncio.to_thread(store.record_connection_event, radio, event, detail, occurred_at=occurred_at)
    except Exception as error:
        print(f"Could not save connection history: {type(error).__name__}", file=sys.stderr, flush=True)


def connection_lost(target):
    if not target.dropped:
        target.dropped = True
        detail = "The USB port disappeared." if target.port_missing else "The radio link dropped."
        record_connection_event(target.key, "lost", detail)


async def connect(key, *, retry=False):
    # A request that timed out may have left a connection opening on this port or Bluetooth address, as either
    # firmware. Wait for it: the radio can't take a second connection while it is busy with the first.
    while earlier := {other: attempt for other, attempt in connecting.items() if other[1:] == key[1:]}:
        await asyncio.wait(earlier.values())
        report_failure(earlier.get(key))
    if key[1:] in disconnecting:
        raise Disconnected()  # This request was already waiting for the radio when Disconnect was pressed.
    if key[1:] in paused_endpoints:
        raise RuntimeError(CONNECTION_PAUSED)
    if connected(key):
        return radios[key]
    if stopping:
        raise RuntimeError("The dashboard is stopping.")
    target = connection_targets.get(key[1:])
    if target is not None and target.key == key:
        connection_lost(target)
        if target.port_missing:
            raise ConnectionError(f"The saved USB port {key[2]} is unavailable. Plug the radio back into that port.")
    attempt = connecting[key] = asyncio.create_task(open_radio(key))
    attempt.add_done_callback(lambda _: forget(key, retry))
    # Unlike awaiting the attempt, wait() leaves it running if this request times out. Stopping a radio library
    # partway through connecting could leave the Bluetooth link or serial port open with nothing to close it.
    await asyncio.wait([attempt])
    return attempt.result()


def report_failure(attempt):
    """Fail a request that waited for a connection to its radio that failed, instead of starting another one."""
    error = None if attempt is None or attempt.cancelled() else attempt.exception()
    # A connection that Disconnect closed doesn't fail a request sent after the Disconnect.
    if error is not None and not isinstance(error, Disconnected):
        raise RuntimeError(str(error) or type(error).__name__)


def forget(key, retry=False):
    attempt = connecting.pop(key)
    declined = key in unwanted
    unwanted.discard(key)
    error = None if attempt.cancelled() else attempt.exception()  # Reading it marks a failure as seen.
    if error is not None and not declined:
        # The request that started the connection may have timed out already, so say why it failed here too.
        reason = str(error) or type(error).__name__
        if not (retry and retried_before(key, reason)):
            print(f"Could not connect to {':'.join(key)}: {reason}", file=sys.stderr, flush=True)
            record_connection_event(key, "failed", reason)


def retried_before(key, reason):
    """Report a retry failure once per reason. Always report a failure requested by the user."""
    target = connection_targets.get(key[1:])
    if target is None or target.key != key:
        return False
    said = target.failures > 0 and target.reason == reason
    target.reason = reason
    return said


async def open_radio(key):
    """Connect to a radio and keep it in radios. This runs as a task of its own, which nothing cancels."""
    protocol, transport, address = key
    endpoint = key[1:]
    target = connection_targets.get(endpoint)
    if target is not None and target.key != key:
        # The other firmware profile takes over this endpoint.
        connection_targets.pop(endpoint)
        record_connection_event(target.key, "disconnected", "Another profile took over this connection.")
        target = None
    await close(key)
    for other in list(radios):
        if other != key and other[1:] == endpoint:
            await close(other)
    if transport == "ble":
        await ble_signals.wait_for_scan()
    if key in unwanted:
        # Closing the old radio can take a while. Don't start a connection that Disconnect or exit already declined.
        raise Disconnected()
    if protocol == "meshtastic":
        radio = await open_meshtastic(key)
    elif transport == "usb":
        radio = await connect_meshcore_serial(address)
    else:
        radio = await connect_meshcore_ble(address)
    if key in unwanted:
        await release(radio)
        raise Disconnected()
    if not radio or not radio.is_connected:
        await release(radio)
        where = f"that {address} is its port" if transport == "usb" else "its Bluetooth pairing"
        raise RuntimeError(f"The radio did not connect. Check its firmware and {where}.")
    if protocol == "meshcore":
        radio.set_keep_channel_secrets(False)
        if isinstance(radio, MeshCore):
            radio.connection_manager.set_reader(MeshCoreInboxReader(radio._reader, meshcore_inbox_log, key))
    radios[key] = radio
    if protocol == "meshcore" and callable(getattr(radio, "subscribe", None)):
        def receive_packet(event):
            if radios.get(key) is radio:
                diagnostics.record_packet(key, meshcore_packet(event.payload))
        radio.subscribe(EventType.RX_LOG_DATA, receive_packet)
        async def receive_tracking_advert(event):
            if radios.get(key) is radio:
                await asyncio.to_thread(track_meshcore_packet, key, event.payload)
        radio.subscribe(EventType.RX_LOG_DATA, receive_tracking_advert, attribute_filters={"payload_type": 4})
        async def receive_weather(event):
            if radios.get(key) is radio:
                await record_meshcore_weather_event(key, radio, event.payload)
        radio.subscribe(EventType.TELEMETRY_RESPONSE, receive_weather)
        radio.subscribe(EventType.PUSHED_TELEMETRY, receive_weather)
    if target is None:
        connection_targets[endpoint] = ConnectionTarget(key)
        record_connection_event(key, "connected")
    else:
        target.dropped = False
        target.port_missing = False
        target.failures = 0
        target.retry_at = 0.0
        record_connection_event(key, "reconnected")
    return radio


async def open_meshtastic(key):
    """Build a MeshtasticRadio on a daemon thread. Python waits for asyncio.to_thread's threads when it exits, so a
    radio that never finishes connecting would keep the dashboard from stopping."""
    _, transport, address = key
    on_message = journal_received(":".join(key))
    def on_packet(packet):
        diagnostics.record_packet(key, meshtastic_packet(packet))
        track_meshtastic_packet(key, packet)
        record_meshtastic_weather(key, packet)
    # Texts not read yet stay queued for the next connection to this radio.
    messages = meshtastic_inboxes.setdefault(key, Queue())
    opened = concurrent.futures.Future()
    opened.set_running_or_notify_cancel()  # Once started, a connection attempt can't be stopped.

    def run():
        try:
            opened.set_result(MeshtasticRadio(transport, address, on_message, messages=messages, on_packet=on_packet))
        except concurrent.futures.CancelledError:
            # The radio loop would take a cancellation for its own: nothing would say why, and no retry would wait.
            opened.set_exception(RuntimeError("The connection to the Meshtastic radio closed during setup. "
                                              f"Check {link_check(key)}, then try again."))
        except Exception as error:
            opened.set_exception(error)
        except BaseException:
            # sys.exit() inside the library must not reach the radio loop, which it would stop.
            opened.set_exception(RuntimeError("The Meshtastic library stopped while connecting. "
                                              "Restart the radio, then try again."))

    threading.Thread(target=run, name="MeshtasticOpen", daemon=True).start()
    return await asyncio.wrap_future(opened)


def journal_received(radio):
    """Save Meshtastic texts as they arrive, so a reconnect or restart cannot lose unread messages."""
    def save(message):
        if dashboard is None:
            return message
        return dashboard.record_radio_result(radio, "get_msg", {}, message)
    return save


def skip_background_read(key):
    """Automatic reads leave a paused or reconnecting radio alone."""
    endpoint = key[1:]
    target = connection_targets.get(endpoint)
    return endpoint in paused_endpoints or (target is not None and (target.key != key or not connected(key)))


def diagnostics_fields(radio, core):
    fields = {}
    if isinstance(radio, dict) and radio.get("event") == "stats_radio":
        fields.update(radio.get("data") or {})
    if isinstance(core, dict) and core.get("event") == "stats_core":
        fields.update(core.get("data") or {})
    return fields


async def read_radio_diagnostics(key):
    """Take a local stats sample when idle without opening a link or blocking foreground commands."""
    error = None
    if connected(key) and key[1:] not in paused_endpoints and diagnostics.sample_due(key):
        lock = locks.setdefault(key[1:], asyncio.Lock())
        if not lock.locked():
            async with lock:
                device = radios.get(key)
                if device is not None and connected(key) and key[1:] not in paused_endpoints:
                    radio = core = None
                    try:
                        async with asyncio.timeout(4):
                            if key[0] == "meshcore":
                                radio = clean(await device.commands.get_stats_radio())
                                core = clean(await device.commands.get_stats_core())
                            else:
                                radio = await asyncio.to_thread(device.run, "get_stats_radio")
                                core = await asyncio.to_thread(device.run, "get_stats_core")
                    except (Exception, SystemExit):
                        error = "Radio statistics could not be refreshed."
                    diagnostics.record_sample(key, key[0], diagnostics_fields(radio, core))
    result = {"connected": connected(key), **diagnostics.snapshot(key)}
    if error:
        result["error"] = error
    return result


async def retry_connection(endpoint, target):
    """Reconnect a radio whose link dropped. This goes through connect() like a request, so it never
    overlaps a request or another connection, and Disconnect or exit stops it the same way."""
    async with locks.setdefault(endpoint, asyncio.Lock()):
        if (connection_targets.get(endpoint) is not target or target.port_missing
                or connected(target.key) or not may_reconnect()):
            return
        try:
            await connect(target.key, retry=True)
        except (Exception, asyncio.CancelledError):
            if asyncio.current_task().cancelling():
                raise  # The retry itself was stopped.
            # A connection attempt that ended cancelled failed too. Without a backoff it would retry every check.
            target.failures += 1
            target.retry_at = monotonic() + min(60, 4 * 2 ** min(target.failures - 1, 4))


def may_reconnect():
    """No retry starts once the dashboard is stopping or restarting for an update. Asking doesn't hold up the
    update: it waits only for browser requests."""
    if stopping:
        return False
    with updates.operation() as allowed:
        return allowed


def missing_usb_ports(addresses):
    """Find saved ports that disappeared even if their serial adapter still reports a connection."""
    if sys.platform == "win32":
        try:
            present = {port.device.upper() for port in list_ports.comports()}
        except OSError:
            return None  # Keep the prior result when Windows cannot list ports.
        return {address for address in addresses if address.upper() not in present}
    return {address for address in addresses if address.startswith("/dev/") and not os.path.exists(address)}


async def watch_connections():
    """Retry established Bluetooth and USB radios whose links dropped, until Disconnect or exit."""
    while not stopping:
        await asyncio.sleep(CONNECTION_CHECK_INTERVAL)
        usb_links = {endpoint: (target, radios.get(target.key)) for endpoint, target in connection_targets.items()
                     if endpoint[0] == "usb"}
        if usb_links:
            missing = await asyncio.to_thread(missing_usb_ports, [endpoint[1] for endpoint in usb_links])
            if missing is not None:
                for endpoint, (target, radio) in usb_links.items():
                    # Discard stale results if the profile or the open connection changed during the probe.
                    if connection_targets.get(endpoint) is not target or radios.get(target.key) is not radio:
                        continue
                    absent = endpoint[1] in missing
                    if target.port_missing and not absent:
                        target.retry_at = 0.0
                    target.port_missing = absent
                    if absent:
                        connection_lost(target)
        now = monotonic()
        for endpoint, target in connection_targets.items():
            if not connected(target.key):
                connection_lost(target)
            if target.task is not None and not target.task.done():
                continue
            if connected(target.key):
                target.failures = 0
                target.retry_at = 0.0
            elif not target.port_missing and now >= target.retry_at and not locks.setdefault(endpoint, asyncio.Lock()).locked():
                target.task = asyncio.create_task(retry_connection(endpoint, target))
        for key in tuple(radios):
            if key[0] == "meshtastic" and connected(key) and not skip_background_read(key) and now >= tracker_scan_due.get(key, 0):
                task = tracker_scan_tasks.get(key)
                if task is None or task.done():
                    tracker_scan_due[key] = now + TRACKER_SCAN_INTERVAL
                    tracker_scan_tasks[key] = asyncio.create_task(scan_meshtastic_tracker_cache(key))
            if key[0] != "meshcore" or not connected(key) or skip_background_read(key) or now < weather_due.get(key, 0):
                continue
            task = weather_polls.get(key)
            if task is None or task.done():
                weather_due[key] = now + WEATHER_POLL_SECONDS
                weather_polls[key] = asyncio.create_task(poll_meshcore_weather(key))
        ble_targets = [target for target in connection_targets.values() if target.key[1] == "ble"]
        if not (any(key[1] == "ble" for key in connecting) or
                any(target.task and not target.task.done() for target in ble_targets)):
            ble_signals.sample_if_due(BleakScanner, {target.key[2] for target in ble_targets if connected(target.key)})


def room_access(session):
    access = {"can_post": session.can_post}
    if session.is_admin:
        access["is_admin"] = True
    return access


def radio_status(key):
    """What the page shows for a radio: connected, reconnecting by itself, or paused by Disconnect."""
    is_connected = connected(key)
    endpoint = key[1:] if key else None
    paused = endpoint in paused_endpoints
    target = connection_targets.get(endpoint)
    status = {
        "connected": is_connected,
        "reconnecting": not is_connected and not paused and target is not None and target.key == key,
        "manual_disconnect": paused,
    }
    if is_connected and (sessions := room_sessions.get(key)):
        status["rooms"] = {room: room_access(session) for room, session in sessions.copy().items()}
    return status


async def read_meshcore_slot(commands, channel_idx):
    result = clean(await commands.get_channel(channel_idx))
    data = (result or {}).get("data") or {}
    if ((result or {}).get("event") != "channel_info" or data.get("channel_idx") != channel_idx
            or not isinstance(data.get("channel_name"), str)):
        raise RuntimeError(f"The radio did not return channel slot {channel_idx}.")
    return data["channel_name"]


async def read_meshcore_secondary_slot(commands, channel_idx):
    if type(channel_idx) is not int or not 1 <= channel_idx <= 255:
        raise ValueError("Choose a secondary channel slot.")
    return await read_meshcore_slot(commands, channel_idx)


SCOPE_RESET_WARNING = ("The radio’s default scope could not be restored. "
                       "Check the connection before sending again.")


async def restore_meshcore_scope(commands, radio_id):
    reply = await commands.set_flood_scope(None)
    if reply is None or reply.type != EventType.OK:
        raise RuntimeError(SCOPE_RESET_WARNING)
    await asyncio.to_thread(dashboard.mark_scope_reset, radio_id, False)


async def recover_meshcore_scope(commands, radio_id):
    if dashboard is not None and await asyncio.to_thread(dashboard.scope_reset_pending, radio_id):
        await restore_meshcore_scope(commands, radio_id)


async def send_scoped_channel(commands, radio_id, setting, args):
    inspect.signature(commands.send_chan_msg).bind(**args)
    slot = args["chan"]
    if await read_meshcore_slot(commands, slot) != setting["name"]:
        raise ValueError("This slot now contains a different channel. Import channels and contacts before sending.")
    scope = setting["scope"]
    minimum_version = 12 if scope == "*" else 8
    query = await commands.send_device_query()
    version = (query.payload or {}).get("fw ver") if query is not None else None
    if type(version) is not int:
        raise RuntimeError("The radio did not report its scope support. Check the radio connection and try again.")
    if version < minimum_version:
        mode = "Unscoped" if scope == "*" else "Named region"
        raise RuntimeError(f"This MeshCore firmware does not support {mode}. Update the firmware or choose Radio default.")
    # The companion keeps this override in RAM. Leave a recovery record across bridge restarts.
    await asyncio.to_thread(dashboard.mark_scope_reset, radio_id, True)
    restored = False
    try:
        reply = await (commands.force_unscoped() if scope == "*" else commands.set_flood_scope("#" + scope))
        if reply is None or reply.type != EventType.OK:
            raise RuntimeError("The radio did not accept the selected region scope. Check the connection and firmware.")
        result = clean(await commands.send_chan_msg(**args))
    finally:
        try:
            await restore_meshcore_scope(commands, radio_id)
            restored = True
        except Exception:
            print(SCOPE_RESET_WARNING, file=sys.stderr, flush=True)
    if result is None:
        raise RuntimeError("The radio did not confirm the send. Check your connection and message history.")
    if not restored:
        result["scope_warning"] = SCOPE_RESET_WARNING
    return result


async def remove_meshcore_channel(commands, channel_idx: int, channel_name: str):
    if not isinstance(channel_name, str) or not channel_name:
        raise ValueError("Select the channel you want to remove.")
    current = await read_meshcore_secondary_slot(commands, channel_idx)
    if current:
        if current != channel_name:
            raise ValueError("This slot now contains a different channel. Import channels before retrying.")
        result = clean(await commands.set_channel(channel_idx, "", bytes(16)))
        if result["event"] != "command_ok":
            raise RuntimeError("The radio rejected the channel removal.")
        if await read_meshcore_secondary_slot(commands, channel_idx):
            raise RuntimeError("The radio did not confirm that the slot is empty.")
    return {"event": "command_ok", "data": {"channel_idx": channel_idx, "channel_name": ""}}


async def scan_nodes(key):
    endpoint = key[1:]
    lock = locks.setdefault(endpoint, asyncio.Lock())
    if key[0] == "meshtastic":
        async with lock:
            if await radio_was_removed(key):
                raise RemovedRadio()
            radio = await connect(key)
            return node_details(await asyncio.to_thread(radio.scan_nodes))
    if endpoint in node_scans:
        raise RuntimeError("This radio is already listening for discovery replies.")
    node_scans.add(endpoint)
    subscription = None
    try:
        tag = randbits(32) or 1
        replies = {}

        def collect(event):
            data = event.payload
            node_id = data.get("pubkey", "")
            if not re.fullmatch(r"(?:[0-9a-f]{16}|[0-9a-f]{64})", node_id) or data.get("path_len") != 0:
                return
            replies[node_id] = {
                "id": node_id, "role": DISCOVERY_TYPES.get(data.get("node_type")),
                "hops": 0, "snr": data.get("SNR"), "rssi": data.get("RSSI"),
                "remote_snr": data.get("SNR_in"), "last_heard": int(time()),
            }

        async with lock:
            if await radio_was_removed(key):
                raise RemovedRadio()
            radio = await connect(key)
            await recover_meshcore_scope(radio.commands, ":".join(key))
            subscription = radio.subscribe(
                EventType.DISCOVER_RESPONSE, collect,
                attribute_filters={"tag": tag.to_bytes(4, "little").hex()},
            )
            type_mask = sum(1 << node_type for node_type in DISCOVERY_TYPES)
            result = await radio.commands.send_node_discover_req(type_mask, prefix_only=False, tag=tag)
            if result is None or result.type != EventType.OK:
                raise RuntimeError("The radio did not accept the discovery request. Check companion firmware support.")

        # Replies are unsolicited notifications. Keep the radio available for inbox and other commands.
        await asyncio.sleep(DISCOVERY_SECONDS)
        radio.unsubscribe(subscription)
        subscription = None
        if not radio.is_connected:
            raise RuntimeError("The radio disconnected before the scan finished.")
        if not replies:
            direct_trace_routes.pop(key, None)
            return {"event": "nearby_nodes", "data": {"nodes": []}}

        contacts = {**radio.pending_contacts, **radio.contacts}
        if radio.contacts_dirty:
            try:
                async with lock:
                    if radio.is_connected:
                        result = await asyncio.wait_for(radio.commands.get_contacts(), timeout=6)
                        if result is not None and result.type == EventType.CONTACTS:
                            contacts.update(result.payload)
            except Exception as error:
                print(f"Nearby scan contact lookup failed: {type(error).__name__}", file=sys.stderr, flush=True)

        names = {}
        if dashboard is not None:
            state = await asyncio.to_thread(dashboard.snapshot)
            inbox = state["inboxes"].get(":".join(key), {})
            names.update(inbox.get("contacts", {}))
        known_keys = contacts.keys() | names.keys()
        direct_repeaters = set()
        for node_id, node in replies.items():
            matched_key = node_id
            if len(node_id) == 16 and node_id not in known_keys:
                matches = [public_key for public_key in known_keys if public_key.startswith(node_id)]
                if len(matches) == 1:
                    matched_key = matches[0]
            contact = contacts.get(matched_key)
            if contact:
                node["details"] = contact
            if node["role"] == "Repeater" and len(matched_key) == 64:
                direct_repeaters.add(matched_key)
            node["name"] = (contact or {}).get("adv_name") or names.get(matched_key)
        direct_trace_routes[key] = (radio, monotonic() + DIRECT_TRACE_SECONDS, direct_repeaters)
        return node_details({"event": "nearby_nodes", "data": {"nodes": list(replies.values())}})
    finally:
        node_scans.discard(endpoint)
        if subscription is not None:
            radio.unsubscribe(subscription)


def map_point(lat, lon):
    """A latitude and longitude in degrees to put on the map, or None. Radios report 0, 0 for no location."""
    if not all(type(value) in (int, float) and isfinite(value) for value in (lat, lon)):
        return None
    if not (-90 <= lat <= 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return {"lat": float(lat), "lon": float(lon)}


def meshtastic_place(position):
    """Where a Meshtastic node says it is. A node can blur its location to a grid square; accuracy_m is then half
    the square's side, in metres."""
    if not isinstance(position, dict):
        return None
    lat, lon = position.get("latitude"), position.get("longitude")
    if lat is None and lon is None and type(position.get("latitudeI")) is int and type(position.get("longitudeI")) is int:
        lat, lon = position["latitudeI"] * 1e-7, position["longitudeI"] * 1e-7
    point = map_point(lat, lon)
    if point is None:
        return None
    bits = position.get("precisionBits")
    lat_i, lon_i = position.get("latitudeI"), position.get("longitudeI")
    if bits is None and type(lat_i) is int and type(lon_i) is int:
        # The radio's saved node list leaves precisionBits out. A blurred location is the centre of its grid square,
        # so bit 31 - bits is set and every bit below it is clear. Meshtastic offers 10 to 19 bits for blurring.
        for precision in range(10, 20):
            low = 31 - precision
            if lat_i & ((2 << low) - 1) == 1 << low and lon_i & ((2 << low) - 1) == 1 << low:
                bits = precision
                break
    point["accuracy_m"] = round(2 ** (32 - bits) * 1e-7 * 111320 / 2) if type(bits) is int and 0 < bits < 32 else None
    return point


def meshcore_node_map(own, contacts):
    """The radio's location and its saved contacts that have one, as the radio stored them."""
    nodes = []
    for public_key, contact in (contacts or {}).items():
        place = map_point(contact.get("adv_lat"), contact.get("adv_lon")) if isinstance(contact, dict) else None
        if place is None:
            continue
        hops = contact.get("out_path_len")
        heard = contact.get("lastmod") or contact.get("last_advert")
        nodes.append({
            "id": public_key, "name": contact.get("adv_name") or None, "role": DISCOVERY_TYPES.get(contact.get("type")),
            "hops": hops if type(hops) is int and 0 <= hops <= 63 else None, "snr": None,
            "last_heard": heard if type(heard) is int and heard > 0 else None,
            **place, "accuracy_m": None, "details": contact,
        })
    own = own or {}
    place = map_point(own.get("adv_lat"), own.get("adv_lon")) or {"lat": None, "lon": None}
    return {"self": {"name": own.get("name") or None, **place, "accuracy_m": None}, "nodes": nodes,
            "total": len(contacts or {})}


def meshtastic_node_map(device):
    """The radio's location and the nodes in its node list that have one. Nothing is sent to the radio."""
    known = device.scan_nodes()["data"]["nodes"]
    nodes = []
    for node in known:
        place = meshtastic_place((node.get("details") or {}).get("position"))
        if place is not None:
            nodes.append({**node, **place})
    mine = device.interface.getMyNodeInfo() or {}
    user = mine.get("user") or {}
    place = meshtastic_place(mine.get("position")) or {"lat": None, "lon": None, "accuracy_m": None}
    return {"self": {"name": user.get("longName") or user.get("shortName"), **place}, "nodes": nodes,
            "total": len(known), "trace_targets": [{"id": node["id"], "label": node["name"] or node["id"]}
                                                   for node in known]}


def remember_contact_roster(key, device, contacts):
    if isinstance(contacts, dict) and len(contacts) == getattr(getattr(device, "_reader", None), "contact_nb", None):
        contact_rosters[key] = (device, monotonic() + CONTACT_ROSTER_SECONDS, dict(contacts))
    else:
        contact_rosters.pop(key, None)


def recent_contact_roster(key, device):
    roster = contact_rosters.get(key)
    if roster is not None and roster[0] is device and roster[1] > monotonic():
        return roster[2]
    return None


async def read_node_map(key):
    """Every node the radio already knows that has a location, for the map. This only reads what the radio has
    stored, so nothing is transmitted: MeshCore's node scan, which broadcasts, is never used here."""
    device = await connect(key)
    if isinstance(device, MeshtasticRadio):
        data = await asyncio.to_thread(meshtastic_node_map, device)
    else:
        own = await device.commands.send_appstart()
        contacts = await device.commands.get_contacts()
        if (own is None or own.type != EventType.SELF_INFO or contacts is None or contacts.type != EventType.CONTACTS
                or not isinstance(contacts.payload, dict)):
            raise RuntimeError("The radio did not return its saved contacts. Choose Refresh map to try again.")
        data = meshcore_node_map(own.payload, contacts.payload)
        remember_contact_roster(key, device, contacts.payload)
        data["trace_targets"] = meshcore_trace_targets(contacts.payload, recent_direct_repeaters(key, device))
    return node_details({"event": "node_map", "data": data})


def record_tracking_observation(key, tracker, point, received_at, *, battery_percent=None):
    store = dashboard
    if store is None:
        return
    try:
        if point is None:
            store.record_tracker_heard(tracker, received_at, battery_percent=battery_percent)
        else:
            store.record_tracker_position(tracker, point, ":".join(key))
    except Exception as error:
        # A SQLite write failure must not interrupt the radio's message receiver.
        print(f"Could not save a tracking report: {type(error).__name__}", file=sys.stderr, flush=True)


def track_meshtastic_packet(key, packet):
    tracker = meshtastic_tracker_id(packet)
    if tracker is None:
        return
    received_at = int(time())
    report = meshtastic_position_report(packet, received_at)
    decoded = packet.get("decoded")
    decoded = decoded if isinstance(decoded, dict) else {}
    telemetry = decoded.get("telemetry") if decoded.get("portnum") == "TELEMETRY_APP" else None
    metrics = telemetry.get("deviceMetrics") if isinstance(telemetry, dict) else None
    battery = metrics.get("batteryLevel") if isinstance(metrics, dict) else None
    voltage = metrics.get("voltage") if isinstance(metrics, dict) else None
    device = radios.get(key)
    nodes = getattr(getattr(device, "interface", None), "nodesByNum", None) or {}
    entry = nodes.get(packet.get("from"), {})
    entry = entry if isinstance(entry, dict) else {}
    identity_packet = decoded.get("portnum") == "NODEINFO_APP"
    user = decoded.get("user") if identity_packet else entry.get("user", {})
    user = user if isinstance(user, dict) else {}
    # CLIENT is protobuf's default role and can be omitted from a real User message.
    role = meshtastic_discovery_role(user.get("role", "CLIENT") if identity_packet and user else user.get("role"))
    point = report[1] if report else None
    discovery_reason = "Position report" if point else "Tracker role" if tracker_discovery_kind("meshtastic", role) == "tracker" else None
    tracker_discovery.observe(tracker, ":".join(key), received_at, point=point, reason=discovery_reason,
                              role=role, label=user.get("longName") or user.get("shortName"),
                              battery_percent=battery, battery_v=voltage, role_cached=not identity_packet)
    if tracker in watched_trackers:
        record_tracking_observation(key, tracker, point, received_at, battery_percent=battery)


def track_meshcore_packet(key, payload):
    node_key = payload.get("adv_key")
    if not isinstance(node_key, str):
        return
    received_at = payload.get("recv_time")
    received_at = received_at if type(received_at) is int and received_at > 0 else int(time())
    if report := meshcore_tracker_observation(payload.get("payload"), node_key, received_at):
        tracker, point, role, label = report
        reason = "Sensor advert" if role == 4 else "Position advert" if point else None
        tracker_discovery.observe(tracker, ":".join(key), received_at, point=point, reason=reason,
                                  role=DISCOVERY_TYPES.get(role), label=label)
        if tracker in watched_trackers:
            record_tracking_observation(key, tracker, point, received_at)


def cached_discovery_point(point, heard, stamp=None):
    if point is None:
        return None
    recent = stamp if type(stamp) is int and 946684800 <= stamp <= heard else heard
    return {**point, "timestamp": recent, "received_at": heard, "source": "cached", "fix_time_known": False}


def observe_meshcore_tracker_roster(key, roster):
    now = int(time())
    for public_key, contact in roster.items():
        if not isinstance(contact, dict) or not isinstance(public_key, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", public_key):
            continue
        heard = contact.get("last_advert") or contact.get("lastmod")
        if type(heard) is not int or not now - tracker_discovery.retention <= heard <= now:
            continue
        role = contact.get("type")
        point = cached_discovery_point(map_point(contact.get("adv_lat"), contact.get("adv_lon")), heard)
        reason = "Known sensor contact" if role == 4 else "Known position contact" if point else None
        tracker_discovery.observe("meshcore:" + public_key.lower(), ":".join(key), heard, point=point,
                                  reason=reason, label=contact.get("adv_name"), role=DISCOVERY_TYPES.get(role), cached=True)


def observe_meshtastic_tracker_cache(key, nodes):
    now = int(time())
    for node in nodes:
        if node.get("via_mqtt"):
            continue
        heard = node.get("last_heard")
        if type(heard) is not int or not now - tracker_discovery.retention <= heard <= now:
            continue
        try:
            identifier = tracking_id("meshtastic:" + node["id"])
        except (KeyError, TypeError, ValueError):
            continue
        details = node.get("details") or {}
        position = details.get("position")
        position = position if isinstance(position, dict) and position.get("precisionBits") != 0 else {}
        point = cached_discovery_point(meshtastic_place(position), heard, position.get("timestamp"))
        # An incomplete cached User record can omit a role even when another receiver knows it.
        role = meshtastic_discovery_role(node.get("role"))
        reason = "Known tracker role" if tracker_discovery_kind("meshtastic", role) == "tracker" else "Known position report" if point else None
        metrics = details.get("deviceMetrics") or {}
        tracker_discovery.observe(identifier, ":".join(key), heard, point=point, role=role, reason=reason,
                                  label=node.get("name"), battery_percent=metrics.get("batteryLevel"),
                                  battery_v=metrics.get("voltage"), cached=True)


async def scan_meshtastic_tracker_cache(key):
    lock = locks.setdefault(key[1:], asyncio.Lock())
    if lock.locked():
        tracker_scan_due[key] = monotonic() + 5
        return
    try:
        async with lock:
            if not connected(key) or skip_background_read(key):
                return
            device = radios[key]
            known = await asyncio.to_thread(device.scan_nodes)
        observe_meshtastic_tracker_cache(key, known["data"]["nodes"])
    except (OSError, RuntimeError, ValueError, AttributeError, KeyError, TypeError):
        pass  # A subsequent packet or cache refresh can discover the node.


def observe_tracker_weather(key, report):
    if report:
        metrics = report["metrics"]
        tracker_discovery.observe(report["id"], ":".join(key), report["received_at"], label=report.get("label"),
                                  battery_percent=metrics.get("battery_percent"), battery_v=metrics.get("battery_v"))


def save_weather(report):
    if dashboard is not None and report:
        try:
            dashboard.record_weather(report)
        except Exception as error:
            print(f"Could not save weather telemetry: {type(error).__name__}", file=sys.stderr, flush=True)


def record_meshtastic_weather(key, packet):
    if dashboard is None:
        return
    device = radios.get(key)
    interface = getattr(device, "interface", None)
    nodes = getattr(interface, "nodesByNum", None) or {}
    sender = packet.get("from") if isinstance(packet, dict) else None
    entry = nodes.get(sender, {}) if type(sender) is int else {}
    user = entry.get("user", {}) if isinstance(entry, dict) else {}
    label = user.get("longName") or user.get("shortName") if isinstance(user, dict) else None
    save_weather(meshtastic_weather_report(packet, int(time()), label))


def meshcore_weather_contact(roster, prefix):
    if not isinstance(prefix, str) or not re.fullmatch(r"[a-fA-F0-9]{12}", prefix):
        return None
    matches = [(public_key, contact) for public_key, contact in roster.items()
               if isinstance(public_key, str) and re.fullmatch(r"[a-fA-F0-9]{64}", public_key)
               and public_key.lower().startswith(prefix.lower()) and isinstance(contact, dict)]
    return matches[0] if len(matches) == 1 else None


async def record_meshcore_weather_event(key, device, payload):
    if dashboard is None or not isinstance(payload, dict):
        return
    # The poll records its own tagged reply. Other responses and subscribed pushes
    # are attributed only when the complete contact roster resolves the prefix.
    prefix = payload.get("pubkey_pre") or payload.get("pubkey_prefix")
    if "tag" in payload and "timestamp" not in payload and isinstance(prefix, str) and (key, prefix.lower()) in weather_active_requests:
        return
    roster = recent_contact_roster(key, device) or getattr(device, "contacts", {})
    if not isinstance(roster, dict):
        return
    match = meshcore_weather_contact(roster, prefix)
    if match:
        public_key, contact = match
        report = meshcore_weather_report(public_key, payload, int(time()), contact.get("adv_name"))
        observe_tracker_weather(key, report)
        await asyncio.to_thread(save_weather, report)


async def request_meshcore_weather(key, device, public_key, contact):
    """Use the SDK's tracked reply and retain the complete LPP payload, including extensions."""
    prefix = public_key[:12].lower()
    request = (key, prefix)
    response = None

    def collect(event):
        nonlocal response
        if isinstance(event.payload, dict) and "tag" in event.payload:
            response = event.payload

    subscription = device.subscribe(EventType.TELEMETRY_RESPONSE, collect,
                                    attribute_filters={"pubkey_prefix": prefix})
    weather_active_requests.add(request)
    try:
        readings = await asyncio.wait_for(device.commands.req_telemetry_sync(bytes.fromhex(public_key), timeout=15), 20)
        # The SDK's normal return contains only decoded readings. Its matching
        # event also contains the undecoded tail, used by weather extensions.
        payload = response if response is not None and (readings is None or response.get("lpp") == readings) else {"lpp": readings}
        return meshcore_weather_report(public_key, payload, int(time()), contact.get("adv_name"))
    finally:
        weather_active_requests.discard(request)
        device.unsubscribe(subscription)


async def read_meshcore_weather(key, public_key):
    if key[0] != "meshcore":
        raise ValueError("Choose a MeshCore receiver.")
    lock = locks.setdefault(key[1:], asyncio.Lock())
    async with lock:
        if not connected(key):
            raise ValueError("Connect this radio before requesting telemetry.")
        device = radios[key]
        roster = await read_room_contacts(device, timeout=15)
        remember_contact_roster(key, device, roster)
        match = meshcore_weather_contact(roster, public_key[:12])
        if match is None or match[0].lower() != public_key.lower():
            raise ValueError("Save this sensor as a contact on the receiver first.")
        await recover_meshcore_scope(device.commands, ":".join(key))
        report = await request_meshcore_weather(key, device, *match)
    if report is None:
        raise ValueError("The node did not return supported telemetry. Check its access permissions and firmware.")
    observe_tracker_weather(key, report)
    await asyncio.to_thread(dashboard.record_weather, report)
    return {"id": report["id"], "metrics": report["metrics"]}


async def poll_meshcore_weather(key):
    """Periodically request telemetry from saved sensor contacts, releasing the link between nodes."""
    if dashboard is None:
        return
    device = radios.get(key)
    lock = locks.setdefault(key[1:], asyncio.Lock())
    try:
        async with lock:
            if not connected(key) or radios.get(key) is not device or skip_background_read(key):
                return
            roster = await read_room_contacts(device, timeout=15)
            remember_contact_roster(key, device, roster)
        observe_meshcore_tracker_roster(key, roster)
        known = await asyncio.to_thread(dashboard.weather_snapshot, 24, include_history=False)
        weather_ids = {node["node_id"] for node in known["nodes"] if node["protocol"] == "meshcore"}
        candidates = [(public_key, contact) for public_key, contact in roster.items()
                      if isinstance(contact, dict) and isinstance(public_key, str)
                      and re.fullmatch(r"[a-fA-F0-9]{64}", public_key)
                      and (contact.get("type") == 4 or public_key.lower() in weather_ids)]
        for public_key, contact in candidates:
            if meshcore_weather_contact(roster, public_key[:12]) is None:
                continue
            async with lock:
                if not connected(key) or radios.get(key) is not device or skip_background_read(key):
                    return
                await recover_meshcore_scope(device.commands, ":".join(key))
                try:
                    report = await request_meshcore_weather(key, device, public_key, contact)
                except (TimeoutError, OSError, RuntimeError):
                    continue
            observe_tracker_weather(key, report)
            await asyncio.to_thread(save_weather, report)
            await asyncio.sleep(1)
    except (OSError, RuntimeError, TimeoutError, AttributeError, ValueError) as error:
        print(f"Could not read MeshCore weather telemetry: {type(error).__name__}", file=sys.stderr, flush=True)


async def discover_tracking_candidates(key):
    async with locks.setdefault(key[1:], asyncio.Lock()):
        if not connected(key):
            raise ValueError("Connect this radio before finding trackers.")
        device = radios[key]
        if key[0] == "meshcore":
            roster = recent_contact_roster(key, device)
            if roster is None:
                roster = await read_room_contacts(device)
                remember_contact_roster(key, device, roster)
            nodes = [(node_id, value.get("adv_name")) for node_id, value in roster.items() if isinstance(value, dict)]
        else:
            known = await asyncio.to_thread(device.scan_nodes)
            nodes = [(node["id"], node.get("name")) for node in known["data"]["nodes"]]
    candidates = []
    for node_id, label in nodes:
        try:
            identifier = tracking_id(f"{key[0]}:{node_id}")
        except ValueError:
            continue
        candidates.append({"id": identifier, "protocol": key[0], "node_id": node_id,
                           "label": label.strip()[:80] if isinstance(label, str) and label.strip() else node_id[:12]})
    return {"candidates": sorted(candidates, key=lambda node: (node["label"].casefold(), node["id"]))}


async def seed_tracker_position(key, tracker):
    # Use cache only for a last known pin while waiting for a live position report.
    protocol, node_id = tracker.split(":", 1)
    if protocol != key[0]:
        return
    received_at = int(time())
    async with locks.setdefault(key[1:], asyncio.Lock()):
        if not connected(key):
            return
        device = radios[key]
        if protocol == "meshcore":
            result = await asyncio.wait_for(device.commands.export_contact(bytes.fromhex(node_id)), 5)
            report = (meshcore_position_report(result.payload.get("uri"), node_id, received_at)
                      if result is not None and result.type == EventType.CONTACT_URI else None)
            point = report[1] if report else None
        else:
            known = await asyncio.to_thread(device.scan_nodes)
            node = next((node for node in known["data"]["nodes"] if node["id"] == node_id), None)
            position = (node.get("details") or {}).get("position") if node else None
            point = meshtastic_place(position)
            if point is not None:
                stamp = position.get("timestamp") or position.get("time")
                known_time = type(stamp) is int and 946684800 <= stamp <= received_at
                point.update(report_id=f"cache:{node_id}", timestamp=stamp if known_time else received_at,
                             received_at=received_at, fix_time_known=known_time)
    if point is not None:
        await asyncio.to_thread(record_tracking_observation, key, tracker, {**point, "source": "cached"}, received_at)


def tracking_request(request):
    global watched_trackers
    operation = request.get("op")
    if operation == "discover":
        if not request.get("radio"):
            raise ValueError("Choose a connected radio to find trackers.")
        work = asyncio.run_coroutine_threadsafe(discover_tracking_candidates(profile(request["radio"])), loop)
        try:
            return work.result(timeout=60)
        except TimeoutError:
            work.cancel()
            raise ValueError("The radio took too long to list its nodes. Try Find trackers again.") from None
    if operation not in {"save", "clear", "remove"}:
        raise ValueError("Choose a tracker action.")
    tracker = tracking_id(request.get("id"))
    key = profile(request["radio"]) if operation == "save" and request.get("radio") else None
    if operation in {"clear", "remove"} and request.get("confirm") is not True:
        raise ValueError("Confirm before deleting tracker history.")
    with tracking_preferences_lock:
        if operation == "save":
            new = tracker not in watched_trackers
            dashboard.save_tracker(tracker, request.get("label"), request.get("stale_minutes", 15),
                                   request.get("retention_days", 7))
            watched_trackers = watched_trackers | {tracker}
        elif operation == "remove":
            dashboard.remove_tracker(tracker)
            watched_trackers = watched_trackers - {tracker}
        else:
            dashboard.clear_tracker_history(tracker)
    if operation == "save" and new:
        candidate = tracker_discovery.get(tracker, int(time()))
        if candidate and candidate.get("latest"):
            receiver = candidate["latest"].get("receiver") or candidate["receivers"][0]
            point = {**candidate["latest"], "source": "cached", "report_id": f"discovery:{tracker}"}
            record_tracking_observation(profile(receiver), tracker, point, int(time()))
        if candidate and not candidate.get("cached"):
            dashboard.record_tracker_heard(tracker, candidate["last_heard"], battery_percent=candidate.get("battery_percent"))
    if operation == "save" and new and key and connected(key):
        work = asyncio.run_coroutine_threadsafe(seed_tracker_position(key, tracker), loop)
        try:
            work.result(timeout=7)
        except TimeoutError:
            work.cancel()
        except (OSError, RuntimeError, ValueError):
            pass  # The watch is already saved. A valid position report can fill it later.
    return {"ok": True}


def recent_direct_repeaters(key, device):
    route = direct_trace_routes.get(key)
    if route is not None and route[0] is device and route[1] > monotonic():
        return route[2]
    direct_trace_routes.pop(key, None)
    return ()


async def trace_node_path(key, args):
    destination = args.get("destination_id") if isinstance(args, dict) else None
    meshcore = key[0] == "meshcore"
    pattern = r"[0-9a-f]{64}" if meshcore else r"![0-9a-f]{8}"
    if not isinstance(destination, str) or re.fullmatch(pattern, destination, re.IGNORECASE) is None:
        raise ValueError("Choose a valid trace destination for this radio.")
    device = await connect(key)
    if meshcore:
        contacts = recent_contact_roster(key, device)
        outbound, inbound = await trace_meshcore(device, destination.lower(),
                                                direct_repeaters=recent_direct_repeaters(key, device), contacts=contacts)
    else:
        cancelled = threading.Event()
        try:
            outbound, inbound = await asyncio.to_thread(trace_meshtastic, device, destination.lower(), cancel=cancelled)
        finally:
            cancelled.set()
    if outbound:
        outbound = [{"id": "self", "label": "This radio", "snr": None}, *outbound]
    if inbound:
        label = outbound[-1]["label"] if outbound else destination
        inbound = [{"id": destination.lower(), "label": label, "snr": None}, *inbound]
    return {"event": "trace_path", "data": {"outbound": outbound, "inbound": inbound}}


async def room_action(key, action, args):
    if key[0] != "meshcore":
        raise ValueError("Choose a MeshCore radio to use room servers.")
    room_key = room_public_key(args.get("room_key"))
    admin_login = action == "room_admin_login"
    admin_status = action == "room_admin_status"
    admin_settings = action in ROOM_SETTINGS_ACTIONS
    joining = action == "room_join"
    text = args.get("password", "") if joining or admin_login else args.get("msg")
    if not admin_status and not admin_settings:
        validate_room_text(text, password=joining or admin_login)
    if admin_login and not text:
        raise ValueError("Enter the room's admin password.")
    device = await connect(key)
    sessions = room_sessions.setdefault(key, {})
    session = sessions.get(room_key)
    if admin_status or admin_settings:
        if session is None or not session.is_admin:
            raise ValueError("Sign in with this room's admin password first.")
        await recover_meshcore_scope(device.commands, ":".join(key))
        if admin_settings:
            return await remote_room_settings(key, device, room_key, sessions, action, args)
        status = await read_room_admin(device, room_key, session)
        return {"event": "room_admin_status", "data": {"room_key": room_key, "room_name": session.room_name, **status}}
    roster = recent_contact_roster(key, device)
    if admin_login:
        await recover_meshcore_scope(device.commands, ":".join(key))
        sessions.pop(room_key, None)
        signed_in = await verify_room_admin(device, room_key, text, roster=roster)
        if session is not None:
            signed_in = replace(signed_in, last_timestamp=session.last_timestamp, cli_clock=session.cli_clock)
        session = sessions[room_key] = signed_in
        return {"event": "room_admin_login", "data": {"room_key": room_key, "room_name": session.room_name,
                                                      **room_access(session)}}
    if not joining:
        if session is None:
            raise ValueError("Join the room before posting.")
        if session.can_post is False:
            raise ValueError("This room login is read-only.")
    if not joining and (roster is None or room_key not in roster):
        # A post addresses the destination by prefix, unlike the full-key login.
        roster = await read_room_contacts(device)
        remember_contact_roster(key, device, roster)
        room_name = room_name_from_roster(roster, room_key)
    else:
        room_name = await validated_room_name(device, room_key, roster)
    await recover_meshcore_scope(device.commands, ":".join(key))
    data = {"room_key": room_key, "room_name": room_name}
    if joining:
        sessions.pop(room_key, None)
        joined = await join_room(device, room_key, text, room_name=room_name)
        if session is not None:
            joined = replace(joined, last_timestamp=session.last_timestamp, cli_clock=session.cli_clock)
        session = sessions[room_key] = joined
        return {"event": "room_joined", "data": {**data, **room_access(session)}}
    try:
        sessions[room_key] = await post_to_room(device, room_key, text, session)
    except RoomPostUnconfirmed:
        sessions.pop(room_key, None)
        raise
    return {"event": "room_posted", "data": data}


async def remote_room_settings(key, device, room_key, sessions, action, args):
    # The SDK addresses CLI messages by the six-byte contact prefix. Check the roster
    # and then ask that destination for its full public key before making any changes.
    roster = recent_contact_roster(key, device)
    if roster is None or room_key not in roster:
        roster = await read_room_contacts(device)
        remember_contact_roster(key, device, roster)
    room_name_from_roster(roster, room_key)
    await validated_room_name(device, room_key, roster)
    session = sessions[room_key]
    if session.last_timestamp and not session.cli_clock:
        # The last post can have an app-assigned timestamp slightly ahead of the RTC.
        # Let the companion clock pass it before asking firmware to send a CLI command.
        try:
            async with asyncio.timeout(8):
                while await companion_clock(device) <= session.last_timestamp:
                    await asyncio.sleep(0.25)
        except TimeoutError:
            raise RuntimeError("Wait for the radio clock to catch up to the last room post, then try again.") from None
    deadline = asyncio.get_running_loop().time() + ROOM_SETTINGS_TIMEOUT

    async def read_inbox(timeout):
        with meshcore_inbox_log.checking(key, "room_admin"):
            result = clean(await device.commands.get_msg(timeout=timeout))
            meshcore_inbox_log.reply(key, result)
        return result if isinstance(result, dict) else {}

    async def retain_message(result):
        result = await normalize_meshcore_message(key, device, result)
        if dashboard is not None and not pending_meshcore_messages.get(key):
            # Keep the endpoint lock until a journal write finishes, even if the HTTP
            # caller times out. A retry must not save the same dequeued text twice.
            write = asyncio.create_task(asyncio.to_thread(
                dashboard.record_radio_result, ":".join(key), "get_msg", {}, result))
            try:
                await asyncio.shield(write)
                return
            except asyncio.CancelledError:
                outcome, = await asyncio.gather(write, return_exceptions=True)
                if isinstance(outcome, BaseException):
                    pending_meshcore_messages.setdefault(key, deque()).append(result)
                raise
            except Exception as error:
                print(f"Local dashboard history write failed: {type(error).__name__}", file=sys.stderr, flush=True)
        pending_meshcore_messages.setdefault(key, deque()).append(result)

    async def command(text):
        sessions[room_key] = replace(session, cli_clock=True)
        return await send_room_command(device, room_key, text, read_inbox, retain_message, deadline=deadline)

    try:
        identity = await command("get public.key")
    except RoomCommandTimeout:
        raise RuntimeError("The room server did not return its public key. Check the path and admin sign-in.") from None
    if identity.strip().lower() != f"> {room_key}":
        raise ValueError("The room server did not confirm the selected room's full public key.")
    if action == "room_admin_settings":
        event = action
        data = await read_remote_room_settings(command)
    else:
        event = "room_admin_settings_saved"
        data = await save_remote_room_settings(command, args.get("changes"))
    session = sessions[room_key]
    if name := data.get("name"):
        session = sessions[room_key] = replace(session, room_name=name)
    return {"event": event, "data": {"room_key": room_key, "room_name": session.room_name, **data}}


def room_host_ports():
    """List local USB ports without opening one."""
    in_use = {key[1:] for key in (*tuple(radios), *tuple(connecting))} | set(connection_targets)
    ports = []
    for port in list_ports.comports():
        if port.vid is None:
            continue
        try:
            _, transport, address = profile(f"meshcore:usb:{port.device}")
        except ValueError:
            continue
        ports.append({"address": address, "label": port.description or address,
                      "in_use": (transport, address) in in_use})
    return ports


async def room_host_operation(operation, address, expected_key, changes):
    _, transport, address = profile(f"meshcore:usb:{address}")
    endpoint = transport, address
    async with locks.setdefault(endpoint, asyncio.Lock()):
        if endpoint in connection_targets or any(key[1:] == endpoint for key in (*radios, *connecting)):
            raise ValueError("Disconnect the saved radio on this USB port before configuring the room server.")
        if operation == "read":
            function, args = read_room_host, (address,)
        elif operation == "save":
            function, args = configure_room_host, (address, expected_key, changes)
        else:
            function = {"announce": announce_room_host, "sync_clock": sync_room_host_clock}[operation]
            args = address, expected_key
        work = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            # Keep the port lock until the serial worker actually closes it.
            await asyncio.gather(work, return_exceptions=True)
            raise


async def execute(key, action, args, *, background=False, resume=False):
    endpoint = key[1:]
    resuming = action == "overview" and resume and not background
    if (action == "disconnect" or resuming) and await radio_was_removed(key):
        raise RemovedRadio()
    if action == "disconnect":
        return await disconnect(key)
    if resuming:
        paused_endpoints.discard(endpoint)  # Connect resumes a radio that Disconnect paused.
    if background and skip_background_read(key):
        return {"skipped": True}
    if endpoint in paused_endpoints:
        # Say so at once, instead of after waiting for the radio behind a connection that Disconnect declined.
        raise RuntimeError(CONNECTION_PAUSED)
    if action == "scan_nodes":
        return await scan_nodes(key)
    # Serialize profiles sharing one physical endpoint, while independent radios run concurrently.
    async with locks.setdefault(endpoint, asyncio.Lock()):
        if await radio_was_removed(key):
            if background:
                return {"skipped": True}
            raise RemovedRadio()
        if background and skip_background_read(key):
            return {"skipped": True}
        if action == "get_msg" and key[0] == "meshcore":
            return await execute_meshcore_inbox(key, args, background)
        if action == "get_radio_settings":
            return await read_radio_settings(key)
        if action == "node_map":
            return await read_node_map(key)
        if action == "trace_path":
            return await trace_node_path(key, args)
        if action in {"get_lora_settings", "set_lora_settings"}:
            return await meshtastic_lora_settings(key, action, args)
        if action in {"get_meshtastic_device_config", "set_meshtastic_device_config"}:
            return await meshtastic_device_settings(key, action, args)
        if action in {"get_editable_settings", "set_editable_settings"}:
            return await editable_radio_settings(key, action, args)
        if action in CHANNEL_LIBRARY_ACTIONS:
            if action == "scan_channel_library" and args.get("on_add") is True:
                if not await asyncio.to_thread(dashboard.channel_import_pending, ":".join(key)):
                    return {"skipped": True}
            library = ChannelLibrary(dashboard, key, await connect(key))
            if action == "scan_channel_library":
                return await library.scan()
            if action == "read_library_slot":
                return await library.verify_slot(args["slot"])
            if action == "unload_library_channel":
                return await library.change(args["slot"], args["expected"])
            return await library.change(args["slot"], args["expected"], args["channel_id"])
        if action == "send_chan_msg":
            name = args.pop("expected_channel_name", None)
            channel_id = args.pop("expected_channel_id", None)
            if dashboard is not None and isinstance(name, str):
                await asyncio.to_thread(dashboard.verify_channel_destination, ":".join(key), args.get("chan"), name, channel_id)
        if action == "import_meshcore_contact":
            if key[0] != "meshcore":
                raise ValueError("Choose a MeshCore radio to add this contact.")
            contact = parse_contact(**args)
            saved = await save_contact(await connect(key), contact)
            contact_rosters.pop(key, None)
            result = {"event": "meshcore_contact", "data": saved}
        elif action in ROOM_ACTIONS:
            result = await room_action(key, action, args)
            args = {} if action in {"room_join", "room_admin_login"} else args
        else:
            result = await execute_command(key, action, args)
        if action == "overview" and isinstance(result, dict) and diagnostics.sample_due(key):
            diagnostics.record_sample(key, key[0], diagnostics_fields(result.get("get_stats_radio"), result.get("get_stats_core")))
        return await save_action_result(key, action, args, result)


async def execute_meshcore_inbox(key, args, background):
    with meshcore_inbox_log.checking(key, "automatic" if background else "manual"):
        try:
            pending = pending_meshcore_messages.get(key)
            if pending:
                result = pending[0]
                meshcore_inbox_log.record(key, "buffered_reply", event=result.get("event"))
            else:
                result = await execute_command(key, "get_msg", args)
            is_message = isinstance(result, dict) and result.get("event") in {"contact_message", "channel_message"}
            saved = await save_action_result(key, "get_msg", args, result)
            if pending and (dashboard is None or "dashboard_error" not in saved):
                pending.popleft()
            if is_message:
                if message := saved.get("saved_message"):
                    meshcore_inbox_log.record(key, "journal_saved", id=message["id"])
                elif "dashboard_error" in saved:
                    meshcore_inbox_log.record(key, "journal_failed")
                else:
                    meshcore_inbox_log.record(key, "journal_no_entry", store_available=dashboard is not None)
            return saved
        except asyncio.CancelledError:
            meshcore_inbox_log.record(key, "check_cancelled")
            raise
        except Exception as error:
            meshcore_inbox_log.record(key, "check_failed", error=type(error).__name__)
            raise


async def save_action_result(key, action, args, result):
    if dashboard is None or not isinstance(result, dict) or "saved_message" in result:
        # Meshtastic texts are journaled when they arrive.
        return result
    try:
        return await asyncio.to_thread(dashboard.record_radio_result, ":".join(key), action, args, result)
    except Exception as exc:
        print(f"Local dashboard history write failed: {type(exc).__name__}", file=sys.stderr, flush=True)
        return {**result, "dashboard_error": "The radio replied, but the shared dashboard data could not be saved."}


async def remove_radio_profile(key):
    endpoint = key[1:]
    radio_id = ":".join(key)
    # Take the profile out of the shared list at once. Closing the radio still waits for its turn, and leaves the
    # radio connected if it was added again meanwhile. Only the removal that took the profile out records it.
    _, taken = await asyncio.to_thread(dashboard.take_profile, radio_id)
    removed = await radio_was_removed(key)
    async with locks.setdefault(endpoint, asyncio.Lock()):
        if await radio_was_removed(key):
            direct_trace_routes.pop(key, None)
            pending_meshcore_messages.pop(key, None)
            target = connection_targets.get(endpoint)
            if target is not None and target.key == key:
                connection_targets.pop(endpoint)
            if key in connecting:
                unwanted.add(key)  # The connection task releases the radio when it finishes opening.
            try:
                await close(key)
            except Exception as error:
                print(f"Removed radio cleanup failed: {type(error).__name__}", file=sys.stderr, flush=True)
            diagnostics.forget(key)
            if taken:
                record_connection_event(key, "removed")
        elif removed:
            # The radio was added again while this removal waited for its turn. Keep it and its connection.
            raise RuntimeError("This radio was added again while it was being removed.")
        return await asyncio.to_thread(dashboard.snapshot)


async def disconnect(key):
    port = key[1:]
    # Pause right away, including when another request holds the endpoint lock.
    was_paused = port in paused_endpoints
    paused_endpoints.add(port)
    target = connection_targets.pop(port, None)
    attempts = opening(key)
    if not was_paused:
        affected = target.key if target else next(iter(attempts), key)
        record_connection_event(affected, "disconnected")
    if attempts:
        # Don't wait for a radio that is still connecting, or for its lock. It is closed as soon as it connects.
        unwanted.update(attempts)
        turn = asyncio.create_task(take_turn(port))
        disconnecting.setdefault(port, set()).add(turn)
        return {"connected": False}
    task = asyncio.create_task(close_in_turn(key))
    pending_closes.add(task)
    task.add_done_callback(pending_closes.discard)
    # If this request runs out of time waiting for its turn, the close still happens once the radio is free.
    await asyncio.shield(task)
    return {"connected": False}


async def close_in_turn(key):
    """Close every radio on this port or Bluetooth address once it is this Disconnect's turn."""
    port = key[1:]
    async with locks.setdefault(port, asyncio.Lock()):
        for other in list(radios):
            if other[1:] == port:  # Either firmware profile: Disconnect frees the port or Bluetooth link.
                await close(other)
    # A request ahead of this one may have started a connection that is still opening. Close it once it connects.
    unwanted.update(opening(key))


async def take_turn(port):
    """Wait in line for the radio, for a Disconnect that answered at once. The requests ahead of it were already
    waiting when Disconnect was pressed, so connect() fails them until this gets its turn."""
    try:
        async with locks.setdefault(port, asyncio.Lock()):
            pass
    finally:
        turns = disconnecting.get(port, set())
        turns.discard(asyncio.current_task())
        if not turns:
            disconnecting.pop(port, None)


def opening(key):
    """Connections still opening on this radio's port or Bluetooth address, as either firmware. A finished one
    stays in connecting for a moment, so check that it is still running."""
    return [other for other, attempt in connecting.items() if other[1:] == key[1:] and not attempt.done()]


def link_check(key):
    """What to check when a radio stops answering, by how it is connected."""
    if key[1] == "usb":
        return f"the USB cable on {key[2]} and that the radio is on"
    return "that the radio is on and in Bluetooth range"


async def reconnect_meshtastic_config(key):
    await close(key)
    return await connect(key)


async def edit_meshtastic_settings(key, radio, section, revision, changes):
    try:
        return await asyncio.to_thread(editable_settings, radio, section=section, revision=revision, changes=changes)
    except EditableSettingsReadError as exc:
        if changes is not None and exc.pending is None:
            raise RuntimeError("Could not read the settings before saving. Read them again before retrying.") from None
        try:
            radio = await reconnect_meshtastic_config(key)
            if exc.pending is not None:
                return await asyncio.to_thread(finish_editable_settings, radio, exc.pending, from_handshake=True)
            return await asyncio.to_thread(editable_settings, radio, section=section, from_handshake=True)
        except (Exception, SystemExit):
            if exc.pending is not None:
                raise RuntimeError("The radio did not confirm the save. Reconnect and read its settings before retrying.") from None
            raise RuntimeError(f"Could not read the settings after reconnecting. Check {link_check(key)} and try again.") from None
    except SystemExit:
        raise RuntimeError("Meshtastic refused this request. Check the values and try again.") from None


async def editable_radio_settings(key, action, args):
    saving = action == "set_editable_settings"
    allowed = {"section", "revision", "changes"} if saving else {"section"}
    if not isinstance(args, dict) or args.keys() - allowed:
        raise ValueError("Choose a settings section and enter its settings.")
    section = args.get("section")
    if (saving or section is not None) and (not isinstance(section, str) or not section):
        raise ValueError("Choose a settings section to open.")
    revision, changes = args.get("revision"), args.get("changes")
    if saving and (not isinstance(revision, str) or not revision or not isinstance(changes, dict) or not changes):
        raise ValueError("Read the current settings and enter the changes to save.")
    radio = await connect(key)
    if key[0] == "meshtastic":
        work = edit_meshtastic_settings(key, radio, section, revision, changes)
    else:
        if saving or section == "scope":
            await recover_meshcore_scope(radio.commands, ":".join(key))
        if not saving:
            return await read_meshcore_editor(radio.commands, section, transport=key[1])
        work = write_meshcore_editor(radio.commands, section, revision, changes, transport=key[1])
    # Keep the endpoint locked until the settings operation finishes, even if the HTTP request times out.
    task = asyncio.create_task(work)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.gather(task, return_exceptions=True)
        raise


async def meshtastic_lora_settings(key, action, args):
    if key[0] != "meshtastic":
        raise ValueError("These LoRa settings are available for Meshtastic radios.")
    device = await connect(key)
    if action == "get_lora_settings":
        try:
            saved = await asyncio.to_thread(device.read_lora_settings)
        except Exception:
            try:
                device = await reconnect_meshtastic_config(key)
                saved = device.just_connected_lora_settings()
            except Exception:
                raise RuntimeError(f"Could not read LoRa settings after reconnecting. Check {link_check(key)}, "
                                   "then try Read settings again.") from None
        return lora_config_view(saved)
    expected, changed = await asyncio.to_thread(device.write_lora_settings, **args)
    if not changed:
        return expected

    editable = {"hop_limit": "hop limit", "tx_enabled": "transmit enabled", "tx_power": "transmit power"}
    requested = ("region", "preset", "frequency_slot", "frequency_override",
                 *(field for field in editable if args.get(field) is not None))
    verified = None
    for attempt in range(2):
        try:
            saved = await asyncio.to_thread(device.read_lora_settings)
        except Exception:
            try:
                # The radio may restart after applying the write. Reconnect without resending it.
                device = await reconnect_meshtastic_config(key)
                saved = device.just_connected_lora_settings()
            except Exception:
                break
        verified = lora_config_view(saved)
        mismatched = [field for field in requested if verified["settings"][field] != expected["settings"][field]]
        if not mismatched:
            return verified
        if attempt == 0:
            await asyncio.sleep(0.4)
    if verified is not None:
        if all(field in editable for field in mismatched):
            fields = ", ".join(editable[field] for field in mismatched)
            return {**verified, "warning": f"The radio reported different values for {fields}. "
                    "The editor shows the settings read back from the radio."}
        raise RuntimeError("The radio reported different LoRa settings after saving. Read its current settings before retrying.")
    raise RuntimeError("The settings were sent, but the radio did not confirm them. Read the settings again before retrying.")


async def read_meshtastic_device_config(key, device):
    try:
        return device, await asyncio.to_thread(device.read_device_settings)
    except Exception:
        device = await reconnect_meshtastic_config(key)
        return device, device.just_connected_device_settings()


async def meshtastic_device_settings(key, action, args):
    if key[0] != "meshtastic":
        raise ValueError("Choose a Meshtastic radio to use these device settings.")
    try:
        device, current = await read_meshtastic_device_config(key, await connect(key))
    except Exception as exc:
        raise RuntimeError(f"Could not read Meshtastic device settings. {exc}") from None
    if action == "get_meshtastic_device_config":
        return device.device_config_view(current)
    previous = device.device_config_view(current)["settings"]
    send_error = None
    try:
        changed = await asyncio.to_thread(device.write_device_settings, current, **args)
    except RuntimeError as exc:
        # A lost send reply is ambiguous. Read back the settings without resending the write.
        send_error = exc
        changed = True
    if not changed:
        return device.device_config_view(current)

    expected = {"role": args["role"], "rebroadcast_mode": args["rebroadcast_mode"]}
    verified = None
    for attempt in range(2):
        try:
            device, saved = await read_meshtastic_device_config(key, device)
        except Exception:
            break
        verified = device.device_config_view(saved)
        if verified["settings"] == expected:
            return verified
        if attempt == 0:
            await asyncio.sleep(0.4)
    if verified is not None:
        if send_error and verified["settings"] == previous:
            # The send failed and the radio kept its old settings, so say why rather than calling it a mismatch.
            raise RuntimeError(f"{send_error} The radio still reports its previous settings.")
        return {**verified, "warning": "The radio reported different values after the save. The panel shows its last reported settings."}
    raise RuntimeError("Could not verify the device settings after saving. Reconnect and read them before retrying. Use USB if Bluetooth is unavailable.")


def settings_section(name, *entries):
    fields = []
    for label, value, *units in entries:
        if not isinstance(value, (str, bool, int, float)) or (isinstance(value, str) and not value.strip()):
            continue
        if isinstance(value, float) and not isfinite(value):
            continue
        if units:
            value = f"{value} {units[0]}"
        fields.append({"label": label, "value": value})
    return {"name": name, "fields": fields}


def config_enum(config, field):
    enum = config.DESCRIPTOR.fields_by_name[field].enum_type
    number = getattr(config, field)
    value = enum.values_by_number.get(number)
    return value.name if value else str(number)


async def read_radio_settings(key):
    device = radios.get(key)
    if device is None or not device.is_connected:
        return {"skipped": True}
    if isinstance(device, MeshtasticRadio):
        sections = await asyncio.to_thread(meshtastic_settings_sections, device)
    else:
        sections = await meshcore_settings_sections(device.commands)
    return {"event": "radio_settings", "data": {"sections": [section for section in sections if section["fields"]]}}


def meshtastic_settings_sections(device):
    lora = device.read_lora_settings()
    profile = device.run("send_appstart")["data"]
    hardware = device.run("send_device_query")["data"]
    local = device.interface.localNode.localConfig
    role = config_enum(local.device, "role").replace("_", " ").title() if local.HasField("device") else None
    rebroadcast = config_enum(local.device, "rebroadcast_mode").replace("_", " ").title() if local.HasField("device") else None
    region = config_enum(lora, "region")
    preset = config_enum(lora, "modem_preset").replace("_", " ").title() if lora.use_preset else "Custom"
    return [
        settings_section("Device", ("Node name", profile.get("name")), ("Short name", profile.get("short_name")),
                         ("Hardware model", hardware.get("model")), ("Firmware version", hardware.get("ver")),
                         ("Role", role), ("Rebroadcast mode", rebroadcast), ("Channel slots", hardware.get("max_channels"))),
        settings_section("LoRa", ("Region", "Not set" if region == "UNSET" else region.replace("_", " ")),
                         ("Modem preset", preset), ("Frequency slot", lora.channel_num or "Automatic"),
                         ("Fixed frequency", lora.override_frequency or None, "MHz"),
                         ("Bandwidth", lora.bandwidth if not lora.use_preset else None, "kHz"),
                         ("Spreading factor", lora.spread_factor if not lora.use_preset else None),
                         ("Coding rate", lora.coding_rate if not lora.use_preset else None),
                         ("Hop limit", lora.hop_limit), ("Transmit enabled", lora.tx_enabled),
                         ("Transmit power", f"{lora.tx_power} dBm" if lora.tx_power else "Automatic")),
    ]


async def meshcore_settings_sections(commands):
    profile = await commands.send_appstart()
    if profile is None or profile.type != EventType.SELF_INFO:
        raise RuntimeError("The radio did not return its current settings. Try refreshing settings again.")
    current = profile.payload or {}
    device = await commands.send_device_query()
    hardware = (device.payload or {}) if device is not None and device.type == EventType.DEVICE_INFO else {}
    autoadd_result = await commands.get_autoadd_config()
    autoadd = (autoadd_result.payload or {}) if autoadd_result is not None and autoadd_result.type == EventType.AUTOADD_CONFIG else {}
    tuning_result = await commands.get_tuning()
    tuning = (tuning_result.payload or {}) if tuning_result is not None and tuning_result.type == EventType.TUNING_PARAMS else {}
    return [
        settings_section("Device", ("Node name", current.get("name")), ("Hardware model", hardware.get("model")),
                         ("Firmware version", hardware.get("ver")), ("Channel slots", hardware.get("max_channels")),
                         ("Contact limit", hardware.get("max_contacts"))),
        settings_section("LoRa", ("Frequency", current.get("radio_freq"), "MHz"),
                         ("Bandwidth", current.get("radio_bw"), "kHz"),
                         ("Spreading factor", current.get("radio_sf")), ("Coding rate", current.get("radio_cr")),
                         ("Transmit power", current.get("tx_power"), "dBm"),
                         ("Maximum transmit power", current.get("max_tx_power"), "dBm")),
        settings_section("Contacts and routing", ("Add contacts manually", current.get("manual_add_contacts")),
                         ("Auto-add flags", autoadd.get("config")), ("Auto-add hop limit", autoadd.get("max_hops")),
                         ("Path hash mode", hardware.get("path_hash_mode")),
                         ("Multiple acknowledgements", current.get("multi_acks"))),
        settings_section("Announcement and telemetry", ("Advertisement location policy", current.get("adv_loc_policy")),
                         ("Basic telemetry mode", current.get("telemetry_mode_base")),
                         ("Location telemetry mode", current.get("telemetry_mode_loc")),
                         ("Environment telemetry mode", current.get("telemetry_mode_env"))),
        # The radio reports both tuning values multiplied by 1000. The settings editor shows them divided back.
        settings_section("Tuning", ("Receive delay base (× 1000)", tuning.get("rx_delay")),
                         ("Airtime factor (× 1000, 1000 = 1.0)", tuning.get("airtime_factor"))),
    ]


def remote_name(device, contact):
    """Name another node from the radio's saved contacts, or by the start of its public key."""
    key = str(contact or "").strip().lower()
    return (device.contacts.get(key) or {}).get("adv_name") or f"contact {key[:12]}"


async def execute_command(key, action, args):
    supported = MESHTASTIC_ACTIONS if key[0] == "meshtastic" else ACTIONS
    if action not in supported and action not in {"overview", "remove_channel"}:
        raise ValueError("This command is unavailable for the selected firmware.")
    device = await connect(key)
    async def run(name, params):
        if isinstance(device, MeshtasticRadio):
            try:
                return await asyncio.to_thread(device.run, name, **params)
            except SystemExit:
                # The Meshtastic library calls sys.exit() on some bad values. Fail this request, not the radio loop.
                raise RuntimeError("Meshtastic refused this request. Check the values you entered and try again.") from None
        method = getattr(device.commands, name)
        inspect.signature(method).bind(**params)
        result = clean(await method(**params))
        if key[0] == "meshcore" and name == "get_msg":
            meshcore_inbox_log.reply(key, result)
        if name in REMOTE_REQUESTS:
            if result is None:
                raise RuntimeError(f"No reply from {remote_name(device, params.get('contact'))}. Check that it is in "
                                   "range and saved in this radio’s contacts. Repeaters and room servers answer only "
                                   "radios that have logged in.")
            contact = device.contacts.get(str(params.get("contact") or "").strip().lower()) or {}
            if name == "req_status_sync" and isinstance(result, dict) and contact.get("type") == ROOM_TYPE:
                counters = room_post_counters(result.get("rx_airtime"))
                result = {field: value for field, value in result.items() if field != "rx_airtime"} | counters
            return {"event": REMOTE_REQUESTS[name], "data": result if isinstance(result, dict) else {"readings": result}}
        if not isinstance(result, dict):
            # Some readings, such as get_path_hash_mode, return a bare value instead of an event.
            result = {"event": name.removeprefix("get_"), "data": {name.removeprefix("get_"): result}}
        return result
    if action == "overview":
        return {name: await run(name, {}) for name in OVERVIEW if name in supported}
    if key[0] == "meshcore":
        radio_id = ":".join(key)
        if action not in READ and action != "get_msg":
            await recover_meshcore_scope(device.commands, radio_id)
        if action == "send_chan_msg" and dashboard is not None:
            slot = args.get("chan")
            if type(slot) is not int or not 0 <= slot <= 255:
                raise ValueError("Choose a channel slot from 0 to 255.")
            setting = await asyncio.to_thread(dashboard.channel_scope, radio_id, slot)
            if setting:
                return await send_scoped_channel(device.commands, radio_id, setting, args)
        if action == "remove_channel":
            return await remove_meshcore_channel(device.commands, **args)
        if action == "set_channel":
            if args.pop("only_if_empty", False):
                index = args.get("channel_idx")
                if await read_meshcore_secondary_slot(device.commands, index):
                    raise ValueError(f"Slot {index} is no longer empty. Choose another slot.")
            if args.get("channel_secret"):
                args["channel_secret"] = bytes.fromhex(args["channel_secret"])
    if key[0] == "meshcore" and action == "get_msg":
        # A late management reply can arrive even after a browser timeout or restart.
        result = await run(action, args)
        for _ in range(8):
            if room_command_reply(result) is None:
                return await normalize_meshcore_message(key, device, result)
            meshcore_inbox_log.record(key, "room_reply_filtered")
            result = await run(action, args)
        if room_command_reply(result) is not None:
            meshcore_inbox_log.record(key, "room_reply_filtered")
            return {"event": "no_more_messages", "data": {}}
        return await normalize_meshcore_message(key, device, result)
    result = await run(action, args)
    if key[0] == "meshcore" and action == "get_contacts" and not args.get("lastmod"):
        remember_contact_roster(key, device, result.get("data") if result.get("event") == "contacts" else None)
    if key[0] == "meshcore" and action == "remove_contact":
        contact_rosters.pop(key, None)
    return result


async def normalize_meshcore_message(key, device, result):
    if result.get("event") in {"channel_message", "contact_message"}:
        data = result["data"]
        # The SDK already decoded the hash count. 0xff identifies a direct route without a count.
        length = data.get("path_len")
        if length == 255:
            data["directRoute"] = True
        elif type(length) is int and 0 <= length <= 63:
            data["hops"] = length
        if result["event"] == "contact_message":
            data.update(await room_post_fields(device, data, room_sessions.get(key, {})))
    return result


async def discover():
    # Radios connect over USB. Skip other serial ports, such as a Mac's debug console and the ports
    # of paired Bluetooth headphones and speakers.
    results = [{"transport": "usb", "address": p.device, "label": p.description}
               for p in list_ports.comports() if p.vid is not None]
    try:
        addresses = {address for transport, address in connection_targets if transport == "ble"}
        found = await ble_signals.scan(BleakScanner, addresses)
    except Exception as exc:
        # Keep the serial ports when Bluetooth is off or unavailable.
        reason = str(exc) or type(exc).__name__
        if DISTRIBUTION == "docker" and isinstance(exc, FileNotFoundError):
            reason = "this container has no Bluetooth. Add compose.bluetooth.yaml to use it."
        return {"devices": results, "bluetooth_error": reason}
    for device, adv in found.values():
        label, protocol = bluetooth_radio(device, adv)
        if protocol:
            result = {"transport": "ble", "address": device.address,
                      "label": label or device.address, "protocol": protocol}
            rssi = advertisement_rssi(adv)
            if rssi is not None:
                result["ble_rssi"] = rssi
            results.append(result)
    return {"devices": results, "bluetooth_error": None}


def proc_address(host, port):
    return "%08X:%04X" % (int.from_bytes(socket.inet_aton(host), sys.byteorder), port)


def same_user(peer, local):
    """On Linux, tell whether a loopback client belongs to this account, from the kernel's socket table."""
    if not sys.platform.startswith("linux") or not peer[0].startswith("127."):
        return False
    try:
        rows = Path("/proc/net/tcp").read_text("ascii").splitlines()[1:]
        client, server = proc_address(*peer[:2]), proc_address(*local[:2])
    except (OSError, ValueError):
        return False
    for row in rows:
        fields = row.split()
        if len(fields) > 7 and fields[1] == client and fields[2] == server:
            return int(fields[7]) == os.getuid()
    return False


def catalog(protocol="meshcore"):
    from meshcore.commands import CommandHandler
    return [
        {"id": name, "group": group, "label": LABELS.get(name, name.replace("_", " ").capitalize()),
         "action": name not in READ,
         "params": [{"name": p.name, "required": p.default is p.empty,
                     "type": str(p.annotation), "default": None if p.default is p.empty else p.default}
                    for p in inspect.signature(
                        MeshtasticRadio.set_channel if protocol == "meshtastic" and name == "set_channel"
                        else getattr(CommandHandler, name)
                    ).parameters.values() if p.name != "self"]}
        for name, group in ACTIONS.items() if protocol == "meshcore" or name in MESHTASTIC_ACTIONS
    ]


BOOLEAN_PREFERENCES = {
    "radio.dashboard.operatorMode", "radio.dashboard.keepOthersRefreshed",
    "radio.dashboard.receiveFromBoth", "radio.dashboard.overviewAll",
    "radio.dashboard.nearbyMap", "radio.dashboard.streetMap",
}


def validated_preferences(values):
    result = {}
    for key, value in values.items():
        if key in BOOLEAN_PREFERENCES:
            if value in ("true", "false"):
                result[key] = value
        elif key == "radio.dashboard.selected":
            result[key] = ":".join(profile(value))
        elif key.startswith("radio.dashboard.listen."):
            radio = ":".join(profile(key.removeprefix("radio.dashboard.listen.")))
            if value in ("true", "false"):
                result["radio.dashboard.listen." + radio] = value
        elif key == "radio.dashboard.operatorVisibleRadios":
            try:
                ids = json.loads(value)
                if not isinstance(ids, list) or any(not isinstance(radio, str) for radio in ids):
                    raise ValueError
                radios = list(dict.fromkeys(":".join(profile(radio)) for radio in ids))
            except (TypeError, ValueError):
                raise ValueError("Choose valid radio IDs to show in Operator Mode.") from None
            if len(radios) > 6:
                raise ValueError("Choose up to six radios to show in Operator Mode.")
            result[key] = json.dumps(radios, separators=(",", ":"))
        elif key.startswith("radio.dashboard.operatorConversation."):
            radio = ":".join(profile(key.removeprefix("radio.dashboard.operatorConversation.")))
            saved = json.loads(value)
            if (isinstance(saved, dict) and isinstance(saved.get("thread"), str)
                    and len(saved["thread"]) <= 160
                    and (saved.get("channelName") is None or isinstance(saved["channelName"], str))):
                result["radio.dashboard.operatorConversation." + radio] = json.dumps({
                    "thread": saved["thread"], "channelName": saved.get("channelName")
                })
    return result


def validated_radio_label(label):
    if not isinstance(label, str) or not label.strip() or len(label) > 40:
        raise ValueError("Enter a radio label of 1–40 characters.")
    return label.strip()


def legacy_inbox(history):
    messages = []
    for item in history.get("messages", []):
        if not isinstance(item.get("text"), str) or type(item.get("time")) not in (int, float):
            continue
        message = {"text": item["text"], "time": item["time"]}
        logged_at = item.get("loggedAt")
        if type(logged_at) in (int, float) and 0 < logged_at <= 8_640_000_000_000_000:
            message["loggedAt"] = logged_at
        for key in ("id", "peer"):
            if isinstance(item.get(key), str):
                message[key] = item[key]
        if type(item.get("channel")) is int and 0 <= item["channel"] <= 255:
            message["channel"] = item["channel"]
        if item.get("out") is True:
            message["out"] = True
        else:
            hops = item.get("hops")
            if type(hops) is int and 0 <= hops <= 63:
                message["hops"] = hops
            elif item.get("directRoute") is True:
                message["directRoute"] = True
        archive = item.get("removedChannel")
        if isinstance(archive, dict) and all(isinstance(archive.get(key), str) for key in ("id", "name")):
            message["removedChannel"] = {key: archive[key] for key in ("id", "name")}
        messages.append(message)
    channels = {key: value for key, value in history.get("channels", {}).items()
                if key.isdecimal() and int(key) <= 255 and isinstance(value, str) and value}
    return {
        "channels": channels, "contacts": {key: name for key, name in history.get("contacts", {}).items()
                                           if isinstance(name, str)},
        "emptySlots": sorted({i for i in history.get("emptySlots", [])
                              if type(i) is int and 0 <= i <= 255 and str(i) not in channels}),
        "channelScanComplete": history.get("channelScanComplete") is True,
        "messages": messages
    }


def update_dashboard(request):
    op = request.get("op")
    if op == "import":
        client = request["client"]
        if not isinstance(client, str) or not re.fullmatch(r"[0-9a-f-]{32,36}", client):
            raise ValueError("Invalid dashboard import ID.")
        profiles = {":".join(profile(item["id"])): validated_radio_label(item["label"])
                    for item in request.get("profiles", [])}
        prefs = validated_preferences(request.get("preferences", {}))
        inboxes = {":".join(profile(key)): legacy_inbox(history)
                   for key, history in request.get("inboxes", {}).items()}
        dashboard.migrate(client, profiles, prefs, inboxes)
        return dashboard.snapshot()
    if op == "save_library_channel":
        radio = ":".join(profile(request["radio"]))
        return save_manual_channel(dashboard, radio, request["name"], request.get("key", ""))
    if op == "preferences":
        revision = dashboard.set_preferences(validated_preferences(request.get("preferences", {})))
    elif op == "profile":
        radio = ":".join(profile(request["id"]))
        revision = dashboard.set_profile(radio, validated_radio_label(request["label"]))
        return {"dashboard_revision": revision, "channel_import_pending": dashboard.channel_import_pending(radio)}
    elif op == "channel_scope":
        key = profile(request["radio"])
        slot, name, scope = request["slot"], request["channel_name"], request["scope"]
        if key[0] != "meshcore":
            raise ValueError("Region scope is available for MeshCore channels.")
        if type(slot) is not int or not 0 <= slot <= 255 or not isinstance(name, str) or not name:
            raise ValueError("Choose a saved channel.")
        if not isinstance(scope, str) or not re.fullmatch(r"(?:[a-z0-9-]{1,29}|\*)?", scope):
            raise ValueError("Use 1 to 29 lowercase letters, numbers or hyphens for a region name.")
        revision = dashboard.set_channel_scope(":".join(key), str(slot), name, scope)
    else:
        raise ValueError("Unknown dashboard update.")
    return {"dashboard_revision": revision}


class Handler(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # Log only refused or failed requests. The page polls every few seconds, and logging each
        # answer would bury the sign-in address in the console and in docker compose logs.
        if isinstance(code, int) and code >= 400:
            super().log_request(code, size)

    def reply(self, data, status=200, kind="application/json; charset=utf-8", headers=None):
        body = data if isinstance(data, bytes) else json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        for name, value in {**SECURITY_HEADERS, **(headers or {})}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        return (self.headers.get("Host", "").lower() in ALLOWED_HOSTS
                and self.headers.get("Origin") in ALLOWED_ORIGINS)

    def authorized(self):
        if token_matches(self.headers.get("X-Mesh-Token"), token):
            return True
        self.reply({"error": "This browser needs the dashboard access key.", "auth_required": True}, 401)
        return False

    def do_GET(self):
        if not self.allowed():
            return self.reply({"error": "Local access only."}, 403)
        parsed = urlsplit(self.path)
        if parsed.path == "/":
            page = Path(__file__).with_name("index.html").read_bytes()
            page = page.replace(b"@@APP_VERSION@@", escape(VERSION).encode("ascii"))
            page = page.replace(b"@@PLATFORM@@", PAGE_PLATFORM.encode("ascii"))
            return self.reply(page, kind="text/html; charset=utf-8")
        if parsed.path == "/user-guide":
            directory = Path(__file__).parent
            packaged = directory / OFFLINE_FILE
            try:
                body = packaged.read_bytes() if packaged.is_file() else render_user_guide(directory)
            except OSError:
                return self.reply({"error": "User guide unavailable."}, 404)
            return self.reply(body, kind="text/html; charset=utf-8",
                              headers={"Cross-Origin-Resource-Policy": "same-origin"})
        if parsed.path in STATIC_FILES:
            # The map library. <script> and <link> can't send the access key, and the files are public code.
            name, kind = STATIC_FILES[parsed.path]
            try:
                body = (Path(__file__).parent / name).read_bytes()
            except OSError:
                return self.reply({"error": "Route unavailable."}, 404)
            # Other sites can't load it to detect that the dashboard is running.
            return self.reply(body, kind=kind, headers={"Cross-Origin-Resource-Policy": "same-origin"})
        if parsed.path == "/api/health":
            return self.health(parse_qs(parsed.query).get("challenge", [""])[0])
        if parsed.path == "/api/updates/status" and not token_matches(self.headers.get("X-Mesh-Token"), token):
            # Launchers, including ones from before the access key, check a restarted version with this.
            status = updates.status()
            return self.reply({key: status[key] for key in ("current", "pid", "phase", "awaiting_activation")})
        if not self.authorized():
            return
        if parsed.path == "/api/updates/status":
            return self.reply(updates.status())
        if parsed.path == "/api/updates/check":
            try:
                return self.reply(updates.check())
            except UpdateError as error:
                return self.reply({"error": str(error)}, 503)
        if parsed.path == "/api/room-host/ports":
            try:
                return self.reply({"ports": room_host_ports()})
            except OSError:
                return self.reply({"error": "The computer could not list its USB ports."}, 503)
        if parsed.path == "/api/dashboard-state":
            try:
                since = parse_qs(parsed.query).get("since", [None])[0]
                return self.reply(dashboard.snapshot(int(since) if since is not None else None))
            except (ValueError, TypeError):
                return self.reply({"error": "Invalid dashboard revision."}, 400)
        if parsed.path == "/api/weather":
            params = parse_qs(parsed.query)
            try:
                hours = int(params.get("hours", ["24"])[0])
                return self.reply(dashboard.weather_snapshot(hours, include_history=params.get("history", ["1"])[0] != "0"))
            except (ValueError, TypeError) as error:
                return self.reply({"error": str(error)}, 400)
        if parsed.path == "/api/tracking":
            raw_hours = parse_qs(parsed.query).get("hours", ["24"])[0]
            if raw_hours not in {"1", "24", "168"}:
                return self.reply({"error": "Choose a tracking range of 1 hour, 24 hours, or 7 days."}, 400)
            tracking = dashboard.tracking_snapshot(int(raw_hours))
            tracking["connected_receivers"] = [":".join(key) for key in tuple(radios) if connected(key)]
            tracking["discovered"] = tracker_discovery.snapshot(int(time()), {item["id"] for item in tracking["trackers"]})
            return self.reply(tracking)
        if parsed.path == "/api/connection-history":
            radio = parse_qs(parsed.query).get("radio", [None])[0]
            try:
                radio = ":".join(profile(radio)) if radio is not None else None
            except ValueError as error:
                return self.reply({"error": str(error)}, 400)
            return self.reply({"events": dashboard.connection_history(radio)})
        if parsed.path == "/api/telemetry":
            params = parse_qs(parsed.query)
            try:
                radio = ":".join(profile(params.get("radio", [None])[0]))
                minutes = int(params.get("minutes", ["15"])[0])
                return self.reply({"samples": dashboard.telemetry_history(radio, minutes)})
            except ValueError as error:
                return self.reply({"error": str(error)}, 400)
        if parsed.path == "/api/diagnostics":
            try:
                key = profile(active_profile(parse_qs(parsed.query).get("radio", [None])[0]))
            except ValueError as exc:
                return self.reply({"error": str(exc)}, 400)
            with updates.operation() as allowed:
                if not allowed:
                    return self.reply({"error": "The dashboard is restarting. Try again shortly."}, 503)
                work = asyncio.run_coroutine_threadsafe(read_radio_diagnostics(key), loop)
                try:
                    return self.reply(work.result(timeout=6))
                except TimeoutError:
                    work.cancel()
                    return self.reply({"connected": connected(key), **diagnostics.snapshot(key),
                                       "error": "Radio statistics could not be refreshed."})
        if parsed.path == "/api/channel-library":
            try:
                radio = active_profile(parse_qs(parsed.query).get("radio", [None])[0])
                return self.reply(dashboard.channel_library(":".join(profile(radio))))
            except ValueError as error:
                return self.reply({"error": str(error)}, 400)
        if parsed.path == "/api/discover":
            return self.scan()
        if parsed.path not in {"/api/catalog", "/api/status"}:
            return self.reply({"error": "Route unavailable."}, 404)
        try:
            value = active_profile(parse_qs(parsed.query).get("radio", [None])[0])
            key = profile(value) if value else None
        except ValueError as exc:
            return self.reply({"error": str(exc)}, 400)
        if parsed.path == "/api/catalog":
            return self.reply(catalog(key[0] if key else "meshcore"))
        status = radio_status(key)
        if key:
            status.update(address=key[2], protocol=key[0])
            if key[1] == "ble":
                status.update(ble_signals.latest(key[2]))
        return self.reply(status)

    def health(self, challenge):
        """Answer the launcher's health check, proving this bridge holds the access key when asked."""
        body = b"Mesh Radio Dashboard"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if re.fullmatch(r"[0-9a-f]{32,128}", challenge):
            proof = hmac.new(token.encode(), challenge.encode(), hashlib.sha256).hexdigest()
            self.send_header("X-Mesh-Proof", proof)
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def scan(self):
        try:
            self.reply(asyncio.run_coroutine_threadsafe(discover(), loop).result(timeout=12))
        except Exception as exc:
            self.reply({"error": str(exc) or "Discovery timed out."}, 400)

    def do_POST(self):
        if not self.allowed() or self.headers.get_content_type() != "application/json":
            return self.reply({"error": "Local JSON requests only."}, 403)
        if self.path == "/api/sign-in":
            if same_user(self.client_address, self.connection.getsockname()):
                return self.reply({"token": token})
            return self.reply({"error": "Open the dashboard from its launcher, or paste the access key."}, 403)
        if not self.authorized():
            return
        if self.path in {"/api/updates/install", "/api/updates/restart"}:
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 8192:
                    raise ValueError("Invalid request size.")
                request = json.loads(self.rfile.read(length))
                if self.path == "/api/updates/restart":
                    updates.start_restart(request.get("confirm"))
                else:
                    updates.start(request.get("version"), request.get("confirm"))
                return self.reply({"accepted": True}, 202)
            except (AttributeError, ValueError, UpdateError) as error:
                return self.reply({"error": str(error)}, 400)
        if self.path not in {"/api/action", "/api/dashboard-state", "/api/room-host", "/api/tracking", "/api/weather"}:
            return self.reply({"error": "Route unavailable."}, 404)
        length_limit = 32 * 1024 * 1024 if self.path == "/api/dashboard-state" else 8192
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= length_limit:
                raise ValueError("Invalid request size.")
            request = json.loads(self.rfile.read(length))
        except ValueError as error:
            return self.reply({"error": str(error)}, 400)
        with updates.operation() as allowed:
            if not allowed:
                return self.reply({"error": "The dashboard is restarting to install an update. Try again shortly."}, 503)
            self.apply_request(request)

    def apply_request(self, request):
        try:
            if self.path == "/api/weather":
                key = profile(request.get("radio"))
                public_key = request.get("node_id")
                if not isinstance(public_key, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", public_key):
                    raise ValueError("Choose a saved MeshCore sensor with a full public key.")
                if request.get("confirm") is not True:
                    raise ValueError("Confirm this action before sending it to the radio.")
                work = asyncio.run_coroutine_threadsafe(read_meshcore_weather(key, public_key.lower()), loop)
                try:
                    return self.reply(work.result(timeout=45))
                except TimeoutError:
                    work.cancel()
                    return self.reply({"error": "Weather telemetry did not arrive in time."}, 504)
            if self.path == "/api/tracking":
                return self.reply(tracking_request(request))
            if self.path == "/api/room-host":
                operation = request.get("operation")
                if operation not in ("read", "save", "announce", "sync_clock"):
                    raise ValueError("Choose a room server setup action.")
                if operation != "read" and request.get("confirm") is not True:
                    raise ValueError("Confirm the room server action before continuing.")
                expected_key = room_public_key(request.get("expected_key")) if operation != "read" else None
                changes = request.get("changes", {})
                if operation == "save" and not isinstance(changes, dict):
                    raise ValueError("Choose the room settings you want to save.")
                work = asyncio.run_coroutine_threadsafe(
                    room_host_operation(operation, request.get("address"), expected_key, changes), loop)
                try:
                    return self.reply(work.result(timeout=ROOM_REQUEST_TIMEOUT))
                except TimeoutError:
                    work.cancel()
                    return self.reply({"error": "The room server did not confirm the request. Read the host before retrying."}, 504)
            if self.path == "/api/dashboard-state":
                if request.get("op") == "remove_profile":
                    if request.get("confirm") is not True:
                        raise ValueError("Confirm which saved radio to remove.")
                    key = profile(request["id"])
                    work = asyncio.run_coroutine_threadsafe(remove_radio_profile(key), loop)
                    try:
                        return self.reply(work.result(timeout=REQUEST_TIMEOUT))
                    except TimeoutError:
                        return self.reply({"error": "The radio is busy. Removal will finish when it becomes available."}, 504)
                return self.reply(update_dashboard(request))
            action = request["action"]
            args = request.get("args", {})
            background = request.get("background") is True
            resume = request.get("resume") is True
            if background and action not in BACKGROUND_ACTIONS:
                raise ValueError("Only overview, inbox, settings, and map reads can run in the background.")
            key = profile(active_profile(request.get("radio")))
            transmits = (action == "trace_path" or action in ROOM_ACTIONS
                         or ((action in ACTIONS or action in MESHTASTIC_ACTIONS) and action not in READ))
            changes_radio = action in {
                "load_library_channel", "unload_library_channel", "set_lora_settings", "set_meshtastic_device_config",
                "import_meshcore_contact", "set_editable_settings",
            }
            if (transmits or changes_radio or (action == "scan_nodes" and key[0] == "meshcore")) and request.get("confirm") is not True:
                raise ValueError("Confirm this action before sending it to the radio.")
            work = asyncio.run_coroutine_threadsafe(execute(key, action, args, background=background, resume=resume),
                                                    loop)
            try:
                timeout = (ROOM_REQUEST_TIMEOUT + ROOM_SETTINGS_TIMEOUT if action in ROOM_SETTINGS_ACTIONS else
                           ROOM_REQUEST_TIMEOUT if action in ROOM_ACTIONS else
                           CHANNEL_SCAN_TIMEOUT if action == "scan_channel_library" else REQUEST_TIMEOUT)
                result = work.result(timeout=timeout)
            except TimeoutError:
                work.cancel()
                return self.reply({"error": timed_out(key, action)}, 504)
            self.reply(result)
        except Exception as exc:
            self.reply({"error": str(exc) or exc.__class__.__name__}, 400)


def timed_out(key, action):
    """Say what to check when a radio request runs out of time."""
    if action == "disconnect":
        # Its close goes on waiting for its turn.
        return ("The radio is busy with another request, such as a channel library scan, and disconnects as soon as "
                "that finishes.")
    if action in {"set_editable_settings", "room_admin_save_settings"}:
        return "The radio has not confirmed the save yet. Wait a moment, then read its settings before retrying."
    # This runs on the request's thread while the radio loop adds and removes connections, so look at a copy.
    if any(other[1:] == key[1:] for other in tuple(connecting)):
        # The connection goes on, and the next request uses the radio once it is ready.
        # A LoRa or device settings change restarts the radio, so the change may be saved although no answer came.
        saved = {"set_lora_settings": "LoRa", "set_meshtastic_device_config": "device"}.get(action)
        if saved:
            return f"The radio is still connecting. In a minute, read its {saved} settings to check whether the change was saved."
        return "The radio is still connecting. Try again in a minute."
    if connected(key):
        # The request may have waited its turn behind a long one, or the radio may have stopped answering.
        return ("The radio is connected but didn't answer in time. It may be busy with another request, such as a "
                f"channel library scan. Try again when that finishes, or check {link_check(key)}.")
    return f"The radio didn't answer in time. Check {link_check(key)}, then try again."


async def disconnect_radios():
    # Radios still connecting are closed when they finish, if the dashboard is still running then. Callers stop
    # waiting after a few seconds, and the connection threads never delay exit.
    global stopping
    stopping = True  # Requests and Bluetooth retries still waiting for a radio fail instead of opening it again.
    unwanted.update(connecting)
    await asyncio.gather(*(close(key) for key in list(radios)), return_exceptions=True)
    if connecting:
        await asyncio.wait(list(connecting.values()))
    if connection_log_tasks:
        await asyncio.wait(tuple(connection_log_tasks), timeout=2)


class DashboardServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets another program share the port, so claim it exclusively there.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def run_server():
    global dashboard, updates, token, watched_trackers
    make_private_dir(DATA_DIR)
    token = api_token(DATA_DIR)
    dashboard = DashboardStore(DATA_DIR / "dashboard.sqlite3")
    watched_trackers = frozenset(dashboard.tracking_ids())
    match_folder_owner(DATA_DIR / "dashboard.sqlite3")
    # Stop the same way on SIGTERM (launcher, docker stop) as on Ctrl+C, so radios disconnect cleanly.
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    catalog()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    restart_requested = threading.Event()
    handover = os.environ.get("MESH_DASHBOARD_UPDATE_REQUEST")
    activation = os.environ.get("MESH_DASHBOARD_UPDATE_ACTIVATION")
    with DashboardServer((BIND_ADDRESS, PORT), Handler) as server:
        def restart():
            closing = asyncio.run_coroutine_threadsafe(disconnect_radios(), loop)
            try:
                closing.result(timeout=12)
            except TimeoutError:
                closing.cancel()
            finally:
                restart_requested.set()
                server.shutdown()

        updates = UpdateManager(DATA_DIR, Path(handover) if handover else None,
                                Path(activation) if activation else None, dashboard.backup, restart,
                                allow_restart=os.environ.get("MESH_DASHBOARD_MANAGED_RESTART") == "1")
        watcher = asyncio.run_coroutine_threadsafe(watch_connections(), loop)
        for address in SIGN_IN_URLS:
            print(f"Dashboard: {address}/#token={quote(token, safe='')}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            closing = asyncio.run_coroutine_threadsafe(disconnect_radios(), loop)
            try:
                closing.result(timeout=5)
            except TimeoutError:
                closing.cancel()
        finally:
            watcher.cancel()
    return RESTART_EXIT_CODE if restart_requested.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(run_server())

