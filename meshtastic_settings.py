# SPDX-License-Identifier: GPL-3.0-only
"""Edit one reported Meshtastic configuration section over the local link."""

from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass
from hmac import compare_digest, digest
from json import JSONDecodeError, loads
from math import isfinite
import re
from secrets import token_bytes
from time import sleep

from google.protobuf.descriptor import FieldDescriptor as Field
from google.protobuf.json_format import MessageToDict
from meshtastic.protobuf import admin_pb2, mesh_pb2, nanopb_pb2


Admin = admin_pb2.AdminMessage
REVISION_KEY = token_bytes(32)
CONFIG_SECTIONS = {
    "device": ("Device options", "DEVICE_CONFIG"),
    "position": ("Position", "POSITION_CONFIG"),
    "power": ("Power", "POWER_CONFIG"),
    "network": ("Network", "NETWORK_CONFIG"),
    "display": ("Display", "DISPLAY_CONFIG"),
    "lora": ("Advanced LoRa", "LORA_CONFIG"),
    "bluetooth": ("Bluetooth", "BLUETOOTH_CONFIG"),
    "security": ("Security", "SECURITY_CONFIG"),
}
MODULE_SECTIONS = {
    "mqtt": ("MQTT", "MQTT_CONFIG"),
    "serial": ("Serial module", "SERIAL_CONFIG"),
    "external_notification": ("External notification", "EXTNOTIF_CONFIG"),
    "store_forward": ("Store and forward", "STOREFORWARD_CONFIG"),
    "range_test": ("Range test", "RANGETEST_CONFIG"),
    "telemetry": ("Telemetry", "TELEMETRY_CONFIG"),
    "canned_message": ("Canned messages", "CANNEDMSG_CONFIG"),
    "audio": ("Audio", "AUDIO_CONFIG"),
    "remote_hardware": ("Remote hardware", "REMOTEHARDWARE_CONFIG"),
    "neighbor_info": ("Neighbor info", "NEIGHBORINFO_CONFIG"),
    "ambient_lighting": ("Ambient lighting", "AMBIENTLIGHTING_CONFIG"),
    "detection_sensor": ("Detection sensor", "DETECTIONSENSOR_CONFIG"),
    "paxcounter": ("Paxcounter", "PAXCOUNTER_CONFIG"),
    "statusmessage": ("Status message", "STATUSMESSAGE_CONFIG"),
    "traffic_management": ("Traffic management", "TRAFFICMANAGEMENT_CONFIG"),
    "tak": ("TAK", "TAK_CONFIG"),
}
# The older client schema lacks the last three mask constants.
EXCLUDED_MODULES = {**dict(mesh_pb2.ExcludedModules.items()),
                    "STATUSMESSAGE_CONFIG": 0x8000, "TRAFFICMANAGEMENT_CONFIG": 0x10000, "TAK_CONFIG": 0x20000}
OWNER_FIELDS = {"long_name", "short_name", "is_unmessagable", "is_licensed"}
SPECIALIZED_FIELDS = {
    "device": {"role", "rebroadcast_mode", "serial_enabled", "is_managed"},
    "lora": {"region", "modem_preset", "channel_num", "hop_limit", "tx_power", "tx_enabled"},
    "position": {"gps_enabled", "gps_attempt_time"},
}
SECRET_FIELDS = {("network", "wifi_psk"), ("mqtt", "username"), ("mqtt", "password"), ("bluetooth", "fixed_pin")}
READ_ONLY = {
    ("security", "is_managed"): "Managed mode requires an administrator on another radio to restore local access.",
    ("security", "public_key"): "The radio manages its identity key.",
    ("security", "private_key"): "The radio manages its identity key.",
}
TRANSPORT_FIELDS = {
    ("bluetooth", "enabled"): "usb",
    ("bluetooth", "mode"): "usb",
    ("bluetooth", "fixed_pin"): "usb",
    ("network", "wifi_enabled"): "usb",
    ("display", "displaymode"): "usb",
    ("security", "serial_enabled"): "ble",
    ("serial", "override_console_serial_port"): "ble",
}
VALUE_LIMITS = {
    ("bluetooth", "fixed_pin"): (100000, 999999),
    ("lora", "bandwidth"): (1, 1625),
    ("lora", "spread_factor"): (5, 12),
    ("lora", "coding_rate"): (5, 8),
    ("lora", "override_frequency"): (0, 2500),
    ("mqtt", "map_report_settings.position_precision"): (0, 32),
    ("ambient_lighting", "red"): (0, 255),
    ("ambient_lighting", "green"): (0, 255),
    ("ambient_lighting", "blue"): (0, 255),
    ("traffic_management", "position_precision_bits"): (0, 32),
    ("traffic_management", "nodeinfo_direct_response_max_hops"): (0, 7),
}
UNSIGNED = {Field.TYPE_UINT32: 32, Field.TYPE_FIXED32: 32, Field.TYPE_UINT64: 64, Field.TYPE_FIXED64: 64}
SIGNED = {Field.TYPE_INT32: 32, Field.TYPE_SFIXED32: 32, Field.TYPE_SINT32: 32,
          Field.TYPE_INT64: 64, Field.TYPE_SFIXED64: 64, Field.TYPE_SINT64: 64}
