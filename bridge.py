# SPDX-License-Identifier: GPL-3.0-only
"""Local Windows dashboard and JSON bridge for MeshCore and Meshtastic radios."""
import asyncio
from dataclasses import dataclass
import inspect
import json
from math import isfinite
import os
import re
from pathlib import Path
from queue import Queue
from secrets import randbits
import sys
import threading
from time import monotonic, time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs

from bleak import BleakScanner
from meshcore import MeshCore
from meshcore.events import EventType
from meshcore_ble import connect_meshcore_ble
from meshcore_contacts import parse_contact, save_contact
from meshtastic_radio import MeshtasticRadio, lora_config_view, ACTIONS as MESHTASTIC_ACTIONS
from dashboard_store import DashboardStore
from channel_library import ACTIONS as CHANNEL_LIBRARY_ACTIONS, ChannelLibrary, save_manual_channel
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
BACKGROUND_ACTIONS = {"overview", "get_msg", "get_lora_settings", "get_radio_settings", "get_meshtastic_device_config"}
BLUETOOTH_CHECK_INTERVAL = 2
BLUETOOTH_PAUSED = "This radio was disconnected. Choose Connect to resume."
loop = asyncio.new_event_loop()
radios = {}
locks = {}
bluetooth_targets = {}
paused_bluetooth = set()
bluetooth_inboxes = {}
node_scans = set()
DISCOVERY_SECONDS = 12
DISCOVERY_TYPES = {1: "Companion", 2: "Repeater", 3: "Room server", 4: "Sensor"}
dashboard = None
updates = None


@dataclass
class BluetoothTarget:
    key: tuple[str, str, str]
    retry_at: float = 0.0
    failures: int = 0
    task: asyncio.Task | None = None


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
    device = radios.get(key)
    return bool(device is not None and device.is_connected)


async def close(key):
    await close_device(radios.pop(key, None))


async def close_device(device):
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


async def connect_meshtastic(key):
    _, transport, address = key
    if transport != "ble":
        return await asyncio.to_thread(MeshtasticRadio, transport, address)
    # A timed-out HTTP request must not abandon a worker that can still open a link.
    messages = bluetooth_inboxes.setdefault(key, Queue())
    opening = asyncio.create_task(asyncio.to_thread(MeshtasticRadio, transport, address, messages=messages))
    try:
        return await asyncio.shield(opening)
    except asyncio.CancelledError:
        try:
            device = await opening
        except Exception:
            pass
        else:
            await close_device(device)
        raise


async def connect(key):
    endpoint = key[1:]
    if endpoint in paused_bluetooth:
        raise RuntimeError(BLUETOOTH_PAUSED)
    if connected(key):
        return radios[key]
    await close(key)
    protocol, transport, address = key
    target = bluetooth_targets.get(endpoint)
    if target is not None and target.key != key:
        bluetooth_targets.pop(endpoint)
    for other in list(radios):
        if other != key and other[1:] == endpoint:
            await close(other)
    if protocol == "meshtastic":
        radio = await connect_meshtastic(key)
    elif transport == "usb":
        radio = await MeshCore.create_serial(address, default_timeout=4)
    else:
        radio = await connect_meshcore_ble(address)
    if not radio or not radio.is_connected:
        await close_device(radio)
        raise RuntimeError("The radio did not connect. Check its firmware, port, and Bluetooth pairing.")
    if endpoint in paused_bluetooth:
        await close_device(radio)
        raise RuntimeError(BLUETOOTH_PAUSED)
    if protocol == "meshcore":
        radio.set_keep_channel_secrets(False)
    radios[key] = radio
    if transport == "ble":
        bluetooth_targets.setdefault(endpoint, BluetoothTarget(key))
    return radio


def skip_background_read(key):
    endpoint = key[1:]
    target = bluetooth_targets.get(endpoint)
    return endpoint in paused_bluetooth or (target is not None and (target.key != key or not connected(key)))


async def retry_bluetooth(endpoint, target):
    async with locks.setdefault(endpoint, asyncio.Lock()):
        if bluetooth_targets.get(endpoint) is not target or connected(target.key):
            return
        with updates.operation() as allowed:
            if not allowed:
                return
            try:
                await connect(target.key)
            except Exception:
                target.failures += 1
                target.retry_at = monotonic() + min(60, 4 * 2 ** min(target.failures - 1, 4))


async def watch_bluetooth_connections():
    while True:
        await asyncio.sleep(BLUETOOTH_CHECK_INTERVAL)
        now = monotonic()
        for endpoint, target in bluetooth_targets.items():
            if target.task is not None and not target.task.done():
                continue
            if connected(target.key):
                target.failures = 0
                target.retry_at = 0.0
            elif now >= target.retry_at and not locks.setdefault(endpoint, asyncio.Lock()).locked():
                target.task = asyncio.create_task(retry_bluetooth(endpoint, target))


def radio_status(key):
    is_connected = connected(key)
    endpoint = key[1:] if key else None
    paused = endpoint in paused_bluetooth
    target = bluetooth_targets.get(endpoint)
    return {
        "connected": is_connected,
        "reconnecting": not is_connected and not paused and target is not None and target.key == key,
        "manual_disconnect": paused,
    }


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
        for node_id, node in replies.items():
            matched_key = node_id
            if len(node_id) == 16 and node_id not in known_keys:
                matches = [public_key for public_key in known_keys if public_key.startswith(node_id)]
                if len(matches) == 1:
                    matched_key = matches[0]
            contact = contacts.get(matched_key)
            if contact:
                node["details"] = contact
            node["name"] = (contact or {}).get("adv_name") or names.get(matched_key)
        return node_details({"event": "nearby_nodes", "data": {"nodes": list(replies.values())}})
    finally:
        node_scans.discard(endpoint)
        if subscription is not None:
            radio.unsubscribe(subscription)


