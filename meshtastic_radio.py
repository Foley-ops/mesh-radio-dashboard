# SPDX-License-Identifier: GPL-3.0-only
"""Map Meshtastic's client API to the dashboard's common operations."""
from asyncio import get_running_loop
from base64 import b64decode
from binascii import Error as Base64Error
from dataclasses import dataclass
from hashlib import sha256
import logging
from math import isfinite
from queue import Queue, Empty
import re
from threading import Event, Lock, Thread, current_thread
from time import monotonic
from meshtastic import publishingThread
from meshtastic.ble_interface import BLEClient, BLEInterface, SERVICE_UUID, TORADIO_UUID
from meshtastic.protobuf import admin_pb2, channel_pb2, config_pb2, mesh_pb2
from meshtastic.util import DEFAULT_KEY
from pubsub import pub


LOGGER = logging.getLogger(__name__)
BLE_SETUP_TIMEOUT = 25
BLE_IO_TIMEOUT = 8
BLE_CLEANUP_TIMEOUT = 3


def event(event_type, **data):
    return {"event": event_type, "data": data}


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
DEVICE_FIELDS = config_pb2.Config.DeviceConfig.DESCRIPTOR.fields_by_name
DEVICE_ROLES = DEVICE_FIELDS["role"].enum_type
REBROADCAST_MODES = DEVICE_FIELDS["rebroadcast_mode"].enum_type
LEGACY_ROLES = {"ROUTER_CLIENT": (2, 3, 15), "REPEATER": (2, 7, 11)}
NEWER_ROLES = {"ROUTER_LATE": (2, 5, 18), "CLIENT_BASE": (2, 7, 9)}
REBROADCAST_ROLES = {"ALL_SKIP_DECODING": ("REPEATER",), "NONE": ("SENSOR", "TRACKER", "TAK_TRACKER")}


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


class DashboardBLEClient(BLEClient):
    def __init__(self, *args, setup_deadline, **kwargs):
        self.setup_deadline = setup_deadline
        try:
            super().__init__(*args, **kwargs)
        except Exception:
            self.close()
            raise

    def async_await(self, coro, timeout=None):
        timeout = BLE_IO_TIMEOUT if timeout is None else timeout
        deadline = self.setup_deadline
        if deadline is not None:
            timeout = min(timeout, deadline - monotonic())
        if timeout <= 0:
            coro.close()
            raise TimeoutError("Timed out setting up Meshtastic Bluetooth.")
        try:
            future = self.async_run(coro)
        except RuntimeError:
            coro.close()
            raise
        try:
            return future.result(timeout)
        except TimeoutError:
            future.cancel()
            raise TimeoutError("Meshtastic Bluetooth operation timed out.") from None

    def disconnect(self):
        self.async_await(self.bleak_client.disconnect(), timeout=BLE_CLEANUP_TIMEOUT)

    def close(self):
        thread = getattr(self, "_eventThread", None)
        if thread is not None and thread.is_alive():
            try:
                self._eventLoop.call_soon_threadsafe(self._eventLoop.stop)
            except RuntimeError:
                pass  # The BLE loop already stopped.
            thread.join(timeout=BLE_CLEANUP_TIMEOUT)


