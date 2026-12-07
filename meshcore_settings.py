# SPDX-License-Identifier: GPL-3.0-only
"""Local, typed settings for a MeshCore Companion radio."""

from hashlib import sha256
from json import dumps
from math import inf, isfinite, isclose, nextafter
import re
from time import monotonic

from meshcore.events import EventType


SECTIONS = {
    "identity": ("Name and location", "The name and coordinates used in node announcements."),
    "lora": ("LoRa radio", "Frequency, modulation, power, and compatible companion repeat mode."),
    "contacts": ("Contacts and routing", "Control how the radio learns contacts and builds paths."),
    "telemetry": ("Announcements and telemetry", "Choose what information the radio shares."),
    "tuning": ("Timing and airtime", "Adjust how long the radio waits before receiving or transmitting."),
    "clock": ("Radio clock", "Set the radio’s clock using a Unix timestamp in seconds."),
    "sensors": ("GPS and sensors", "Change GPS settings exposed by the radio’s sensor board."),
    "bluetooth": ("Bluetooth pairing", "Change the PIN used to pair with this radio."),
    "scope": ("Default region scope", "Set the radio’s default region for outgoing traffic."),
    "hardware": ("Hardware and calibration", "Adjust features reported by compatible companion firmware."),
    "display": ("Display and controls", "Adjust the screen and buttons on radios with a supported display."),
    "wifi": ("Wi-Fi network", "Configure the radio’s Wi-Fi network. Network changes take effect after a restart."),
}
MODULATION = ("radio_freq", "radio_bw", "radio_sf", "radio_cr")
COORDINATES = ("adv_lat", "adv_lon")
OTHER_PARAMS = ("manual_add_contacts", "telemetry_mode_base", "telemetry_mode_loc", "telemetry_mode_env",
                "adv_loc_policy", "multi_acks")
AUTO_ADD_FLAGS = (
    ("overwrite_oldest", "Replace oldest non-favorite when full"),
    ("auto_add_companions", "Add companion radios"),
    ("auto_add_repeaters", "Add repeaters"),
    ("auto_add_rooms", "Add room servers"),
    ("auto_add_sensors", "Add sensors"),
)
TELEMETRY_OPTIONS = ("Deny", "Use contact permissions", "Allow all")
PATH_OPTIONS = ("1 byte", "2 bytes", "3 bytes")
LOCATION_OPTIONS = ("Do not share", "Share position")
CLI_SECTIONS = {"hardware", "display", "wifi"}
# Only named settings can reach the local companion CLI. There is no free-form command input.
CLI_FIELDS = {
    "hardware": (
        ("tz.offset", "Time zone offset (hours)", (-12, 14, 0.25)),
        ("adc.multiplier", "Battery calibration multiplier", (0, 10, 0.001)),
        ("buzzer", "Buzzer", "on/off"),
        ("radio.rxgain", "Boosted receive gain", "on/off"),
        ("radio.fem.rxgain", "External receive gain", "on/off"),
        ("radio.fem.txgain", "External transmit gain", "on/off"),
        ("cad", "Channel activity detection", "on/off"),
        ("agc.reset.interval", "Receiver gain reset interval (seconds)", (0, 1020, 4)),
        ("txdelay", "Flood transmit delay factor", (0, 2, 0.001)),
        ("direct.txdelay", "Direct transmit delay factor", (0, 2, 0.001)),
    ),
    "display": (
        ("ui.show_clock", "Show clock", "1/0"),
        ("ui.gps_action", "GPS button action", ("Toggle GPS", "Request a fix")),
        ("ui.nd_name", "Show names on the node discovery screen", "1/0"),
        ("ui.auto_off_delay", "Display timeout (seconds)", (0, 0x7FFFFFFF, 1)),
        ("ui.backlight_delay", "Backlight timeout (seconds)", (-2, 0x7FFFFFFF, 1)),
        ("ui.backlight_on_keys", "Backlight on keypress", "1/0"),
        ("ui.backlight_on_msgs", "Backlight on message", "1/0"),
        ("ui.auto_off_blank", "Blank display when off", "1/0"),
        ("ui.auto_off_keep_msgs", "Keep message preview when off", "1/0"),
        ("ui.max_partial", "Partial refreshes before a full refresh", (0, 255, 1)),
    ),
    "wifi": (
        ("wifi.enabled", "Wi-Fi enabled", "1/0"),
        ("wifi.ssid", "Wi-Fi network name", 32),
    ),
    "bluetooth": (("ble.name", "Bluetooth name", 31),),
}


