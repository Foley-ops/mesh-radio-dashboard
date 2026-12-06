# SPDX-License-Identifier: GPL-3.0-only
"""Map Meshtastic's client API to the dashboard's common operations."""
from asyncio import get_running_loop
from base64 import b64decode
from binascii import Error as Base64Error
from functools import cache
from hashlib import sha256
from math import isfinite
from queue import Queue, Empty
import re
import sys
from threading import Event, Lock, Thread
from meshtastic.protobuf import admin_pb2, channel_pb2, config_pb2
from meshtastic.util import DEFAULT_KEY
from pubsub import pub


# Received texts are saved when they arrive. The queue only feeds "Read next inbox message".
QUEUE_LIMIT = 500


def event(event_type, **data):
    return {"event": event_type, "data": data}


@cache
def bluetooth_interface():
    """BLEInterface whose close() can safely run again from the library's own disconnect callback."""
    from meshtastic.ble_interface import BLEInterface

    class DashboardBLEInterface(BLEInterface):
        # Works around meshtastic/python issue #921, fixed upstream by PR #976 (merged 2026-11-20, not in
        # 2.7.11). Remove this class once the bundled meshtastic release includes that fix.
        _closed = False
        _link_lost = False  # The radio dropped the link before close() started.
        _exit_handler = None  # Not set yet when setup fails after the radio connected.

        def __new__(cls, *args, **kwargs):
            # Made before __init__ runs, so an interface whose setup failed partway can still close.
            interface = super().__new__(cls)
            interface._close_lock = Lock()
            return interface

        def close(self):
            # BLEInterface passes close() to bleak as its disconnect callback, and bleak calls that on
            # the client's event loop thread. close() then waits for a disconnect on that same loop,
            # which never finishes. Report the link down at once, and never clean up on a loop's thread.
            connected = getattr(self, "isConnected", None)
            if connected is not None:
                connected.clear()
            try:
                get_running_loop()
            except RuntimeError:
                return self._finish_close()
            # The radio dropped the link by itself. Finish closing on another thread. Our own disconnect also
            # lands here, but only after the goodbye was sent.
            self._link_lost = True
            Thread(target=self._finish_close, name="BLEClose", daemon=True).start()

        def _finish_close(self):
            # Close once. A second close() waits for the first, so a reconnect starts only after the link
            # is released. If cleanup raises, a later close() can try again, as upstream allows.
            with self._close_lock:
                if not self._closed:
                    super().close()
                    self._closed = True

        def _sendDisconnect(self):
            # The goodbye can't reach a radio that already dropped the link. Writing it fails, and the library then
            # logs a misleading hint about Linux user groups and pairing PINs.
            if not self._link_lost:
                super()._sendDisconnect()

    return DashboardBLEInterface


def connection_problem(transport, address, error):
    """Say in plain words why a Meshtastic radio didn't connect, or return None to keep the library's message."""
    from bleak.exc import BleakDeviceNotFoundError
    from meshtastic.mesh_interface import MeshInterface

    if getattr(error, "kind", None) == "device_not_found" or isinstance(error, BleakDeviceNotFoundError):
        return ("The Meshtastic radio isn't advertising over Bluetooth. Check that it's on and in range, "
                "and disconnect any other app or phone using it.")
    if isinstance(error, MeshInterface.MeshInterfaceError) and str(error).startswith("Timed out waiting for"):
        # The port or link opened, but the radio's settings never arrived.
        if transport == "ble":
            return "The Meshtastic radio connected over Bluetooth but didn't send its settings. Restart it, then try again."
        if "connection completion" in str(error):
            return (f"No Meshtastic radio answered on {address}. Check that this is the Meshtastic radio's port and "
                    "that the radio runs Meshtastic firmware. If it runs MeshCore, add it as a MeshCore radio.")
        return (f"The Meshtastic radio on {address} didn't finish sending its settings. Unplug it and plug it back "
                "in, then try again.")
    if isinstance(error, TimeoutError) and transport == "ble":
        # bleak gives up on a Bluetooth connection that doesn't complete, with no message of its own.
        return "The Meshtastic radio didn't accept the Bluetooth connection. Check that it's on and in range, then try again."
    return None