FIELD_TYPES = {Field.TYPE_BOOL: "boolean", Field.TYPE_ENUM: "select", Field.TYPE_STRING: "string",
               Field.TYPE_BYTES: "string", Field.TYPE_DOUBLE: "number", Field.TYPE_FLOAT: "number"}
LABELS = {
    "is_unmessagable": "Reject direct messages",
    "is_licensed": "Licensed operator mode",
    "wifi_psk": "Wi-Fi password",
    "eth_enabled": "Ethernet enabled",
    "gps_mode": "GPS mode",
    "tx_gpio": "GPS TX pin",
    "rx_gpio": "GPS RX pin",
    "use_preset": "Use a modem preset",
    "override_frequency": "Fixed frequency (MHz)",
    "frequency_offset": "Frequency offset (MHz)",
    "bandwidth": "Bandwidth (kHz)",
    "fixed_pin": "Pairing PIN",
}
HELP = {
    ("owner", "is_licensed"): "The radio may remove channel encryption in licensed mode.",
    ("lora", "override_frequency"): "Use 0 to return to the channel frequency.",
    ("lora", "bandwidth"): "Used when the modem preset is off.",
    ("lora", "spread_factor"): "Used when the modem preset is off.",
    ("lora", "coding_rate"): "Used when the modem preset is off.",
    ("security", "admin_key"): "Enter a JSON array of up to three Base64 public keys. An empty array clears the list.",
}
CONFIRMATION = {
    "bluetooth": "Changing Bluetooth settings can require pairing again.",
    "lora": "Changing these LoRa settings can move the radio to a different mesh.",
    "network": "Changing network settings may restart the radio.",
    "remote_hardware": "These settings control which pins can be accessed remotely.",
    "security": "These settings can change how the radio is administered.",
}


class EditableSettingsReadError(RuntimeError):
    def __init__(self, message, pending=None):
        super().__init__(message)
        self.pending = pending


@dataclass(repr=False)
class PendingSettings:
    section: str
    expected: dict


def label(name):
    abbreviations = {"gps", "gpio", "ip", "ipv4", "ipv6", "mqtt", "ntp", "rx", "ssid", "tls", "tx"}
    words = " ".join(part.upper() if part in abbreviations else part for part in name.split("_"))
    return LABELS.get(name, words[:1].upper() + words[1:])


def available_sections(device):
    interface = device.interface
    local = interface.localNode
    metadata = interface.metadata
    excluded = getattr(metadata, "excluded_modules", 0)
    yield "owner", "Radio identity"
    for sections, config, enum in ((CONFIG_SECTIONS, local.localConfig, Admin.ConfigType),
                                   (MODULE_SECTIONS, local.moduleConfig, Admin.ModuleConfigType)):
        for section, (name, message) in sections.items():
            if message not in enum.keys() or excluded & EXCLUDED_MODULES.get(message, 0):
                continue
            if section in config.DESCRIPTOR.fields_by_name and config.HasField(section):
                yield section, name


def read_settings(device, section, from_handshake):
    local = device.interface.localNode
    if section == "owner":
        return device.read_admin(Admin(get_owner_request=True), "get_owner_response")
    config, variant = ((local.moduleConfig, "module_config") if section in MODULE_SECTIONS
                       else (local.localConfig, "config"))
    if from_handshake and config.HasField(section):
        return getattr(config, section)
    sections, enum = ((MODULE_SECTIONS, Admin.ModuleConfigType) if section in MODULE_SECTIONS
                      else (CONFIG_SECTIONS, Admin.ConfigType))
    request = Admin(**{f"get_{variant}_request": enum.Value(sections[section][1])})
    response = device.read_admin(request, f"get_{variant}_response")
    if response is None or not response.HasField(section):
        return None
    value = getattr(response, section)
    getattr(config, section).CopyFrom(value)
    return value


