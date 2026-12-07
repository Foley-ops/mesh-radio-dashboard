# SPDX-License-Identifier: GPL-3.0-only
"""Map Meshtastic's client API to the dashboard's common operations."""
from asyncio import all_tasks, current_task, get_running_loop, wait, wait_for
from base64 import b64decode
from binascii import Error as Base64Error
from collections import deque
from concurrent.futures import CancelledError
from dataclasses import dataclass
from hashlib import sha256
import logging
from math import isfinite
from queue import Queue, Empty
import re
import sys
from threading import Event, Lock, Thread, current_thread
from time import monotonic
from bleak import BleakScanner
from meshtastic import publishingThread
from meshtastic.ble_interface import BLEClient, BLEInterface, TORADIO_UUID
from meshtastic.protobuf import admin_pb2, channel_pb2, config_pb2, mesh_pb2
from meshtastic.util import DEFAULT_KEY
from pubsub import pub


# Received texts are saved when they arrive. The queue only feeds "Read next inbox message".
QUEUE_LIMIT = 500
PENDING_DIAGNOSTICS_LIMIT = 64
LOGGER = logging.getLogger(__name__)
# Bluetooth setup, from the first scan to the radio's settings, has this many seconds. That leaves room for the scans
# the library and bleak make, and for a radio with many nodes (radios tested on macOS took 14-26 s), and still ends
# before the 65 s a request waits, so the request says why it failed. After setup, each Bluetooth read or write has
# BLE_IO_TIMEOUT, and each cleanup step BLE_CLEANUP_TIMEOUT, so a silent radio can't hang the dashboard.
BLE_SETUP_TIMEOUT = 50
BLE_IO_TIMEOUT = 8
BLE_CLEANUP_TIMEOUT = 3
BLE_SETUP_DROPPED = ("The Meshtastic radio dropped the Bluetooth link during setup. Check that it's in range and that "
                     "no other app or phone is using it, then try again.")


def event(event_type, **data):
    return {"event": event_type, "data": data}


class ConnectTimeout(TimeoutError):
    """The Bluetooth connection itself ran out of time, as opposed to a setup step after the radio accepted it."""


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
    if isinstance(error, ConnectTimeout):
        # bleak gives up on a Bluetooth connection that doesn't complete, with no message of its own.
        return "The Meshtastic radio didn't accept the Bluetooth connection. Check that it's on and in range, then try again."
    if isinstance(error, TimeoutError) and transport == "ble":
        # The radio accepted the link, then a later step, such as subscribing to its messages, ran out of time.
        return ("The Meshtastic radio connected over Bluetooth but stopped answering during setup. Check that it's in "
                "range, or restart it, then try again.")
    return None


def write_problem(cause):
    """Say in plain words why a Bluetooth write to a Meshtastic radio failed. The library's own message asks about
    Linux user groups and pairing PINs whatever went wrong, even on macOS or when the radio just didn't answer."""
    if isinstance(cause, TimeoutError):
        return "The radio didn't confirm the Bluetooth write. Check that it's on and in Bluetooth range, then try again."
    problem = "Could not write to the radio over Bluetooth. Check that it's on and in Bluetooth range, then try again."
    # BlueZ and Windows refuse writes to a radio that asks for a PIN until the system has paired with it.
    if sys.platform.startswith("linux"):
        problem += " If it keeps failing, pair the radio in the system's Bluetooth settings first."
    elif sys.platform == "win32":
        problem += " If it keeps failing, pair the radio in Windows Bluetooth settings first."
    return problem