class DashboardBLEInterface(BLEInterface):
    def __init__(self, *args, on_created=None, **kwargs):
        self._dashboard_close_lock = Lock()
        self._dashboard_closed = False
        self._setup_deadline = monotonic() + BLE_SETUP_TIMEOUT
        self._exit_handler = None  # The SDK installs this only after setup succeeds.
        if on_created is not None:
            # The SDK can publish incoming text before its constructor returns.
            on_created(self)
        try:
            super().__init__(*args, **kwargs)
        except Exception:
            if hasattr(self, "client"):
                self.close()
            raise
        self._setup_deadline = None
        client = self.client
        if client is not None:
            client.setup_deadline = None

    def find_device(self, address):
        with DashboardBLEClient(setup_deadline=self._setup_deadline) as scanner:
            advertised = scanner.discover(timeout=5, return_adv=True, service_uuids=[SERVICE_UUID])
        matches = [device for device, data in advertised.values()
                   if SERVICE_UUID in data.service_uuids and address in (None, device.address, device.name)]
        if len(matches) != 1:
            raise self.BLEError("Could not find the saved Meshtastic Bluetooth radio.")
        return matches[0]

    def connect(self, address=None):
        device = self.find_device(address)
        client = DashboardBLEClient(device, setup_deadline=self._setup_deadline,
                                    disconnected_callback=lambda _: self.close())
        # Keep the client reachable if the connection or notification setup fails.
        self.client = client
        client.connect()
        return client

    def _waitConnected(self, timeout=30):
        if self._setup_deadline is not None:
            timeout = min(timeout, max(0, self._setup_deadline - monotonic()))
        super()._waitConnected(timeout)

    def waitForConfig(self):
        if self._setup_deadline is None:
            return super().waitForConfig()
        # _waitConnected only returns after the SDK has processed config_complete.
        if not (self.myInfo and self.nodes and self.localNode.localConfig and self.localNode.channels):
            raise self.MeshInterfaceError("The radio returned incomplete Meshtastic settings.")

    def _sendDisconnect(self):
        client = self.client
        if client and client.bleak_client.is_connected and not self.noProto:
            # Send only the disconnect control frame. The SDK's general send path
            # can otherwise wait for space in an old TX queue during shutdown.
            frame = mesh_pb2.ToRadio(disconnect=True).SerializeToString()
            client.async_await(client.bleak_client.write_gatt_char(TORADIO_UUID, frame, response=True),
                               timeout=BLE_CLEANUP_TIMEOUT)

    def _receiveFromRadioImpl(self):
        try:
            super()._receiveFromRadioImpl()
        except Exception:
            LOGGER.debug("Meshtastic Bluetooth receive stopped", exc_info=True)
        finally:
            if not self._dashboard_closed:
                self.close()

    def close(self):
        # SDK cleanup waits for the BLE loop and receive thread. Neither can
        # run it directly in its own disconnect callback or error handler.
        self.isConnected.clear()
        if current_thread() is not getattr(self, "_receiveThread", None):
            try:
                get_running_loop()
            except RuntimeError:
                self._close_dashboard_link()
                return
        Thread(target=self._close_dashboard_link, name="Meshtastic BLE cleanup", daemon=True).start()

    def _close_dashboard_link(self):
        with self._dashboard_close_lock:
            if self._dashboard_closed:
                return
            self._dashboard_closed = True
            client = self.client
            if client is not None:
                client.setup_deadline = None
            try:
                super().close()
            except Exception:
                LOGGER.debug("Meshtastic Bluetooth cleanup failed", exc_info=True)
                if client is not None:
                    client.close()
                    self.client = None
                self._disconnected()


@dataclass(frozen=True)
class _PendingText:
    packet: dict