async def _payload(commands, method, event):
    getter = getattr(commands, method, None)
    if not callable(getter):
        return None
    try:
        response = await getter()
    except TimeoutError:
        return None
    if getattr(response, "type", None) is event and isinstance(response.payload, dict):
        return response.payload
    return None


def _options(labels):
    return [{"value": value, "label": label} for value, label in enumerate(labels)]


def _field(key, label, kind, value, **options):
    return {"id": key, "label": label, "type": kind, "value": value, **options}


def _numeric(key, label, value, minimum, maximum, step=1, **options):
    return _field(key, label, "integer" if type(step) is int else "number", value, min=minimum, max=maximum,
                  step=step, **options)


def _known_fields(info, keys):
    return all(key in info and info[key] is not None for key in keys)


def _identity_fields(commands, info):
    fields = []
    if isinstance(info.get("name"), str) and callable(getattr(commands, "set_name", None)):
        fields.append(_field("name", "Node name", "string", info["name"],
                             help="Up to 31 UTF-8 bytes. Announcements with location have room for 23 bytes."))
    if _known_fields(info, COORDINATES) and callable(getattr(commands, "set_coords", None)):
        fields.extend((
            _numeric("adv_lat", "Latitude", info["adv_lat"], -90, 90, 0.000001),
            _numeric("adv_lon", "Longitude", info["adv_lon"], -180, 180, 0.000001),
        ))
    return fields


def _lora_fields(commands, info, hardware):
    fields = []
    if _known_fields(info, MODULATION) and callable(getattr(commands, "set_radio", None)):
        protocol = hardware.get("fw ver")
        repeat = hardware.get("repeat")
        # Unknown capability cannot justify sending a value that would turn repeat off.
        modulation_readonly = not isinstance(protocol, int) or (protocol >= 9 and type(repeat) is not bool)
        fields.extend((
            _numeric("radio_freq", "Frequency (MHz)", info["radio_freq"], 150, 2500, 0.001,
                     readonly=modulation_readonly, help="Use the frequency for your radio band and local mesh."),
            _numeric("radio_bw", "Bandwidth (kHz)", info["radio_bw"], 7, 500, 0.001,
                     readonly=modulation_readonly),
            _numeric("radio_sf", "Spreading factor", info["radio_sf"], 5, 12, readonly=modulation_readonly),
            _numeric("radio_cr", "Coding rate", info["radio_cr"], 5, 8, readonly=modulation_readonly),
        ))
        if type(repeat) is bool:
            fields.append(_field("repeat", "Companion repeat mode", "boolean", repeat,
                                 help="The firmware only allows repeating on its supported frequencies."))
    power, maximum = info.get("tx_power"), info.get("max_tx_power")
    if type(power) is int and type(maximum) is int and 0 < maximum < 128 and callable(getattr(commands, "set_tx_power", None)):
        # The SDK reads this byte as unsigned. The companion interprets the same byte as signed.
        signed = power - 256 if power >= 128 else power
        fields.append(_numeric("tx_power", "Transmit power (dBm)", signed, -9, maximum,
                               help="Use the transmit power permitted for your hardware, frequency, and location."))
    return fields