def open_interface(interface_class, attach, **options):
    """Create a Meshtastic interface. If setup fails partway, close it, because a half-built
    interface keeps the Bluetooth link or serial port open and blocks every later attempt."""
    interface = interface_class.__new__(interface_class)
    attach(interface)  # The library can hand over received texts before setup finishes.
    try:
        interface.__init__(**options)
    except BaseException:
        try:
            interface.close()
        except Exception as error:
            # Say so, as closing a connected radio does: the radio may still hold the link until the system drops it.
            reason = str(error) or type(error).__name__
            print(f"A Meshtastic radio did not finish disconnecting after a failed connection: {reason}",
                  file=sys.stderr, flush=True)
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
            "hop_limit": config.hop_limit,
            "tx_enabled": config.tx_enabled,
            "tx_power": config.tx_power,
            "bandwidth": config.bandwidth,
            "spread_factor": config.spread_factor,
            "coding_rate": config.coding_rate,
        },
        "regions": options(LORA_REGIONS),
        "presets": options(LORA_PRESETS),
    }


class DashboardBLEClient(BLEClient):
    """BLEClient whose every step has a time limit, within the setup deadline while connecting."""

    def __init__(self, *args, setup_deadline, **kwargs):
        self.setup_deadline = setup_deadline
        self._writing = Lock()
        try:
            super().__init__(*args, **kwargs)
        except Exception:
            self.close()
            raise

    def connect(self, **kwargs):
        # Never cancel bleak's connect from outside. On macOS that leaves the connection request pending with nothing
        # to cancel it: once the radio is reachable the system links it, and it stops advertising for every retry.
        # bleak cancels the request itself when its own time limit ends, so give it one that ends before the setup
        # deadline. bleak applies it twice: to its scan for the address, then to the connection.
        left = BLE_SETUP_TIMEOUT if self.setup_deadline is None else self.setup_deadline - monotonic()
        limit = (left - BLE_CLEANUP_TIMEOUT) / 2
        if limit <= 0:
            raise ConnectTimeout("Timed out setting up Meshtastic Bluetooth.")
        try:
            # Wait a little longer than bleak, so its own time limit always ends the connection request first.
            return self._wait(self.bleak_client.connect(timeout=limit, **kwargs), left + BLE_CLEANUP_TIMEOUT)
        except TimeoutError:
            raise ConnectTimeout("The Meshtastic radio didn't accept the Bluetooth connection.") from None

    def write_gatt_char(self, *args, timeout=None, **kwargs):
        # bleak's macOS backend tracks one unconfirmed write per characteristic: a write started while another waits
        # for the radio's confirmation takes that confirmation over, and the first never finishes. BlueZ refuses the
        # second write instead. The library writes from more than one thread, so write one at a time.
        timeout = BLE_IO_TIMEOUT if timeout is None else timeout
        started = monotonic()
        if not self._writing.acquire(timeout=max(0, timeout)):
            raise TimeoutError("Meshtastic Bluetooth operation timed out.")
        try:
            return self.async_await(self.bleak_client.write_gatt_char(*args, **kwargs),
                                    timeout=timeout - (monotonic() - started))
        finally:
            self._writing.release()

    def discover(self, timeout=5.0, **kwargs):
        # A scan always lasts its whole timeout.
        return self.async_await(BleakScanner.discover(timeout=timeout, **kwargs), timeout=timeout + BLE_IO_TIMEOUT)

    def disconnect(self):
        self._wait(self._disconnect_in_time(), BLE_CLEANUP_TIMEOUT + 1)  # A second more for bleak's own cleanup.

    async def _disconnect_in_time(self):
        # The time limit runs on the client's own loop, so bleak has finished its cleanup when this ends, and the
        # link's state can be trusted afterwards.
        await wait_for(self.bleak_client.disconnect(), BLE_CLEANUP_TIMEOUT)

    def async_await(self, coro, timeout=None):
        # The library waits forever. A step on a loop that close() already stopped never finishes, which would park
        # the receive thread for good, and a silent radio would hold its connection attempt.
        timeout = BLE_IO_TIMEOUT if timeout is None else timeout
        deadline = self.setup_deadline
        if deadline is not None:
            timeout = min(timeout, deadline - monotonic())
        return self._wait(coro, timeout)

    def _wait(self, coro, timeout):
        if timeout <= 0:
            coro.close()
            raise TimeoutError("Timed out setting up Meshtastic Bluetooth.")
        try:
            future = self.async_run(coro)
        except RuntimeError:
            coro.close()  # The Bluetooth loop is already closed.
            raise
        if sys.stdout is not None:
            sys.stdout.flush()  # Like the library: macOS delivers some Bluetooth callbacks only after some output.
        try:
            return future.result(timeout)
        except TimeoutError:
            if not self._eventLoop.is_closed():
                future.cancel()  # A closed loop has nothing left to cancel, and asking it would log an error.
            raise TimeoutError("Meshtastic Bluetooth operation timed out.") from None
        except CancelledError:
            # close() cancels what still waits on this loop, as when the radio drops the link. Only setup shows this
            # error: later reads and writes report their own. The dashboard would take a cancellation for its own.
            raise ConnectionError(BLE_SETUP_DROPPED) from None

    def close(self):
        thread = getattr(self, "_eventThread", None)
        if thread is not None and thread.is_alive():
            stopping = self._stop_loop()
            try:
                self.async_run(stopping)
            except RuntimeError:
                stopping.close()  # The Bluetooth loop already stopped.
            thread.join(timeout=BLE_CLEANUP_TIMEOUT)

    async def _stop_loop(self):
        # Cancel what still waits on this loop, such as a read the receive thread asked for as the link closed, and
        # let it finish. Left waiting, it would hold that thread until its time limit and log an error once freed.
        waiting = all_tasks() - {current_task()}
        for task in waiting:
            task.cancel()
        if waiting:
            await wait(waiting, timeout=1)
        get_running_loop().stop()