async def execute(key, action, args, *, background=False, resume=False):
    endpoint = key[1:]
    pause = action == "disconnect" and key[1] == "ble"
    if pause:
        # Record the intent immediately, even if a connection attempt holds the lock.
        paused_bluetooth.add(endpoint)
        bluetooth_targets.pop(endpoint, None)
    if background and skip_background_read(key):
        return {"skipped": True}
    if action == "scan_nodes":
        return await scan_nodes(key)
    # Serialize profiles sharing one physical endpoint, while independent radios run concurrently.
    async with locks.setdefault(endpoint, asyncio.Lock()):
        if pause:
            paused_bluetooth.add(endpoint)
            bluetooth_targets.pop(endpoint, None)
            for owner in list(radios):
                if owner[1:] == endpoint:
                    await close(owner)
            return {"connected": False}
        if background and skip_background_read(key):
            return {"skipped": True}
        if action == "overview" and resume and not background:
            paused_bluetooth.discard(endpoint)
        if action == "get_radio_settings":
            return await read_radio_settings(key)
        if action in {"get_lora_settings", "set_lora_settings"}:
            return await meshtastic_lora_settings(key, action, args)
        if action in {"get_meshtastic_device_config", "set_meshtastic_device_config"}:
            return await meshtastic_device_settings(key, action, args)
        if action in CHANNEL_LIBRARY_ACTIONS:
            library = ChannelLibrary(dashboard, key, await connect(key))
            if action == "scan_channel_library":
                return await library.scan()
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
            result = {"event": "meshcore_contact", "data": saved}
        else:
            result = await execute_command(key, action, args)
        if dashboard is None:
            return result
        try:
            return await asyncio.to_thread(dashboard.record_radio_result, ":".join(key), action, args, result)
        except Exception as exc:
            print(f"Local dashboard history write failed: {type(exc).__name__}", file=sys.stderr, flush=True)
            return {**result, "dashboard_error": "The radio replied, but the shared dashboard data could not be saved."}


async def reconnect_meshtastic_config(key):
    await close(key)
    return await connect(key)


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
                raise RuntimeError("Could not read LoRa settings after reconnecting. Check the radio’s Bluetooth connection, then try Read settings again.") from None
        return lora_config_view(saved)
    expected, changed = await asyncio.to_thread(device.write_lora_settings, **args)
    if not changed:
        return expected

    requested = ("region", "preset", "frequency_slot", "frequency_override")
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
        if all(verified["settings"][field] == expected["settings"][field] for field in requested):
            return verified
        if attempt == 0:
            await asyncio.sleep(0.4)
    if verified is not None:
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
    try:
        changed = await asyncio.to_thread(device.write_device_settings, current, **args)
    except RuntimeError:
        # A lost send reply is ambiguous. Read back the settings without resending the write.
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
                         ("Model", hardware.get("model")), ("Firmware", hardware.get("ver")),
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
        settings_section("Device", ("Node name", current.get("name")), ("Model", hardware.get("model")),
                         ("Firmware", hardware.get("ver")), ("Channel slots", hardware.get("max_channels")),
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
        settings_section("Tuning", ("Receive delay", tuning.get("rx_delay")),
                         ("Airtime factor", tuning.get("airtime_factor"))),
    ]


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
    "radio.dashboard.receiveFromBoth", "radio.dashboard.overviewAll",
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
    if op == "save_library_channel":
        radio = ":".join(profile(request["radio"]))
        return save_manual_channel(dashboard, radio, request["name"], request.get("key", ""))
    if op == "preferences":
        revision = dashboard.set_preferences(validated_preferences(request.get("preferences", {})))
    elif op == "profile":
        revision = dashboard.set_profile(":".join(profile(request["id"])), validated_radio_label(request["label"]))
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
        if parsed.path == "/api/channel-library":
            try:
                radio = active_profile(parse_qs(parsed.query).get("radio", [None])[0])
                return self.reply(dashboard.channel_library(":".join(profile(radio))))
            except ValueError as error:
                return self.reply({"error": str(error)}, 400)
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
        status = radio_status(key)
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
            background = request.get("background") is True
            resume = request.get("resume") is True
            if background and action not in BACKGROUND_ACTIONS:
                raise ValueError("Only overview, inbox, and settings reads can run in the background.")
            key = profile(active_profile(request.get("radio")))
            transmits = (action in ACTIONS or action in MESHTASTIC_ACTIONS) and action not in READ
            changes_radio = action in {
                "load_library_channel", "unload_library_channel", "set_lora_settings", "set_meshtastic_device_config",
                "import_meshcore_contact",
            }
            if (transmits or changes_radio or (action == "scan_nodes" and key[0] == "meshcore")) and request.get("confirm") is not True:
                raise ValueError("Confirm this action before sending it to the radio.")
            work = asyncio.run_coroutine_threadsafe(execute(key, action, args, background=background, resume=resume), loop)
            self.reply(work.result(timeout=240 if action == "scan_channel_library" else 65))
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
        bluetooth_monitor = asyncio.run_coroutine_threadsafe(watch_bluetooth_connections(), loop)
        print(URL, flush=True)
        try:
            server.serve_forever()
        finally:
            bluetooth_monitor.cancel()
    return RESTART_EXIT_CODE if restart_requested.is_set() else 0


if __name__ == "__main__":
    raise SystemExit(run_server())