def _shared_fields(commands, info, hardware, section):
    if not _known_fields(info, OTHER_PARAMS) or not callable(getattr(commands, "set_other_params_from_infos", None)):
        return []
    if section == "contacts":
        return [_field("manual_add_contacts", "Limit automatic contact additions", "boolean",
                       info["manual_add_contacts"],
                       help="When enabled, the radio uses the contact-type switches below.")]
    protocol = hardware.get("fw ver", 0)
    if not isinstance(protocol, int) or protocol < 5:
        return []
    fields = [
        _field("adv_loc_policy", "Location in announcements", "select", info["adv_loc_policy"],
               options=_options(LOCATION_OPTIONS)),
        *(_field(key, label, "select", info[key], options=_options(TELEMETRY_OPTIONS)) for key, label in (
            ("telemetry_mode_base", "Basic telemetry"),
            ("telemetry_mode_loc", "Location telemetry"),
            ("telemetry_mode_env", "Environmental telemetry"),
        )),
    ]
    if protocol >= 7:
        fields.append(_field("multi_acks", "Send extra acknowledgement", "select", info["multi_acks"],
                             options=_options(("Off", "On"))))
    return fields


async def _contact_fields(commands, info, hardware, state):
    fields = _shared_fields(commands, info, hardware, "contacts")
    auto_add = await _payload(commands, "get_autoadd_config", EventType.AUTOADD_CONFIG)
    flags = (auto_add or {}).get("config")
    if type(flags) is int and callable(getattr(commands, "set_autoadd_config", None)):
        state["autoadd_flags"] = flags
        fields.extend(_field(key, label, "boolean", bool(flags & (1 << index)))
                      for index, (key, label) in enumerate(AUTO_ADD_FLAGS))
        if type(auto_add.get("max_hops")) is int:
            fields.append(_numeric("autoadd_max_hops", "Automatic contact hop limit", auto_add["max_hops"], 0, 64))
    path = hardware.get("path_hash_mode")
    if type(path) is int and callable(getattr(commands, "set_path_hash_mode", None)):
        fields.append(_field("path_hash_mode", "Path hash size", "select", path, options=_options(PATH_OPTIONS)))
    return fields


def _supports_cli(commands, hardware):
    protocol = hardware.get("fw ver")
    return type(protocol) is int and protocol >= 14 and callable(getattr(commands, "run_cli_command", None))


async def _cli_reply(commands, command):
    try:
        reply = await commands.run_cli_command(command)
    except TimeoutError:
        return ""
    if getattr(reply, "type", None) is EventType.CLI_REPLY and isinstance(reply.payload, dict):
        value = reply.payload.get("text")
        if isinstance(value, str):
            return value.strip()
    return ""


def _cli_field(key, label, wire, raw):
    if wire in ("on/off", "1/0") and raw in ("on", "off", "1", "0"):
        return _field(key, label, "boolean", raw in ("on", "1"))
    if wire == ("Toggle GPS", "Request a fix") and raw in ("toggle", "once"):
        return _field(key, label, "select", int(raw == "once"), options=_options(wire))
    if type(wire) is int:
        return _field(key, label, "string", "" if raw == "(not set)" else raw, max_bytes=wire)
    if not isinstance(wire, tuple) or len(wire) != 3:
        return None
    if key == "ui.backlight_delay":
        raw = {"always on (-1)": "-1", "disabled (<-1)": "-2"}.get(raw, raw)
    number = raw.removesuffix(" seconds")
    if not re.fullmatch(r"[+-]?\d+(?:\.\d+)?", number) or len(number) > 16:
        return None
    minimum, maximum, step = wire
    value = float(number)
    if type(step) is int:
        if not value.is_integer():
            return None
        value = int(value)
    return _numeric(key, label, value, minimum, maximum, step)


async def _cli_fields(commands, section, state):
    fields = []
    wires = {}
    for key, label, wire in CLI_FIELDS[section]:
        result = await _cli_reply(commands, "get " + key)
        if not result.startswith("> "):
            continue
        field = _cli_field(key, label, wire, result[2:])
        if field is not None:
            fields.append(field)
            wires[key] = wire
    if section == "wifi" and "wifi.enabled" in wires:
        fields.append(_field("wifi.pwd", "New Wi-Fi password", "string", None,
                             secret=True, max_bytes=63, help="Leave blank to keep the configured password."))
        wires["wifi.pwd"] = 63
    state["cli_wires"] = wires
    return fields