def open_interface(interface_class, **options):
    """Create a Meshtastic interface. If setup fails partway, close it, because a half-built
    interface keeps the Bluetooth link or serial port open and blocks every later attempt."""
    interface = interface_class.__new__(interface_class)
    try:
        interface.__init__(**options)
    except BaseException:
        try:
            interface.close()
        except Exception:
            pass
        raise
    return interface


def received_hops(packet):
    if packet.get("viaMqtt") or packet.get("transportMechanism", "TRANSPORT_LORA") != "TRANSPORT_LORA":
        return None
    start, remaining = packet.get("hopStart", 0), packet.get("hopLimit", 0)
    # The SDK's JSON mapping omits zero defaults. Older senders may omit hopStart entirely.
    if type(start) is int and type(remaining) is int and 0 <= remaining <= start <= 7:
        if start or "bitfield" in packet.get("decoded", {}):
            return start - remaining
    return None


def channel_key(value):
    if not isinstance(value, str):
        raise ValueError("Enter a Meshtastic channel key.")
    value = value.strip()
    try:
        if re.fullmatch(r"(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{64})", value):
            key = bytes.fromhex(value)
        else:
            key = b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    except (Base64Error, ValueError):
        raise ValueError("Enter a valid Base64 or hexadecimal channel key.") from None
    if len(key) in (16, 32) or (len(key) == 1 and 1 <= key[0] <= 10):
        return key
    raise ValueError("Use a 16- or 32-byte key, or a Meshtastic preset key such as AQ==.")


def channel_network_key(settings):
    """Compare the network key across preset and expanded key encodings."""
    key = channel_pb2.ChannelSettings.FromString(settings).psk
    if key == b"\0":
        return b""
    if len(key) == 1 and 1 <= key[0] <= 10:
        return DEFAULT_KEY[:-1] + bytes((DEFAULT_KEY[-1] + key[0] - 1,))
    return key


LORA_FIELDS = config_pb2.Config.LoRaConfig.DESCRIPTOR.fields_by_name
LORA_REGIONS = LORA_FIELDS["region"].enum_type
LORA_PRESETS = LORA_FIELDS["modem_preset"].enum_type


def lora_config_view(config):
    def options(enum):
        return [{"value": item.number, "name": item.name} for item in enum.values]

    return {
        "revision": sha256(config.SerializeToString(deterministic=True)).hexdigest(),
        "settings": {
            "region": config.region,
            "preset": config.modem_preset if config.use_preset else None,
            "frequency_slot": config.channel_num,
            "frequency_override": config.override_frequency,
            "bandwidth": config.bandwidth,
            "spread_factor": config.spread_factor,
            "coding_rate": config.coding_rate,
        },
        "regions": options(LORA_REGIONS),
        "presets": options(LORA_PRESETS),
    }


