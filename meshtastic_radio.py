# SPDX-License-Identifier: GPL-3.0-only
"""Map Meshtastic's client API to the dashboard's common operations."""
from base64 import b64decode
from binascii import Error as Base64Error
from functools import cache
from math import isfinite
from queue import Queue, Empty
import re
import sys
from threading import Event, Thread, current_thread
from meshtastic.protobuf import admin_pb2, channel_pb2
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
        _closing = False
        _exit_handler = None  # Not set yet when setup fails after the radio connected.

        def close(self):
            # BLEInterface passes close() to bleak as its disconnect callback, and bleak calls that on
            # the client's event loop thread. close() then waits for a disconnect on that same loop,
            # which never finishes. Close once, and never from the loop's own thread.
            if self._closing:
                return
            self._closing = True
            client = getattr(self, "client", None)
            if client is not None and current_thread() is getattr(client, "_eventThread", None):
                # The radio dropped the link by itself. Finish closing on another thread.
                Thread(target=super().close, name="BLEClose", daemon=True).start()
                return
            try:
                super().close()
            except BaseException:
                self._closing = False  # Let a later close() try again, as upstream does.
                raise

    return DashboardBLEInterface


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
            if getattr(error, "kind", None) == "device_not_found":
                raise RuntimeError("The Meshtastic radio isn't advertising over Bluetooth. Check that it's on "
                                   "and in range, and disconnect any other app or phone using it.") from error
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

    def read_channel(self, index):
        """Request a fresh slot from the local node using the SDK's admin transport."""
        local = self.interface.localNode
        received = Event()
        response = None

        def on_response(packet):
            nonlocal response
            admin = packet.get("decoded", {}).get("admin", {}).get("raw")
            if admin is not None and admin.HasField("get_channel_response"):
                response = admin.get_channel_response
            received.set()

        request = admin_pb2.AdminMessage(get_channel_request=index + 1)
        packet = local._sendAdmin(request, onResponse=on_response)
        if not received.wait(6) and packet is not None:
            self.interface.responseHandlers.pop(packet.id, None)
        if response is None or response.index != index:
            raise RuntimeError(f"The radio did not return a fresh reading for channel slot {index}.")
        return response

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
            local.setOwner(long_name=args["name"])
            return event("command_ok")
        if action == "reboot":
            local.reboot()
            return event("command_ok")
        raise ValueError("This reading or command is unavailable for Meshtastic.")


ACTIONS = {
    "send_appstart", "send_device_query", "get_bat", "get_stats_core", "get_stats_radio",
    "get_contacts", "get_channel", "set_channel", "remove_channel", "get_msg", "send_msg", "send_chan_msg", "set_name", "reboot",
}