async def _snapshot(commands, section, transport):
    if not isinstance(section, str) or section not in SECTIONS:
        raise ValueError("Choose a MeshCore settings section.")
    hardware = await _payload(commands, "send_device_query", EventType.DEVICE_INFO) or {}
    info = await _payload(commands, "send_appstart", EventType.SELF_INFO)
    if info is None:
        raise RuntimeError("The companion radio did not return its settings. Reconnect and read settings again.")
    state = {"info": info, "hardware": hardware}
    fields = []
    if section == "identity":
        fields = _identity_fields(commands, info)
    elif section == "lora":
        fields = _lora_fields(commands, info, hardware)
    elif section == "contacts":
        fields = await _contact_fields(commands, info, hardware, state)
    elif section == "telemetry":
        fields = _shared_fields(commands, info, hardware, section)
    elif section == "tuning":
        tuning = await _payload(commands, "get_tuning", EventType.TUNING_PARAMS)
        if tuning and _known_fields(tuning, ("rx_delay", "airtime_factor")) and callable(getattr(commands, "set_tuning", None)):
            fields = [
                _numeric("rx_delay", "Receive delay base", tuning["rx_delay"] / 1000, 0, 20, 0.001),
                _numeric("airtime_factor", "Airtime factor", tuning["airtime_factor"] / 1000, 0, 99, 0.001,
                         help="Higher values increase the interval between transmissions."),
            ]
    elif section == "clock":
        clock = await _payload(commands, "get_time", EventType.CURRENT_TIME)
        if clock and type(clock.get("time")) is int and callable(getattr(commands, "set_time", None)):
            fields = [_numeric("time", "Unix time (seconds)", clock["time"], 0, 0xFFFFFFFF,
                               help="The firmware only accepts a time at or after the current radio time.")]
    elif section == "sensors":
        sensors = await _payload(commands, "get_custom_vars", EventType.CUSTOM_VARS) or {}
        if callable(getattr(commands, "set_custom_var", None)):
            if sensors.get("gps") in ("0", "1"):
                fields.append(_field("gps", "GPS enabled", "boolean", sensors["gps"] == "1"))
            period = sensors.get("gps_interval")
            if isinstance(period, str) and period.isascii() and period.isdecimal() and len(period) <= 6:
                fields.append(_numeric("gps_interval", "GPS interval (seconds)", int(period), 0, 86400,
                                       help="Use 0 for continuous tracking."))
    elif section == "bluetooth":
        pin = hardware.get("ble_pin")
        if type(pin) is int and 100000 <= pin <= 999999 and callable(getattr(commands, "set_devicepin", None)):
            fields = [_numeric("ble_pin", "New Bluetooth PIN", None, 100000, 999999, secret=True,
                               help="The radio can use the new PIN when you pair again after a restart.")]
    elif section == "scope":
        scope = await _payload(commands, "get_default_flood_scope", EventType.DEFAULT_FLOOD_SCOPE)
        if scope is not None and callable(getattr(commands, "set_default_flood_scope", None)):
            state["scope"] = scope
            fields = [_field("scope_name", "Default region", "string", scope.get("scope_name", ""),
                             help="Enter the region name or leave it blank to clear the default.")]

    if section in CLI_FIELDS and _supports_cli(commands, hardware):
        fields.extend(await _cli_fields(commands, section, state))

    # The clock moves independently, and a pairing PIN must never be included in a public revision.
    revision_values = {field["id"]: field["value"] for field in fields if field["id"] not in {"ble_pin", "time"}}
    if section in ("contacts", "telemetry"):
        revision_values.update({key: info[key] for key in OTHER_PARAMS if key in info})
        revision_values["autoadd_flags"] = state.get("autoadd_flags")
    revision = sha256(dumps([info.get("public_key"), hardware.get("fw ver"), hardware.get("ver"),
                             section, revision_values], sort_keys=True).encode("utf-8")).hexdigest()
    response = {
        "section": section,
        "revision": revision,
        "fields": fields,
        "firmware": hardware.get("ver"),
        "model": hardware.get("model"),
    }
    if not fields:
        response["notice"] = "This radio did not report editable settings in this section."
    return response, state