def fresh_settings(device, section, from_handshake=False, pending=None):
    try:
        current = read_settings(device, section, from_handshake)
    except Exception as exc:
        current = None
        cause = exc
    else:
        cause = None
    if current is None:
        text = ("The radio did not confirm the write. Reconnect and read its settings before retrying." if pending
                else "This radio did not return these settings. Check the connection or update its firmware.")
        raise EditableSettingsReadError(text, pending) from cause
    return current


def revision_for(device, section, current):
    identity = f"{getattr(device, 'transport', '')}:{getattr(device, 'address', '')}\0{section}\0".encode()
    return digest(REVISION_KEY, identity + current.SerializeToString(deterministic=True), "sha256").hex()


def fields_for(message, section, prefix=()):
    for field in message.DESCRIPTOR.fields:
        name = field.name
        if section == "owner" and name not in OWNER_FIELDS:
            continue
        if not prefix and (name in SPECIALIZED_FIELDS.get(section, ()) or field.GetOptions().deprecated):
            continue
        # Only the known GPIO list has a safe, fully understood repeated message shape.
        if field.message_type and field.is_repeated and (section, name) != ("remote_hardware", "available_pins"):
            continue
        path = (*prefix, name)
        if field.message_type and not field.is_repeated:
            yield from fields_for(getattr(message, name), section, path)
        else:
            yield ".".join(path), path, field


def value_at(message, path):
    for name in path:
        message = getattr(message, name)
    return message


def numeric_limits(field):
    bits = field.GetOptions().Extensions[nanopb_pb2.nanopb].int_size
    if field.type in UNSIGNED:
        return 0, 2 ** (bits or UNSIGNED[field.type]) - 1
    if field.type in SIGNED:
        limit = 2 ** ((bits or SIGNED[field.type]) - 1)
        return -limit, limit - 1
    return None


def field_type(field):
    if field.is_repeated:
        return "json"
    integer = numeric_limits(field)
    if integer:
        return "string" if integer[1] > (1 << 53) - 1 else "integer"
    return FIELD_TYPES[field.type]


def secret_field(section, name, field):
    return field.type == Field.TYPE_BYTES or (section, name) in SECRET_FIELDS


def readonly_reason(device, section, name):
    reason = READ_ONLY.get((section, name))
    if reason:
        return reason
    transport = TRANSPORT_FIELDS.get((section, name))
    local = device.interface.localNode
    if section == "serial" and local.moduleConfig.serial.override_console_serial_port:
        transport = "ble"
    if transport and getattr(device, "transport", None) != transport:
        return f"Use {'USB' if transport == 'usb' else 'Bluetooth'} to change this setting without losing the link."
    if local.localConfig.HasField("security") and local.localConfig.security.is_managed:
        return "This radio is managed by an administrator."
    return None


def field_visible(device, section, name):
    metadata = device.interface.metadata
    if section == "network" and metadata and getattr(metadata, "firmware_version", ""):
        if name.startswith("wifi_"):
            return bool(metadata.hasWifi)
        if name == "eth_enabled":
            return bool(metadata.hasEthernet)
    return True


def describe_field(device, section, current, name, path, field):
    value = value_at(current, path)
    kind, is_secret = field_type(field), secret_field(section, name, field)
    reason = readonly_reason(device, section, name)
    item = {"id": name, "label": " / ".join(label(part) for part in path), "type": kind}
    if is_secret:
        item.update(value=None, secret=True)
    elif field.is_repeated:
        item["value"] = ([MessageToDict(entry, preserving_proto_field_name=True) for entry in value]
                         if field.message_type else list(value))
    else:
        item["value"] = str(value) if kind == "string" else value
        if isinstance(value, float) and not isfinite(value):
            item["value"] = None
    bounds = VALUE_LIMITS.get((section, name), numeric_limits(field))
    if bounds and kind in {"integer", "number"}:
        minimum, maximum = bounds
        item.update(min=minimum, max=maximum, step=1 if kind == "integer" else "any")
    if field.type == Field.TYPE_ENUM:
        item["options"] = [{"value": option.number, "label": option.name.replace("_", " ").title()}
                           for option in field.enum_type.values if not option.GetOptions().deprecated]
        if value not in {option["value"] for option in item["options"]}:
            item["options"].append({"value": value, "label": f"Current value ({value})"})
    size = field.GetOptions().Extensions[nanopb_pb2.nanopb].max_size
    if field.type == Field.TYPE_STRING and size:
        item["maxLength"] = size - 1
    if reason:
        item.update(readonly=True, help=reason)
    elif (section, name) in HELP:
        item["help"] = HELP[section, name]
    return item