class MeshtasticRadio:
    def __init__(self, transport, address, on_message=None):
        self.messages = Queue()
        self.on_message = on_message
        self.interface = None
        pub.subscribe(self.receive, "meshtastic.receive.text")
        try:
            if transport == "usb":
                from meshtastic.serial_interface import SerialInterface
                self.interface = open_interface(SerialInterface, devPath=address, timeout=20)
            else:
                self.interface = open_interface(bluetooth_interface(), address=address, timeout=20)
        except Exception as error:
            pub.unsubscribe(self.receive, "meshtastic.receive.text")
            problem = connection_problem(transport, address, error)
            if problem:
                raise RuntimeError(problem) from error
            raise

    @property
    def is_connected(self):
        return self.interface.isConnected.is_set()

    def close(self):
        pub.unsubscribe(self.receive, "meshtastic.receive.text")
        self.interface.close()

    def scan_nodes(self):
        """Read the radio's known nodes without sending a mesh broadcast."""
        interface = self.interface
        own_number = getattr(interface.myInfo, "my_node_num", None)
        nodes = []
        for number, entry in (interface.nodesByNum or {}).copy().items():
            if number in (0, own_number):
                continue
            user = entry.get("user", {})
            mqtt = entry.get("viaMqtt") is True
            hops, snr = entry.get("hopsAway"), entry.get("snr")
            nodes.append({
                "id": user.get("id") or f"!{number:08x}",
                "name": user.get("longName") or user.get("shortName"),
                "role": user.get("role"),
                "hops": hops if not mqtt and type(hops) is int and 0 <= hops <= 7 else None,
                "snr": snr if not mqtt and type(snr) in (int, float) and isfinite(snr) else None,
                "via_mqtt": mqtt, "last_heard": entry.get("lastHeard"),
                "details": entry.copy(),
            })
        return event("nearby_nodes", nodes=nodes)

    def receive(self, packet, interface):
        if interface is not self.interface:
            return
        sender = packet.get("fromId") or ("!%08x" % packet.get("from", 0))
        text = packet.get("decoded", {}).get("text")
        if text is None:
            return
        local = getattr(interface.myInfo, "my_node_num", None)
        if packet.get("from") == local:
            return
        data = {"text": text, "sender_timestamp": packet.get("rxTime")}
        hops = received_hops(packet)
        if hops is not None:
            data["hops"] = hops
        destination = packet.get("to")
        if destination in (0xffffffff, None) or packet.get("toId") == "^all":
            name = (interface.nodes or {}).get(sender, {}).get("user", {}).get("longName", sender)
            self.deliver(event("channel_message", channel_idx=packet.get("channel", 0), **{**data, "text": f"{name}: {text}"}))
        elif local is None or destination == local:
            self.deliver(event("contact_message", pubkey_prefix=sender, **data))

    def deliver(self, message):
        """Save a received text right away, then queue it for the next inbox read."""
        if self.on_message is not None:
            try:
                message = self.on_message(message)
            except Exception as exc:
                # Keep the unsaved message queued. Reading it later retries the save.
                print(f"Could not save a received Meshtastic message: {type(exc).__name__}: {exc}", file=sys.stderr,
                      flush=True)
        if "saved_message" in message and self.messages.qsize() >= QUEUE_LIMIT:
            return  # Already in the shared history. Unsaved messages are always kept.
        self.messages.put(message)

    def read_admin(self, request, field):
        """Read a response from the local node through the SDK's admin transport."""
        local = self.interface.localNode
        received = Event()
        response = None

        def on_response(packet):
            nonlocal response
            admin = packet.get("decoded", {}).get("admin", {}).get("raw")
            if admin is not None and admin.HasField(field):
                response = getattr(admin, field)
            received.set()

        packet = local._sendAdmin(request, onResponse=on_response)
        if not received.wait(6) and packet is not None:
            self.interface.responseHandlers.pop(packet.id, None)
        return response

    def read_channel(self, index):
        request = admin_pb2.AdminMessage(get_channel_request=index + 1)
        response = self.read_admin(request, "get_channel_response")
        if response is None or response.index != index:
            raise RuntimeError(f"The radio did not return a fresh reading for channel slot {index}.")
        return response

    def read_lora_settings(self):
        request = admin_pb2.AdminMessage(get_config_request=admin_pb2.AdminMessage.LORA_CONFIG)
        response = self.read_admin(request, "get_config_response")
        if response is None or not response.HasField("lora"):
            raise RuntimeError("The radio did not return its LoRa settings. Check the connection and try again.")
        self.interface.localNode.localConfig.lora.CopyFrom(response.lora)
        return response.lora

    def just_connected_lora_settings(self):
        """Read the config delivered during a newly completed connection handshake."""
        config = self.interface.localNode.localConfig
        if not self.is_connected or not config.HasField("lora"):
            raise RuntimeError("The radio did not include LoRa settings when it connected.")
        return config.lora

    def write_lora_settings(self, region, preset, frequency_slot, clear_frequency_override, revision):
        current = self.read_lora_settings()
        before = lora_config_view(current)
        if revision != before["revision"]:
            raise ValueError("LoRa settings changed since you opened this form. Read them again before saving.")
        if type(region) is not int or (region != current.region and region not in LORA_REGIONS.values_by_number):
            raise ValueError("Choose a region supported by the radio.")
        if preset is None:
            if current.use_preset:
                raise ValueError("Choose a modem preset.")
        elif type(preset) is not int or (preset not in LORA_PRESETS.values_by_number
                                       and preset != before["settings"]["preset"]):
            raise ValueError("Choose a modem preset supported by the radio.")
        if type(frequency_slot) is not int or not 0 <= frequency_slot <= 0xFFFFFFFF:
            raise ValueError("Enter a whole frequency slot number or 0 for automatic.")
        if type(clear_frequency_override) is not bool:
            raise ValueError("Choose whether to clear the fixed frequency override.")
        if (current.override_frequency and not clear_frequency_override
                and (region != current.region or frequency_slot != current.channel_num)):
            raise ValueError("Clear the fixed frequency override before changing the region or slot.")

        updated = config_pb2.Config.LoRaConfig()
        updated.CopyFrom(current)
        updated.region = region
        updated.channel_num = frequency_slot
        if preset is not None:
            updated.use_preset = True
            updated.modem_preset = preset
        if clear_frequency_override:
            updated.override_frequency = 0
        if updated == current:
            return before, False
        # Only the explicit fields above change. Send the rest of the current LoRa settings intact.
        request = admin_pb2.AdminMessage()
        request.set_config.lora.CopyFrom(updated)
        self.interface.localNode._sendAdmin(request, wantResponse=False)
        return lora_config_view(updated), True

    @staticmethod
    def channel_name(channel):
        if channel.role == channel_pb2.Channel.DISABLED:
            return ""
        return channel.settings.name or ("Primary" if channel.index == 0 else f"Channel {channel.index}")

    def read_secondary_slot(self, index):
        local = self.interface.localNode
        if type(index) is not int or not 0 < index < len(local.channels or ()):
            raise ValueError("Choose a secondary channel slot.")
        slot = self.read_channel(index)
        local.channels[index] = slot
        return slot

    def write_verified_channel(self, previous, updated):
        local = self.interface.localNode
        index = previous.index
        local.channels[index] = updated
        try:
            local.writeChannel(index)
        finally:
            # writeChannel sends the request but does not confirm persistence.
            local.channels[index] = previous
        try:
            saved = self.read_channel(index)
        except RuntimeError:
            raise RuntimeError("Channel change sent, but the radio did not confirm it. Reconnect and import channels before retrying.") from None
        local.channels[index] = saved
        if (saved.role != updated.role or saved.settings.name != updated.settings.name
                or saved.settings.psk != updated.settings.psk):
            raise RuntimeError("The channel returned by the radio did not match the requested change.")
        return saved

    def describe_library_slot(self, channel):
        name = self.channel_name(channel)
        editable = channel.index != 0 and channel.role in (channel_pb2.Channel.DISABLED, channel_pb2.Channel.SECONDARY)
        settings = channel.settings.SerializeToString(deterministic=True) if name and channel.HasField("settings") else None
        if name and settings is None:
            editable = False
        return {"name": name, "editable": editable}, settings

    def read_library_slot(self, index):
        local = self.interface.localNode
        channel = self.read_channel(index)
        local.channels[index] = channel
        return self.describe_library_slot(channel)

    def write_library_slot(self, index, name, settings):
        previous = self.interface.localNode.channels[index]
        role = channel_pb2.Channel.SECONDARY if name else channel_pb2.Channel.DISABLED
        channel = channel_pb2.Channel(index=index, role=role)
        if name:
            channel.settings.ParseFromString(settings)
        return self.describe_library_slot(self.write_verified_channel(previous, channel))

    def set_channel(self, channel_idx: int, channel_name: str, channel_secret: str):
        """Add a secondary channel and verify the saved name, role, and key."""
        if not isinstance(channel_name, str) or not channel_name.strip() or "\0" in channel_name or len(channel_name.encode("utf-8")) > 11:
            raise ValueError("Enter a Meshtastic channel name of 1–11 UTF-8 bytes.")
        key = channel_key(channel_secret)
        disabled, secondary = channel_pb2.Channel.DISABLED, channel_pb2.Channel.SECONDARY
        old = self.read_secondary_slot(channel_idx)
        if old.role != disabled:
            raise ValueError("That channel slot is already in use. Choose an empty slot.")
        local = self.interface.localNode
        if any(c.index != channel_idx and c.role != disabled and c.settings.name == channel_name for c in local.channels):
            raise ValueError("A channel with that name is already configured.")
        channel = channel_pb2.Channel(index=channel_idx, role=secondary)
        channel.settings.name = channel_name
        channel.settings.psk = key
        self.write_verified_channel(old, channel)
        return event("command_ok", channel_idx=channel_idx, channel_name=channel_name)

    def remove_channel(self, channel_idx: int, channel_name: str):
        """Disable exactly the selected secondary slot and read it back."""
        if not isinstance(channel_name, str) or not channel_name:
            raise ValueError("Select the channel you want to remove.")
        old = self.read_secondary_slot(channel_idx)
        if old.role != channel_pb2.Channel.DISABLED:
            if old.role != channel_pb2.Channel.SECONDARY:
                raise ValueError("Only secondary channels can be removed.")
            if self.channel_name(old) != channel_name:
                raise ValueError("This slot now contains a different channel. Import channels before retrying.")
            disabled = channel_pb2.Channel(index=channel_idx, role=channel_pb2.Channel.DISABLED)
            self.write_verified_channel(old, disabled)
        return event("command_ok", channel_idx=channel_idx, channel_name="")

    def run(self, action, **args):
        iface = self.interface
        local = iface.localNode
        node = iface.getMyNodeInfo() or {}
        user = node.get("user", {})
        metrics = node.get("deviceMetrics", {})
        if action == "send_appstart":
            lora = local.localConfig.lora
            return event("self_info", name=user.get("longName"), short_name=user.get("shortName"), node_id=user.get("id"),
                         region=lora.DESCRIPTOR.fields_by_name["region"].enum_type.values_by_number[lora.region].name,
                         tx_power=lora.tx_power, hop_limit=lora.hop_limit)
        if action == "send_device_query":
            return event("device_info", model=user.get("hwModel"), ver=getattr(iface.metadata, "firmware_version", None),
                         max_channels=len(local.channels or ()), protocol="Meshtastic")
        if action == "get_bat":
            voltage = metrics.get("voltage")
            charge = metrics.get("batteryLevel")
            return event("battery_info", level=round(voltage * 1000) if voltage else None,
                         reported_battery_percent=charge if isinstance(charge, int) and 0 <= charge <= 100 else None)
        if action == "get_stats_core":
            return event("stats_core", uptime_secs=metrics.get("uptimeSeconds"), tx_air_utilization=metrics.get("airUtilTx"))
        if action == "get_stats_radio":
            return event("stats_radio", channel_utilization=metrics.get("channelUtilization"))
        if action == "get_contacts":
            return {"event": "contacts", "data": {
                key: {"adv_name": entry.get("user", {}).get("longName", key)}
                for key, entry in (iface.nodes or {}).items() if key != user.get("id")}}
        if action == "get_channel":
            index = args["channel_idx"]
            if not 0 <= index < len(local.channels):
                return event("command_error", reason="Channel index out of range")
            channel = local.channels[index]
            return event("channel_info", channel_idx=index, channel_name=self.channel_name(channel))
        if action == "set_channel":
            return self.set_channel(**args)
        if action == "remove_channel":
            return self.remove_channel(**args)
        if action == "get_msg":
            try:
                return self.messages.get_nowait()
            except Empty:
                return event("no_more_messages")
        if action in {"send_msg", "send_chan_msg"}:
            if action == "send_msg":
                packet = iface.sendText(args["msg"], destinationId=args["dst"], wantAck=True)
            else:
                index = args["chan"]
                if not 0 <= index < len(local.channels) or not local.channels[index].role:
                    return event("command_error", reason="Channel is disabled")
                packet = iface.sendText(args["msg"], channelIndex=index)
            return event("message_sent" if action == "send_msg" else "command_ok", packet_id=packet.id)
        if action == "set_name":
            name = args.get("name")
            if not isinstance(name, str) or not name.strip():
                raise ValueError("Enter a name for the radio.")  # The library would call sys.exit() instead.
            local.setOwner(long_name=name.strip())
            return event("command_ok")
        if action == "reboot":
            local.reboot()
            return event("command_ok")
        raise ValueError("This reading or command is unavailable for Meshtastic.")


ACTIONS = {
    "send_appstart", "send_device_query", "get_bat", "get_stats_core", "get_stats_radio",
    "get_contacts", "get_channel", "set_channel", "remove_channel", "get_msg", "send_msg", "send_chan_msg", "set_name", "reboot",
}