async def read_meshcore_editor(commands, section=None, *, transport=None):
    if section is not None:
        response, _ = await _snapshot(commands, section, transport)
        return response
    hardware = await _payload(commands, "send_device_query", EventType.DEVICE_INFO) or {}
    pin = hardware.get("ble_pin")
    cli = _supports_cli(commands, hardware)
    return {"sections": [{"id": key, "label": label, "description": description}
                         for key, (label, description) in SECTIONS.items()
                         if (key not in CLI_SECTIONS or cli)
                         and (key != "bluetooth" or cli or (type(pin) is int and 100000 <= pin <= 999999))],
            "model": hardware.get("model"), "firmware": hardware.get("ver")}


def _validate(field, value):
    label, kind = field["label"], field["type"]
    if kind == "boolean":
        if type(value) is not bool:
            raise ValueError(f"Choose whether {label.lower()} is enabled.")
    elif kind in ("integer", "number"):
        if field.get("secret") and isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) == 6:
            value = int(value)
        valid_type = type(value) in ((int,) if kind == "integer" else (int, float))
        if not valid_type or not field["min"] <= value <= field["max"] or not isfinite(value):
            raise ValueError(f"Enter {label.lower()} between {field['min']} and {field['max']}.")
        step = field["step"]
        if not isclose(value / step, round(value / step), rel_tol=0, abs_tol=1e-6):
            raise ValueError(f"Enter {label.lower()} in increments of {step}.")
    elif kind == "select":
        if type(value) is not int or value not in {option["value"] for option in field["options"]}:
            raise ValueError(f"Choose a supported value for {label.lower()}.")
    elif field["id"] == "scope_name":
        if not isinstance(value, str) or any(ord(char) < 32 for char in value):
            raise ValueError("Enter a valid region name.")
        value = value.strip()
        if value:
            value = "#" + value.removeprefix("#")
            if value == "#" or len(value.encode("utf-8")) > 30:
                raise ValueError("Enter a region name no longer than 30 UTF-8 bytes including its #.")
    else:
        byte_limit = field.get("max_bytes", 31)
        if (not isinstance(value, str) or not value.strip() or any(ord(char) < 32 for char in value)
                or len(value.encode("utf-8")) > byte_limit):
            raise ValueError(f"Enter a {label.lower()} between 1 and {byte_limit} UTF-8 bytes.")
    return value


def _radio_wire_value(value):
    # set_radio truncates float MHz/kHz multiplied by 1000. Avoid a one-unit rounding error.
    return nextafter(value, inf) if value * 1000 < round(value * 1000) else value


def _cli_value(wire, value):
    if wire == "on/off":
        return "on" if value else "off"
    if wire == "1/0":
        return str(int(value))
    if type(value) is float:
        # The wire parser expects ordinary decimal rather than exponential notation.
        return f"{value:.3f}".rstrip("0").rstrip(".")
    return str(value)