def view(device, section, current):
    result = {"section": section, "revision": revision_for(device, section, current),
              "fields": [describe_field(device, section, current, name, path, field)
                         for name, path, field in fields_for(current, section) if field_visible(device, section, name)]}
    if section in CONFIRMATION:
        result["confirmation"] = CONFIRMATION[section]
    return result


def parse_scalar(field, value, section, name):
    field_kind = FIELD_TYPES.get(field.type)
    nanopb = field.GetOptions().Extensions[nanopb_pb2.nanopb]
    if field.type == Field.TYPE_STRING:
        if not isinstance(value, str) or "\0" in value:
            raise ValueError("Enter text.")
        if section == "owner":
            value = value.strip()
            if not value:
                raise ValueError("Enter a name.")
        size = nanopb.max_size - 1 if nanopb.max_size else 512
        if len(value.encode("utf-8")) > size:
            raise ValueError(f"Use at most {size} UTF-8 bytes.")
        if secret_field(section, name, field) and value == "sekrit":
            raise ValueError("Choose a different value. This word is reserved by Meshtastic.")
        return value
    if field.type == Field.TYPE_BYTES:
        if not isinstance(value, str) or len(value) > 256:
            raise ValueError("Enter a Base64 key.")
        try:
            decoded = b64decode(value, validate=True)
        except Base64Error:
            raise ValueError("Enter a Base64 key.") from None
        if len(decoded) != 32:
            raise ValueError("Enter a 32-byte Base64 key.")
        return decoded
    if field_kind == "boolean":
        if type(value) is not bool:
            raise ValueError("Choose on or off.")
        return value
    if field_kind == "select":
        option = field.enum_type.values_by_number.get(value) if type(value) is int else None
        if option is None or option.GetOptions().deprecated:
            raise ValueError("Choose a listed option.")
        return value
    integer = numeric_limits(field)
    if integer:
        if integer[1] > (1 << 53) - 1 and isinstance(value, str) and re.fullmatch(r"-?\d{1,20}", value):
            value = int(value)
        if type(value) is not int:
            raise ValueError("Enter a whole number.")
    elif type(value) not in {int, float} or not -3.4028234e38 <= value <= 3.4028234e38:
        raise ValueError("Enter a finite number.")
    minimum, maximum = VALUE_LIMITS.get((section, name), integer or (None, None))
    if minimum is not None and not minimum <= value <= maximum:
        raise ValueError(f"Enter a value from {minimum} to {maximum}.")
    return value


def apply_field(message, path, field, section, name, value):
    target, key = value_at(message, path[:-1]), path[-1]
    if not field.is_repeated:
        setattr(target, key, parse_scalar(field, value, section, name))
        return
    if field.type == Field.TYPE_BYTES and isinstance(value, str):
        if len(value) > 1024:
            raise ValueError("Enter a JSON array of Base64 keys.")
        try:
            value = loads(value)
        except JSONDecodeError:
            raise ValueError("Enter a JSON array of Base64 keys.") from None
    maximum = field.GetOptions().Extensions[nanopb_pb2.nanopb].max_count or 32
    if not isinstance(value, list) or len(value) > maximum:
        raise ValueError(f"Enter a JSON array with up to {maximum} items.")
    repeated = getattr(target, key)
    del repeated[:]
    if not field.message_type:
        repeated.extend(parse_scalar(field, item, section, name) for item in value)
        return
    for item in value:
        if not isinstance(item, dict) or set(item) - field.message_type.fields_by_name.keys():
            raise ValueError("Enter an object with supported fields for each item.")
        entry = repeated.add()
        for key, raw in item.items():
            member = field.message_type.fields_by_name[key]
            setattr(entry, key, parse_scalar(member, raw, section, name))