class DashboardBLEInterface(BLEInterface):
    """BLEInterface with time limits on setup and cleanup, and a close() that is safe from any thread."""
    # close() works around meshtastic/python issue #921, fixed upstream by PR #976 (merged 2026-11-20, not in
    # 2.7.11). Keep the time limits when that fix arrives.
    _closed = False
    _link_lost = False  # The radio dropped the link, or reading from it stopped, before close() started.
    _exit_handler = None  # The library sets this only after setup succeeds.
    _setup_deadline = None

    def __new__(cls, *args, **kwargs):
        # Made before __init__ runs, so an interface whose setup failed partway can still close.
        interface = super().__new__(cls)
        interface._close_lock = Lock()
        return interface

    def __init__(self, *args, **kwargs):
        self._setup_deadline = monotonic() + BLE_SETUP_TIMEOUT
        super().__init__(*args, **kwargs)
        self._setup_deadline = None
        if self.client is not None:
            self.client.setup_deadline = None

    def connect(self, address=None):
        # Find and connect the radio as the library does: scan, then connect by address on the new client's own
        # Bluetooth loop. On macOS a device that another client's scan found belongs to that client's loop: connecting
        # with it fails, and the link it starts stays up with nothing to close it.
        device = self.find_device(address)
        client = DashboardBLEClient(device.address, setup_deadline=self._setup_deadline,
                                    disconnected_callback=lambda _: self.close())
        self.client = client  # Reachable by close() if connecting fails.
        client.connect()
        client.discover()  # The library scans once more after connecting. Its steps are the ones tested on radios.
        return client

    def _waitConnected(self, timeout=30):
        if self._setup_deadline is None:
            return super()._waitConnected(timeout)
        end = min(monotonic() + timeout, self._setup_deadline)
        # Wait in short steps: when the link drops during setup, the settings never come and nothing ends this wait.
        while not self.isConnected.wait(0.1) and monotonic() < end:
            if self._link_lost or self._closed:
                raise ConnectionError(BLE_SETUP_DROPPED)
        super()._waitConnected(0)  # Fails as the library does, if the settings didn't arrive in time.

    def waitForConfig(self):
        if self._setup_deadline is None:
            return super().waitForConfig()
        # During setup, _waitConnected returns only once the library has the radio's settings.
        if not (self.myInfo and self.nodes and self.localNode.localConfig and self.localNode.channels):
            raise self.MeshInterfaceError("The Meshtastic radio sent incomplete settings. Restart it, then try again.")

    def _receiveFromRadioImpl(self):
        try:
            super()._receiveFromRadioImpl()
        except Exception:
            LOGGER.debug("Meshtastic Bluetooth receive stopped", exc_info=True)
        finally:
            if not self._closed:
                self.close()  # Reading stopped, so the link is gone. Report it, so the radio can reconnect.

    def close(self):
        # Report the link down at once, so the dashboard stops using it and can reconnect.
        connected = getattr(self, "isConnected", None)
        if connected is not None:
            connected.clear()
        if not self._on_library_thread():
            return self._finish_close()
        # The radio dropped the link, or reading stopped. Cleanup waits for the thread that called this, so finish
        # on another one, and skip the goodbye the radio can't receive.
        self._link_lost = True
        Thread(target=self._close_after_drop, name="BLEClose", daemon=True).start()

    def _close_after_drop(self):
        try:
            self._finish_close()
        except Exception:
            # Nobody waits for this close to report a problem, and the radio already reads as disconnected.
            LOGGER.debug("Meshtastic Bluetooth cleanup after a dropped link failed", exc_info=True)

    def _on_library_thread(self):
        """bleak calls close() on its loop thread when the link drops, and the receive thread calls it when reading stops."""
        if current_thread() is getattr(self, "_receiveThread", None):
            return True
        try:
            get_running_loop()
        except RuntimeError:
            return False
        return True

    def _finish_close(self):
        # Close once. A second close() waits for the first, so a reconnect starts only after the link is released.
        with self._close_lock:
            if self._closed:
                return
            client = getattr(self, "client", None)
            if client is not None:
                client.setup_deadline = None  # Cleanup has its own time limits, even after setup ran out of time.
            try:
                super().close()
            except Exception:
                if client is not None and self._link_up(client):
                    # The system still holds the link. Keep the client's loop, so bleak's report of the disconnect,
                    # or a later close(), can finish the job.
                    raise
                # The disconnect was asked for and bleak reports the link down, so nothing is left to wait for.
                LOGGER.debug("Meshtastic Bluetooth disconnect did not finish", exc_info=True)
                self._release_client(client)
            self._closed = True

    @staticmethod
    def _link_up(client):
        return bool(getattr(getattr(client, "bleak_client", None), "is_connected", False))

    def _release_client(self, client):
        """Finish cleanup that the library skipped when its disconnect failed: stop the client's loop thread and
        report the radio disconnected."""
        if client is not None:
            client.close()  # Bounded by its own time limits.
        self.client = None
        self._disconnected()

    def _sendDisconnect(self):
        # The goodbye can't reach a radio that dropped the link. Writing it fails, and the library then logs a
        # misleading hint about Linux user groups and pairing PINs.
        client = getattr(self, "client", None)
        if self._link_lost or client is None or self.noProto or not client.bleak_client.is_connected:
            return
        # Write only the goodbye. The library's send path can wait for space in the radio's old send queue.
        frame = mesh_pb2.ToRadio(disconnect=True).SerializeToString()
        try:
            client.write_gatt_char(TORADIO_UUID, frame, response=True, timeout=BLE_CLEANUP_TIMEOUT)
        except Exception:
            # The radio can drop the link meanwhile. Disconnecting follows either way.
            LOGGER.debug("Meshtastic Bluetooth goodbye failed", exc_info=True)

    def _sendToRadioImpl(self, toRadio):
        try:
            super()._sendToRadioImpl(toRadio)
        except self.BLEError as error:
            if error.kind != self.BLEError.WRITE_ERROR:
                raise
            raise self.BLEError(write_problem(error.__cause__), error.kind) from error.__cause__


