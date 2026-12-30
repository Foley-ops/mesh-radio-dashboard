# SPDX-License-Identifier: GPL-3.0-only
"""Password-verified room management over a MeshCore companion."""

import asyncio
from itertools import count
from math import isfinite
import re
from secrets import randbelow
from string import ascii_letters, digits

from meshcore.events import EventType
from meshcore.packets import TxtType

from meshcore_room_remote_settings import RoomCommandTimeout
from meshcore_rooms import ROOM_TYPE, join_room, room_public_key, validate_room_text, validated_room_name


SEND_TIMEOUT = 6
REPLY_TIMEOUT = 20
CLI_TAG_CHARS = ascii_letters + digits
CLI_TAGS = count(randbelow(len(CLI_TAG_CHARS)))
CLI_REPLY_TAG = re.compile(r"~[a-zA-Z0-9]\|")
STATUS_FIELDS = {
    "bat": "battery_mv",
    "uptime": "uptime_seconds",
    "nb_recv": "packets_received",
    "nb_sent": "packets_sent",
    "tx_queue_len": "tx_queue_len",
    "airtime": "airtime_seconds",
    "noise_floor": "noise_floor_dbm",
    "last_rssi": "last_rssi_dbm",
    "last_snr": "last_snr_db",
    "full_evts": "error_flags",
}
TELEMETRY_UNITS = {
    "voltage": "V", "temperature": "°C", "humidity": "%", "barometer": "hPa",
    "current": "A", "percentage": "%", "illuminance": "lx", "frequency": "Hz",
    "altitude": "m", "load": "kg", "power": "W", "distance": "m", "energy": "kWh",
    "digital input": "", "digital output": "", "analog input": "", "analog output": "",
}


async def verify_room_admin(device, room_key, password, *, roster=None):
    key = room_public_key(room_key)
    validate_room_text(password, password=True)
    if not password:
        # A blank login can resume existing access on the firmware. Require explicit credentials here.
        raise ValueError("Enter the room's admin password.")
    name = await validated_room_name(device, key, roster)
    session = await join_room(device, key, password, room_name=name)
    if not session.is_admin:
        raise ValueError("The room server did not grant administrator access. Check the admin password.")
    return session


async def _room_report(device, key, send, response_type):
    """Use the SDK's prefix-bearing status/telemetry pushes without reading the inbox."""
    prefix = key[:12]
    reply = asyncio.get_running_loop().create_future()

    def collect(event):
        # A tracked generic binary response has a tag and an inferred prefix. The
        # dedicated pushes from these commands carry the sender's actual key prefix.
        payload = event.payload
        if (not reply.done() and "tag" not in event.attributes and isinstance(payload, dict)
                and payload.get("pubkey_pre") == prefix):
            reply.set_result(payload)

    subscription = device.subscribe(response_type, collect, attribute_filters={"pubkey_prefix": prefix})
    try:
        sent = await asyncio.wait_for(send(bytes.fromhex(key)), SEND_TIMEOUT)
        if sent is None or sent.type != EventType.MSG_SENT:
            return None
        estimate = sent.payload.get("suggested_timeout")
        timeout = max(8, estimate / 800 + 2) if type(estimate) is int and estimate >= 0 else 15
        return await asyncio.wait_for(reply, min(timeout, REPLY_TIMEOUT))
    except (OSError, RuntimeError):
        return None
    finally:
        device.unsubscribe(subscription)
        reply.cancel()


def _is_number(value):
    return type(value) is int or (type(value) is float and isfinite(value))


def room_post_counters(value):
    """A room's status frame holds two uint16 post counters where a repeater's holds its receive airtime."""
    if type(value) is not int or not 0 <= value <= 0xffffffff:
        return {}
    return {"total_posts": value & 0xffff, "post_deliveries": value >> 16}


def _room_status(payload):
    if payload is None:
        return None
    status = {public: payload[sdk] for sdk, public in STATUS_FIELDS.items() if _is_number(payload.get(sdk))}
    status.update(room_post_counters(payload.get("rx_airtime")))
    return status or None


def _room_telemetry(payload):
    readings = payload.get("lpp") if payload is not None else None
    if not isinstance(readings, list):
        return []
    return [{"channel": item["channel"], "type": item["type"], "value": item["value"],
             "unit": TELEMETRY_UNITS[item["type"]]}
            for item in readings
            if isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"] in TELEMETRY_UNITS
            and type(item.get("channel")) is int and 0 <= item["channel"] <= 255 and _is_number(item.get("value"))]


async def read_room_admin(device, room_key, session):
    key = room_public_key(room_key)
    if session is None or not session.is_admin:
        raise ValueError("Sign in with the room's admin password first.")
    status = _room_status(await _room_report(device, key, device.commands.send_statusreq, EventType.STATUS_RESPONSE))
    telemetry = await _room_report(device, key, device.commands.send_telemetry_req, EventType.TELEMETRY_RESPONSE)
    warnings = []
    if status is None:
        warnings.append("The room server did not return status.")
    if telemetry is None:
        warnings.append("The room server did not return telemetry.")
    return {"status": status, "telemetry": _room_telemetry(telemetry), "warnings": warnings}


def room_command_reply(result):
    """Recognize MRT's typed management replies, including replies that arrive after a timeout."""
    if result.get("event") != "contact_message":
        return None
    data = result["data"]
    text = data.get("text")
    if data.get("txt_type") == TxtType.CLI_DATA.value and isinstance(text, str) and CLI_REPLY_TAG.match(text):
        return data.get("pubkey_prefix"), text[:3], text[3:]
    return None


async def send_room_command(device, key, command, read_inbox, retain_message, *, deadline):
    """Wait for the remote server's tagged response while keeping regular texts."""
    loop = asyncio.get_running_loop()
    if deadline <= loop.time():
        raise RoomCommandTimeout
    tag = f"~{CLI_TAG_CHARS[next(CLI_TAGS) % len(CLI_TAG_CHARS)]}|"
    try:
        sent = await asyncio.wait_for(device.commands.send_cmd(bytes.fromhex(key), tag + command, dst_type=ROOM_TYPE),
                                      min(deadline - loop.time(), SEND_TIMEOUT))
    except TimeoutError:
        raise RoomCommandTimeout from None
    if sent is None or sent.type != EventType.MSG_SENT:
        raise RuntimeError("The companion radio could not send the room command.")
    estimate = (sent.payload or {}).get("suggested_timeout")
    wait = max(8, estimate / 800 + 2) if type(estimate) is int and estimate >= 0 else 15
    reply_deadline = min(deadline, loop.time() + min(wait, REPLY_TIMEOUT))
    while (remaining := reply_deadline - loop.time()) > 0:
        try:
            result = await read_inbox(min(remaining, 3))
        except TimeoutError:
            raise RoomCommandTimeout from None
        reply = room_command_reply(result)
        if reply is not None:
            prefix, reply_tag, body = reply
            if prefix == key[:12] and reply_tag == tag:
                return body
        elif result.get("event") in {"channel_message", "contact_message"}:
            await retain_message(result)
        elif result.get("event") == "no_more_messages":
            await asyncio.sleep(min(remaining, 0.25))
        elif result.get("event") != "channel_data":
            raise RuntimeError("The companion radio could not check the inbox for the room server's reply.")
    raise RoomCommandTimeout