def validate_section(device, section, current, updated):
    for secret_section, name in SECRET_FIELDS:
        # Firmware can return a placeholder. Sending a full config with that placeholder
        # may overwrite the credential on firmware that treats it as literal text.
        if section == secret_section and getattr(updated, name) == "sekrit":
            raise ValueError(f"Enter a replacement for {label(name)} before updating this section.")
    if section == "lora" and not updated.use_preset:
        custom = {"bandwidth": updated.bandwidth, "spread_factor": updated.spread_factor, "coding_rate": updated.coding_rate}
        if current.use_preset or any(getattr(current, name) != value for name, value in custom.items()):
            for name, value in custom.items():
                minimum, maximum = VALUE_LIMITS["lora", name]
                if not minimum <= value <= maximum:
                    raise ValueError(f"{label(name)} must be from {minimum} to {maximum} when the preset is off.")
    if section == "bluetooth" and not updated.enabled and not device.interface.localNode.localConfig.security.serial_enabled:
        security = device.interface.localNode.localConfig
        if current.enabled and security.HasField("security"):
            raise ValueError("Enable the USB serial console before turning Bluetooth off.")
    if section == "security" and current.serial_enabled and not updated.serial_enabled:
        local = device.interface.localNode.localConfig
        if not local.HasField("bluetooth") or not local.bluetooth.enabled:
            raise ValueError("Enable Bluetooth before turning the USB serial console off.")


def write_request(section, updated):
    request = Admin()
    if section == "owner":
        # Firmware updates these flags together with the names. Preserve them along with unchanged names.
        request.set_owner.long_name = updated.long_name
        request.set_owner.short_name = updated.short_name
        request.set_owner.is_licensed = updated.is_licensed
        if updated.HasField("is_unmessagable"):
            request.set_owner.is_unmessagable = updated.is_unmessagable
    else:
        config = request.set_module_config if section in MODULE_SECTIONS else request.set_config
        getattr(config, section).CopyFrom(updated)
    return request


def finish_editable_settings(device, pending, *, from_handshake=False):
    section = pending.section
    for attempt in range(2):
        saved = fresh_settings(device, section, from_handshake, pending)
        different = [path for path, expected in pending.expected.items() if value_at(saved, path) != expected]
        if not different or from_handshake:
            break
        if attempt == 0:
            sleep(0.3)
    result = view(device, section, saved)
    if not different:
        result["notice"] = "Saved and verified on the radio."
        return result
    masked = [path for path in different if (section, ".".join(path)) in SECRET_FIELDS
              and value_at(saved, path) == "sekrit"]
    mismatched = [path for path in different if path not in masked]
    warnings = []
    if mismatched:
        names = ", ".join(label(path[-1]) for path in mismatched)
        warnings.append(f"The radio reported different values for {names}. The editor shows the radio's reading.")
    if masked:
        names = ", ".join(label(path[-1]) for path in masked)
        warnings.append(f"The radio masks {names}, so the new value could not be verified.")
    result["warning"] = " ".join(warnings)
    return result


def editable_settings(device, section=None, revision=None, changes=None, *, from_handshake=False):
    sections = dict(available_sections(device))
    if section is None and revision is None and changes is None:
        return {"sections": [{"id": name, "label": title} for name, title in sections.items()]}
    if not isinstance(section, str) or section not in sections:
        raise ValueError("Choose a settings section reported by this radio.")
    if changes is None and revision is None:
        return view(device, section, fresh_settings(device, section, from_handshake))
    if (not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{64}", revision) is None
            or not isinstance(changes, dict) or not changes or from_handshake):
        raise ValueError("Read these settings and select at least one change before saving.")
    current = fresh_settings(device, section)
    if not compare_digest(revision, revision_for(device, section, current)):
        raise ValueError("The radio settings changed. Read them again before saving.")
    updated = type(current)()
    updated.CopyFrom(current)
    available = {name: (path, field) for name, path, field in fields_for(current, section)}
    expected = {}
    for name, value in changes.items():
        if name not in available or not field_visible(device, section, name):
            raise ValueError("This radio does not offer one of the requested settings.")
        reason = readonly_reason(device, section, name)
        if reason:
            raise ValueError(reason)
        path, field = available[name]
        try:
            apply_field(updated, path, field, section, name, value)
        except (ValueError, OverflowError, TypeError) as exc:
            raise ValueError(f"{label(path[-1])}. {exc}") from None
        expected[path] = value_at(updated, path)
    validate_section(device, section, current, updated)
    if updated == current:
        return {**view(device, section, current), "notice": "These values already match the radio."}
    pending = PendingSettings(section, expected)
    try:
        device.interface.localNode._sendAdmin(write_request(section, updated), wantResponse=False)
    except Exception as exc:
        raise EditableSettingsReadError("The connection was interrupted while saving.", pending) from exc
    return finish_editable_settings(device, pending)