def _writes(changes, values, state):
    direct = {
        "name": "set_name", "path_hash_mode": "set_path_hash_mode",
        "ble_pin": "set_devicepin", "time": "set_time", "scope_name": "set_default_flood_scope",
    }
    writes = [(direct[key], (changes[key],)) for key in direct if key in changes]
    if changes.keys() & set(COORDINATES):
        writes.append(("set_coords", tuple(values[key] for key in COORDINATES)))
    if changes.keys() & {*MODULATION, "repeat"}:
        freq, bw, sf, cr = (values[key] for key in MODULATION)
        args = (_radio_wire_value(freq), _radio_wire_value(bw), sf, cr)
        if type(state["hardware"].get("repeat")) is bool:
            args = (*args, int(values["repeat"]))
        writes.append(("set_radio", args))
    if "tx_power" in changes:
        # Firmware reads the first byte as a signed power. The SDK encodes an unsigned integer.
        writes.append(("set_tx_power", (values["tx_power"] & 0xFF,)))
    if changes.keys() & set(OTHER_PARAMS):
        params = {key: changes.get(key, state["info"][key]) for key in OTHER_PARAMS}
        writes.append(("set_other_params_from_infos", (params,)))
    if "autoadd_flags" in state and changes.keys() & {"autoadd_max_hops", *(key for key, _ in AUTO_ADD_FLAGS)}:
        flags = state["autoadd_flags"]
        for index, (key, _) in enumerate(AUTO_ADD_FLAGS):
            flags = (flags & ~(1 << index)) | (int(values[key]) << index)
        writes.append(("set_autoadd_config", (flags, values.get("autoadd_max_hops"))))
    if changes.keys() & {"rx_delay", "airtime_factor"}:
        writes.append(("set_tuning", (round(values["rx_delay"] * 1000), round(values["airtime_factor"] * 1000))))
    for key in ("gps", "gps_interval"):
        if key in changes:
            writes.append(("set_custom_var", (key, str(int(changes[key])))))
    for key, wire in state.get("cli_wires", {}).items():
        if key in changes:
            writes.append(("run_cli_command", ("set " + key + " " + _cli_value(wire, changes[key]),)))
    return writes


async def write_meshcore_editor(commands, section, revision, changes, *, transport=None):
    before, state = await _snapshot(commands, section, transport)
    if revision != before["revision"]:
        raise ValueError("The radio settings changed. Read them again before saving.")
    if not isinstance(changes, dict) or not changes:
        raise ValueError("Change a setting before saving.")
    fields = {field["id"]: field for field in before["fields"] if not field.get("readonly")}
    if changes.keys() - fields.keys():
        raise ValueError("One of these settings cannot be changed on this radio.")
    changes = {key: _validate(fields[key], value) for key, value in changes.items()}
    current = {field["id"]: field["value"] for field in before["fields"]}
    changes = {key: value for key, value in changes.items() if value != current[key]}
    if not changes:
        return before
    writes = _writes(changes, {**current, **changes}, state)
    started = monotonic()
    refused = False
    for method, args in writes:
        try:
            if method == "run_cli_command":
                accepted = (await _cli_reply(commands, *args)).startswith(("OK", "> "))
            else:
                reply = await getattr(commands, method)(*args)
                accepted = getattr(reply, "type", None) is EventType.OK
        except TimeoutError:
            refused = True
            break
        if not accepted:
            refused = True
            break
    try:
        after, updated = await _snapshot(commands, section, transport)
    except (RuntimeError, TimeoutError):
        raise RuntimeError("The radio did not return the settings after saving. Reconnect and read them before retrying.") from None

    reported = {field["id"]: field["value"] for field in after["fields"]}
    if "ble_pin" in changes:
        reported["ble_pin"] = updated["hardware"].get("ble_pin")
    if "wifi.pwd" in changes and not refused:
        # Firmware acknowledges this write but the password is never read or returned to a browser.
        reported["wifi.pwd"] = changes["wifi.pwd"]
        after["notice"] = "The radio accepted the new Wi-Fi password. Restart the radio to use the new network settings."
    if changes.get("scope_name"):
        expected_key = sha256(changes["scope_name"].encode("utf-8")).hexdigest()[:32]
        if updated.get("scope", {}).get("scope_key") != expected_key:
            reported["scope_name"] = None
    if "time" in changes and type(reported.get("time")) is int:
        if 0 <= reported["time"] - changes["time"] <= monotonic() - started + 2:
            reported["time"] = changes["time"]
    different = [fields[key]["label"] for key, value in changes.items()
                 if reported.get(key) != value and not (
                     fields[key]["type"] == "number" and type(reported.get(key)) in (int, float)
                     and isclose(reported[key], value, rel_tol=0, abs_tol=fields[key]["step"] / 2)
                 )]
    if different or refused:
        reason = ("The radio reported different values for " + ", ".join(different) + ".") if different else (
            "A write did not acknowledge the request.")
        after["warning"] = reason + " The editor shows the settings read back from the radio."
    return after
