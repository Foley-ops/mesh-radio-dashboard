# SPDX-License-Identifier: GPL-3.0-only
"""Local Windows dashboard and JSON bridge for MeshCore and Meshtastic radios."""
import asyncio
import inspect
import json
import os
import re
from pathlib import Path
from secrets import randbits
import sys
import threading
from time import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

from bleak import BleakClient, BleakScanner
from meshcore import MeshCore
from meshcore.events import EventType
from meshtastic_radio import MeshtasticRadio, ACTIONS as MESHTASTIC_ACTIONS
from dashboard_store import DashboardStore
from dashboard_updates import DATA_DIR, RESTART_EXIT_CODE, VERSION, UpdateError, UpdateManager

PORT = int(os.environ.get("MESH_DASHBOARD_PORT", "8765"))
URL = f"http://127.0.0.1:{PORT}"
GROUPS = {
    "Readings": "send_appstart send_device_query get_bat get_time get_self_telemetry get_stats_core get_stats_radio get_stats_packets get_tuning get_autoadd_config get_allowed_repeat_freq get_path_hash_mode get_custom_vars",
    "Contacts": "get_contacts get_advert_path req_status_sync req_telemetry_sync send_path_discovery_sync reset_path remove_contact",
    "Channels and messages": "get_channel set_channel get_msg send_msg send_chan_msg",
    "Settings": "set_name set_coords set_time set_tx_power set_radio set_tuning set_manual_add_contacts set_advert_loc_policy set_multi_acks set_autoadd_config set_telemetry_mode_base set_telemetry_mode_loc set_telemetry_mode_env set_path_hash_mode set_custom_var",
    "Radio actions": "send_advert reboot",
}
READ = set(GROUPS["Readings"].split()) | {"get_contacts", "get_advert_path", "get_channel"}
LABELS = dict(send_appstart="Node profile", send_device_query="Firmware and hardware", get_bat="Battery and storage", get_time="Radio clock", get_msg="Read next inbox message", send_msg="Send direct message", send_chan_msg="Send channel message", send_advert="Broadcast node announcement")
ACTIONS = {name: group for group, names in GROUPS.items() for name in names.split()}
OVERVIEW = ("send_appstart", "send_device_query", "get_bat", "get_stats_radio", "get_stats_core", "get_stats_packets")
loop = asyncio.new_event_loop()
radios = {}
locks = {}
node_scans = set()
DISCOVERY_SECONDS = 12
DISCOVERY_TYPES = {1: "Companion", 2: "Repeater", 3: "Room server", 4: "Sensor"}
dashboard = None
updates = None


def profile(value):
    if not value:
        raise ValueError("Add a radio or provide a radio profile first.")
    protocol, transport, address = value.split(":", 2)
    address = address.upper()
    if protocol not in {"meshcore", "meshtastic"}:
        raise ValueError("Choose MeshCore or Meshtastic.")
    if not ((transport == "ble" and re.fullmatch(r"(?:[0-9A-F]{2}:){5}[0-9A-F]{2}", address))
            or (transport == "usb" and re.fullmatch(r"COM[1-9][0-9]*", address))):
        raise ValueError("Enter a Bluetooth MAC address or a Windows COM port.")
    return protocol, transport, address


def active_profile(value):
    if value:
        return value
    state = dashboard.snapshot()
    profiles = state["profiles"]
    selected = state["preferences"].get("radio.dashboard.selected")
    return selected if selected in profiles else next(iter(profiles), None)


def connected(key):
    return bool(key in radios and radios[key].is_connected)


async def close(key):
    device = radios.pop(key, None)
    if isinstance(device, MeshtasticRadio):
        await asyncio.to_thread(device.close)
    elif device:
        await device.disconnect()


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


async def connect(key):
    if connected(key):
        return radios[key]
    await close(key)
    protocol, transport, address = key
    for other in list(radios):
        if other != key and other[1:] == key[1:]:
            await close(other)
    if protocol == "meshtastic":
        radio = await asyncio.to_thread(MeshtasticRadio, transport, address)
    elif transport == "usb":
        radio = await MeshCore.create_serial(address, default_timeout=4)
    else:
        client = BleakClient(address, timeout=13, winrt={"use_cached_services": False})
        try:
            radio = await MeshCore.create_ble(client=client, default_timeout=4)
        except Exception:
            if client.is_connected:
                await client.disconnect()
            raise
    if not radio or not radio.is_connected:
        if isinstance(radio, MeshtasticRadio):
            await asyncio.to_thread(radio.close)
        elif radio:
            await radio.disconnect()
        raise RuntimeError("The radio did not connect. Check its firmware, port, and Bluetooth pairing.")
    if protocol == "meshcore":
        radio.set_keep_channel_secrets(False)
    radios[key] = radio
    return radio