@dataclass(frozen=True)
class _PendingText:
    """A text that arrived before the radio said which node it is. Reading it from the inbox saves it."""
    packet: dict


class MeshtasticRadio:
    _last_packet_signal = (None, None)

    def __init__(self, transport, address, on_message=None, *, messages=None, on_packet=None):
        self.transport, self.address = transport, address
        self.messages = Queue() if messages is None else messages
        self.on_message = on_message
        self.on_packet = on_packet
        self._pending_packets = deque(maxlen=PENDING_DIAGNOSTICS_LIMIT)
        self.interface = None
        pub.subscribe(self.receive, "meshtastic.receive.text")
        pub.subscribe(self._receive_packet_signal, "meshtastic.receive")
        try:
            if transport == "usb":
                from meshtastic.serial_interface import SerialInterface
                self.interface = open_interface(SerialInterface, self._attach_interface, devPath=address, timeout=20)
            else:
                self.interface = open_interface(DashboardBLEInterface, self._attach_interface,
                                                address=address, timeout=20)
            if self.on_packet is not None:
                # Keep deferred diagnostics on the same publishing thread as live packets.
                publishingThread.queueWork(self._flush_pending_packets)
        except Exception as error:
            self._unsubscribe_packets()
            problem = connection_problem(transport, address, error)
            if problem:
                raise RuntimeError(problem) from error
            raise

    def _attach_interface(self, interface):
        self.interface = interface

    @property
    def is_connected(self):
        return self.interface.isConnected.is_set()

    def close(self):
        try:
            self.interface.close()
        finally:
            self._unsubscribe_packets()  # After the link closes, so texts that arrived meanwhile are still saved.

    def _unsubscribe_packets(self):
        drained = Event()

        def unsubscribe():
            try:
                pub.unsubscribe(self.receive, "meshtastic.receive.text")
                pub.unsubscribe(self._receive_packet_signal, "meshtastic.receive")
            finally:
                drained.set()

        # Stop listening on the library's publishing thread, after the texts it already holds, so those are still
        # saved. Wait at most a second: a busy publisher must not hold up closing the radio.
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

    def _receive_packet_signal(self, packet, interface):
        if self.interface is None or interface is not self.interface or packet.get("viaMqtt"):
            return
        # Older firmware can omit the transport, which defaults to LoRa.
        transport = packet.get("transportMechanism", "TRANSPORT_LORA")
        if transport not in ("TRANSPORT_LORA", "TRANSPORT_LORA_ALT1", "TRANSPORT_LORA_ALT2", "TRANSPORT_LORA_ALT3"):
            return
        local = getattr(getattr(interface, "myInfo", None), "my_node_num", None)
        sender = packet.get("from")
        if type(sender) is not int or sender <= 0:
            return
        if local is None:
            if self.on_packet is not None:
                self._pending_packets.append(packet)
            return
        if self._pending_packets:
            self._flush_pending_packets()
        if sender != local:
            self._record_received_packet(packet)

    def _flush_pending_packets(self):
        local = getattr(getattr(self.interface, "myInfo", None), "my_node_num", None)
        if local is not None:
            while self._pending_packets:
                packet = self._pending_packets.popleft()
                if packet["from"] != local:
                    self._record_received_packet(packet)

    def _record_received_packet(self, packet):
        # Keep the last measured signal when the SDK omits RSSI on a packet.
        rssi = packet.get("rxRssi")
        if type(rssi) is int and rssi != 0:
            snr = packet.get("rxSnr")
            self._last_packet_signal = (rssi, snr if type(snr) in (int, float) and isfinite(snr) else None)
        if self.on_packet is not None:
            try:
                self.on_packet(packet)
            except Exception as error:
                LOGGER.warning("Could not record Meshtastic packet diagnostics (%s)", type(error).__name__)

    def receive(self, packet, interface):
        if interface is not self.interface:
            return
        local = getattr(interface.myInfo, "my_node_num", None)
        if local is None:
            # Until the radio says which node it is, its own texts can't be told apart. Keep the text's place in line.
            self.messages.put(_PendingText(packet))
        elif message := self._message_event(packet, interface, local):
            self.deliver(message)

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

    def _next_message(self):
        interface = self.interface
        local = getattr(interface.myInfo, "my_node_num", None)
        if local is None:
            return event("no_more_messages")
        while True:
            try:
                message = self.messages.get_nowait()
            except Empty:
                return event("no_more_messages")
            if isinstance(message, _PendingText):
                # Not saved on arrival, so the inbox read saves it.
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

    def write_lora_settings(self, region, preset, frequency_slot, clear_frequency_override, revision,
                            *, hop_limit=None, tx_enabled=None, tx_power=None):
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
        hop_limit = current.hop_limit if hop_limit is None else hop_limit
        tx_enabled = current.tx_enabled if tx_enabled is None else tx_enabled
        tx_power = current.tx_power if tx_power is None else tx_power
        if type(hop_limit) is not int or (hop_limit != current.hop_limit and not 0 <= hop_limit <= 7):
            raise ValueError("Enter a whole hop limit from 0 to 7.")
        if type(tx_enabled) is not bool:
            raise ValueError("Choose whether LoRa transmit is enabled.")
        if type(tx_power) is not int or (tx_power != current.tx_power and not 0 <= tx_power <= 36):
            raise ValueError("Enter a whole transmit power from 0 to 36 dBm, or 0 for automatic.")

        updated = config_pb2.Config.LoRaConfig()
        updated.CopyFrom(current)
        updated.region = region
        updated.channel_num = frequency_slot
        updated.hop_limit = hop_limit
        updated.tx_enabled = tx_enabled
        updated.tx_power = tx_power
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
            # Firmware newer than the installed library can report a region it doesn't name yet.
            region = LORA_REGIONS.values_by_number.get(lora.region)
            return event("self_info", name=user.get("longName"), short_name=user.get("shortName"), node_id=user.get("id"),
                         region=region.name if region else str(lora.region),
                         tx_power=lora.tx_power, hop_limit=lora.hop_limit)
        if action == "send_device_query":
            return event("device_info", model=user.get("hwModel"), ver=getattr(iface.metadata, "firmware_version", None),
                         max_channels=len(local.channels or ()), protocol="Meshtastic")
        if action == "get_bat":
            voltage = metrics.get("voltage")
            charge = metrics.get("batteryLevel")
            # The firmware reports a level above 100 while the radio runs on external power.
            powered = {"external_power": True} if isinstance(charge, int) and charge > 100 else {}
            return event("battery_info", level=round(voltage * 1000) if voltage else None,
                         reported_battery_percent=charge if isinstance(charge, int) and 0 <= charge <= 100 else None,
                         **powered)
        if action == "get_stats_core":
            return event("stats_core", uptime_secs=metrics.get("uptimeSeconds"), tx_air_utilization=metrics.get("airUtilTx"))
        if action == "get_stats_radio":
            rssi, snr = self._last_packet_signal
            return event("stats_radio", channel_utilization=metrics.get("channelUtilization"),
                         last_rssi=rssi, last_snr=snr)
        if action == "get_contacts":
            contacts = {}
            for key, entry in (iface.nodes or {}).items():
                if key == user.get("id"):
                    continue
                remote_user = entry.get("user", {})
                contacts[key] = {
                    "adv_name": remote_user.get("longName") or remote_user.get("shortName") or key,
                    "short_name": remote_user.get("shortName"),
                    "role": remote_user.get("role"),
                    "last_heard": entry.get("lastHeard"),
                }
            return {"event": "contacts", "data": contacts}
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