class MeshtasticRadio:
    def __init__(self, transport, address, *, messages=None):
        self.messages = Queue() if messages is None else messages
        self.interface = None
        pub.subscribe(self.receive, "meshtastic.receive.text")
        try:
            if transport == "usb":
                from meshtastic.serial_interface import SerialInterface
                self.interface = SerialInterface(devPath=address, timeout=20)
            else:
                self.interface = DashboardBLEInterface(address=address, timeout=20, on_created=self._attach_interface)
        except Exception:
            self._unsubscribe_text()
            raise

    def _attach_interface(self, interface):
        self.interface = interface

    @property
    def is_connected(self):
        return self.interface.isConnected.is_set()

    def close(self):
        if isinstance(self.interface, DashboardBLEInterface):
            try:
                self.interface.close()
            finally:
                self._unsubscribe_text()
            return
        self._unsubscribe_text()
        self.interface.close()

    def _unsubscribe_text(self):
        if not isinstance(self.interface, DashboardBLEInterface):
            pub.unsubscribe(self.receive, "meshtastic.receive.text")
            return
        drained = Event()

        def unsubscribe():
            try:
                pub.unsubscribe(self.receive, "meshtastic.receive.text")
            finally:
                drained.set()

        # The publisher processes text queued by the receiver before removing this listener.
        publishingThread.queueWork(unsubscribe)
        drained.wait(1)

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
        local = getattr(interface.myInfo, "my_node_num", None)
        if isinstance(interface, DashboardBLEInterface) and local is None:
            # Keep FIFO order across reconnects and wait for the local node ID before filtering.
            self.messages.put(_PendingText(packet))
        elif message := self._message_event(packet, interface, local):
            self.messages.put(message)

    @staticmethod
    def _message_event(packet, interface, local):
        sender = packet.get("fromId") or ("!%08x" % packet.get("from", 0))
        text = packet.get("decoded", {}).get("text")
        if text is None:
            return
        if packet.get("from") == local:
            return
        data = {"text": text, "sender_timestamp": packet.get("rxTime")}
        hops = received_hops(packet)
        if hops is not None:
            data["hops"] = hops
        destination = packet.get("to")
        if destination in (0xffffffff, None) or packet.get("toId") == "^all":
            name = (interface.nodes or {}).get(sender, {}).get("user", {}).get("longName", sender)
            data["text"] = f"{name}: {text}"
            return event("channel_message", channel_idx=packet.get("channel", 0), **data)
        if local is None or destination == local:
            return event("contact_message", pubkey_prefix=sender, **data)

    def _next_message(self):
        interface = self.interface
        local = getattr(interface.myInfo, "my_node_num", None)
        if isinstance(interface, DashboardBLEInterface) and local is None:
            return event("no_more_messages")
        while True:
            try:
                message = self.messages.get_nowait()
            except Empty:
                return event("no_more_messages")
            if isinstance(message, _PendingText):
                message = self._message_event(message.packet, interface, local)
            if message is not None:
                return message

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

    def read_config(self, config_type, field, title):
        request = admin_pb2.AdminMessage(get_config_request=config_type)
        response = self.read_admin(request, "get_config_response")
        if response is None or not response.HasField(field):
            raise RuntimeError(f"The radio did not return its {title} settings. Check the connection and try again.")
        config = getattr(response, field)
        getattr(self.interface.localNode.localConfig, field).CopyFrom(config)
        return config

    def just_connected_config(self, field, title):
        """Read the config delivered during a newly completed connection handshake."""
        config = self.interface.localNode.localConfig
        if not self.is_connected or not config.HasField(field):
            raise RuntimeError(f"The radio did not include {title} settings when it connected.")
        return getattr(config, field)

    def read_lora_settings(self):
        return self.read_config(admin_pb2.AdminMessage.LORA_CONFIG, "lora", "LoRa")

    def just_connected_lora_settings(self):
        return self.just_connected_config("lora", "LoRa")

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

    def read_device_settings(self):
        return self.read_config(admin_pb2.AdminMessage.DEVICE_CONFIG, "device", "device")

    def just_connected_device_settings(self):
        return self.just_connected_config("device", "device")

    def device_config_view(self, config):
        firmware = getattr(self.interface.metadata, "firmware_version", "") or ""
        match = re.match(r"(\d+)\.(\d+)\.(\d+)", firmware)
        version = tuple(map(int, match.groups())) if match else None
        roles = [name for name in DEVICE_ROLES.values_by_name
                 if (not version or name not in NEWER_ROLES or version >= NEWER_ROLES[name])
                 and (name not in LEGACY_ROLES or (version and version < LEGACY_ROLES[name]))]
        modes = list(REBROADCAST_MODES.values_by_name)
        if version and version < (2, 5, 8):
            modes.remove("CORE_PORTNUMS_ONLY")
        role_defaults = {}
        if version and version >= (2, 2, 24):
            role_defaults["CLIENT_HIDDEN"] = "LOCAL_ONLY"
        if version and version >= (2, 5, 9):
            role_defaults["ROUTER"] = "CORE_PORTNUMS_ONLY"
        if version and (2, 5, 18) <= version < (2, 7, 11):
            role_defaults["ROUTER_LATE"] = "CORE_PORTNUMS_ONLY"
        role = DEVICE_ROLES.values_by_number.get(config.role)
        mode = REBROADCAST_MODES.values_by_number.get(config.rebroadcast_mode)
        return {
            "revision": sha256(config.SerializeToString(deterministic=True)).hexdigest(),
            "settings": {"role": role.name if role else str(config.role),
                         "rebroadcast_mode": mode.name if mode else str(config.rebroadcast_mode)},
            "options": {"roles": roles, "rebroadcast_modes": modes,
                        "rebroadcast_roles": REBROADCAST_ROLES, "role_defaults": role_defaults},
        }

    def write_device_settings(self, current, role, rebroadcast_mode, revision):
        before = self.device_config_view(current)
        if revision != before["revision"]:
            raise ValueError("Meshtastic device settings changed. Read them again before saving.")
        requested = {"role": role, "rebroadcast_mode": rebroadcast_mode}
        if requested == before["settings"]:
            return False
        if role not in before["options"]["roles"]:
            raise ValueError("Choose a Meshtastic role available on this firmware.")
        if rebroadcast_mode not in before["options"]["rebroadcast_modes"]:
            raise ValueError("Choose a Meshtastic rebroadcast mode.")
        required_roles = REBROADCAST_ROLES.get(rebroadcast_mode)
        if required_roles and role not in required_roles:
            raise ValueError("That rebroadcast mode requires a different Meshtastic role.")
        default = before["options"]["role_defaults"].get(role)
        if role != before["settings"]["role"] and default and default != rebroadcast_mode:
            raise ValueError(f"Changing to {role} applies {default}. Save the role before choosing another mode.")

        request = admin_pb2.AdminMessage()
        request.set_config.device.CopyFrom(current)
        request.set_config.device.role = DEVICE_ROLES.values_by_name[role].number
        request.set_config.device.rebroadcast_mode = REBROADCAST_MODES.values_by_name[rebroadcast_mode].number
        try:
            self.interface.localNode._sendAdmin(request, wantResponse=False)
        except Exception as exc:
            raise RuntimeError("The connection was interrupted while saving Meshtastic device settings.") from exc
        return True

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
            return self._next_message()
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