async def read_meshcore_secondary_slot(commands, channel_idx):
    if type(channel_idx) is not int or not 1 <= channel_idx <= 255:
        raise ValueError("Choose a secondary channel slot.")
    result = clean(await commands.get_channel(channel_idx))
    data = result["data"]
    if (result["event"] != "channel_info" or data.get("channel_idx") != channel_idx
            or not isinstance(data.get("channel_name"), str)):
        raise RuntimeError(f"The radio did not return channel slot {channel_idx}.")
    return data["channel_name"]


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
            radio = await connect(key)
            return await asyncio.to_thread(radio.scan_nodes)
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
            radio = await connect(key)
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
        if not radio.is_connected:
            raise RuntimeError("The radio disconnected before the scan finished.")
        names = {}
        if dashboard is not None:
            state = await asyncio.to_thread(dashboard.snapshot)
            inbox = state["inboxes"].get(":".join(key), {})
            names.update(inbox.get("contacts", {}))
        for contacts in (radio.contacts, radio.pending_contacts):
            names.update({node_id: contact["adv_name"] for node_id, contact in contacts.items()
                          if contact.get("adv_name")})
        for node_id, node in replies.items():
            if node_id in names:
                node["name"] = names[node_id]
            elif len(node_id) == 16:
                matches = [name for public_key, name in names.items() if public_key.startswith(node_id)]
                if len(matches) == 1:
                    node["name"] = matches[0]
        return {"event": "nearby_nodes", "data": {"nodes": list(replies.values())}}
    finally:
        node_scans.discard(endpoint)
        if subscription is not None:
            radio.unsubscribe(subscription)


async def execute(key, action, args):
    if action == "scan_nodes":
        return await scan_nodes(key)
    # Serialize profiles sharing one physical endpoint, while independent radios run concurrently.
    async with locks.setdefault(key[1:], asyncio.Lock()):
        result = await execute_command(key, action, args)
        if dashboard is None:
            return result
        try:
            return await asyncio.to_thread(dashboard.record_radio_result, ":".join(key), action, args, result)
        except Exception as exc:
            print(f"Local dashboard history write failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            return {**result, "dashboard_error": "The radio replied, but the shared dashboard data could not be saved."}


async def execute_command(key, action, args):
    if action == "disconnect":
        await close(key)
        return {"connected": False}
    supported = MESHTASTIC_ACTIONS if key[0] == "meshtastic" else ACTIONS
    if action not in supported and action not in {"overview", "remove_channel"}:
        raise ValueError("This command is unavailable for the selected firmware.")
    device = await connect(key)
    async def run(name, params):
        if isinstance(device, MeshtasticRadio):
            return await asyncio.to_thread(device.run, name, **params)
        method = getattr(device.commands, name)
        inspect.signature(method).bind(**params)
        return clean(await method(**params))
    if action == "overview":
        return {name: await run(name, {}) for name in OVERVIEW if name in supported}
    if key[0] == "meshcore":
        if action == "remove_channel":
            return await remove_meshcore_channel(device.commands, **args)
        if action == "set_channel":
            if args.pop("only_if_empty", False):
                index = args.get("channel_idx")
                if await read_meshcore_secondary_slot(device.commands, index):
                    raise ValueError(f"Slot {index} is no longer empty. Choose another slot.")
            if args.get("channel_secret"):
                args["channel_secret"] = bytes.fromhex(args["channel_secret"])
    result = await run(action, args)
    if key[0] == "meshcore" and action == "get_msg" and result.get("event") in {"channel_message", "contact_message"}:
        data = result["data"]
        # The SDK already decoded the hash count. 0xff identifies a direct route without a count.
        length = data.get("path_len")
        if length == 255:
            data["directRoute"] = True
        elif type(length) is int and 0 <= length <= 63:
            data["hops"] = length
    return result


async def discover():
    from serial.tools import list_ports
    results = [{"transport": "usb", "address": p.device, "label": p.description}
               for p in list_ports.comports()]
    services = {"6e400001-b5a3-f393-e0a9-e50e24dcca9e": "meshcore",
                "6ba1b218-15a8-461f-9fa8-5dcae273eafd": "meshtastic"}
    for device, adv in (await BleakScanner.discover(timeout=5, return_adv=True)).values():
        label = adv.local_name or device.name or ""
        protocol = next((services[u] for u in adv.service_uuids if u in services), None)
        if not protocol:
            protocol = next((p for p in ("meshcore", "meshtastic") if p in label.lower()), None)
        if protocol:
            results.append({"transport": "ble", "address": device.address,
                            "label": label or device.address, "protocol": protocol})
    return results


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
    "radio.dashboard.receiveFromBoth"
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
    if op == "preferences":
        revision = dashboard.set_preferences(validated_preferences(request.get("preferences", {})))
    elif op == "profile":
        revision = dashboard.set_profile(":".join(profile(request["id"])), validated_radio_label(request["label"]))
    else:
        raise ValueError("Unknown dashboard update.")
    return {"dashboard_revision": revision}


class Handler(BaseHTTPRequestHandler):
    def reply(self, data, status=200, kind="application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else json.dumps(data, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        return self.headers.get("Host") in {f"127.0.0.1:{PORT}", f"localhost:{PORT}"} and self.headers.get("Origin") in {None, URL, f"http://localhost:{PORT}"}

    def do_GET(self):
        if not self.allowed():
            return self.reply({"error": "Local access only."}, 403)
        parsed = urlsplit(self.path)
        if parsed.path == "/api/updates/status":
            return self.reply(updates.status())
        if parsed.path == "/api/updates/check":
            try:
                return self.reply(updates.check())
            except UpdateError as error:
                return self.reply({"error": str(error)}, 503)
        if parsed.path == "/api/dashboard-state":
            try:
                since = parse_qs(parsed.query).get("since", [None])[0]
                return self.reply(dashboard.snapshot(int(since) if since is not None else None))
            except (ValueError, TypeError):
                return self.reply({"error": "Invalid dashboard revision."}, 400)
        if parsed.path == "/":
            page = Path(__file__).with_name("index.html").read_bytes()
            page = page.replace(b"@@APP_VERSION@@", escape(VERSION).encode("ascii"))
            return self.reply(page, kind="text/html; charset=utf-8")
        if parsed.path == "/api/discover":
            return self.scan()
        if parsed.path == "/api/health":
            return self.reply(b"Mesh Radio Dashboard", kind="text/plain; charset=utf-8")
        if parsed.path not in {"/api/catalog", "/api/status"}:
            return self.reply({"error": "Route unavailable."}, 404)
        try:
            value = active_profile(parse_qs(parsed.query).get("radio", [None])[0])
            key = profile(value) if value else None
        except ValueError as exc:
            return self.reply({"error": str(exc)}, 400)
        if parsed.path == "/api/catalog":
            return self.reply(catalog(key[0] if key else "meshcore"))
        status = {"connected": connected(key)}
        if key:
            status.update(address=key[2], protocol=key[0])
        return self.reply(status)

    def scan(self):
        try:
            self.reply(asyncio.run_coroutine_threadsafe(discover(), loop).result(timeout=12))
        except Exception as exc:
            self.reply({"error": str(exc) or "Discovery timed out."}, 400)

    def do_POST(self):
        if not self.allowed() or self.headers.get_content_type() != "application/json":
            return self.reply({"error": "Local JSON requests only."}, 403)
        if self.path == "/api/updates/install":
            try:
                length = int(self.headers.get("Content-Length", 0))
                if not 0 < length <= 8192:
                    raise ValueError("Invalid request size.")
                request = json.loads(self.rfile.read(length))
                updates.start(request.get("version"), request.get("confirm"))
                return self.reply({"accepted": True}, 202)
            except (AttributeError, ValueError, UpdateError) as error:
                return self.reply({"error": str(error)}, 400)
        if self.path not in {"/api/action", "/api/dashboard-state"}:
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
        work = None
        try:
            if self.path == "/api/dashboard-state":
                return self.reply(update_dashboard(request))
            action = request["action"]
            args = request.get("args", {})
            key = profile(active_profile(request.get("radio")))
            transmits = (action in ACTIONS or action in MESHTASTIC_ACTIONS) and action not in READ
            if (transmits or (action == "scan_nodes" and key[0] == "meshcore")) and request.get("confirm") is not True:
                raise ValueError("Confirm this action before sending it to the radio.")
            work = asyncio.run_coroutine_threadsafe(execute(key, action, args), loop)
            self.reply(work.result(timeout=65))
        except TimeoutError:
            if work is not None:
                work.cancel()
            self.reply({"error": "The radio request timed out. Check Bluetooth and try again."}, 504)
        except Exception as exc:
            self.reply({"error": str(exc) or exc.__class__.__name__}, 400)


async def disconnect_radios():
    await asyncio.gather(*(close(key) for key in list(radios)), return_exceptions=True)


def run_server():
    global dashboard, updates
    dashboard = DashboardStore(DATA_DIR / "dashboard.sqlite3")
    catalog()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    restart_requested = threading.Event()
    handover = os.environ.get("MESH_DASHBOARD_UPDATE_REQUEST")
    activation = os.environ.get("MESH_DASHBOARD_UPDATE_ACTIVATION")
    with ThreadingHTTPServer(("127.0.0.1", PORT), Handler) as server:
        def restart():
            closing = asyncio.run_coroutine_threadsafe(disconnect_radios(), loop)
            try:
                closing.result(timeout=12)
            except TimeoutError:
                closing.cancel()
            restart_requested.set()
            server.shutdown()

        updates = UpdateManager(DATA_DIR, Path(handover) if handover else None,
                                Path(activation) if activation else None, dashboard.backup, restart)
        print(URL, flush=True)
        server.serve_forever()
    return RESTART_EXIT_CODE if restart_requested.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(run_server())

