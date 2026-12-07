# SPDX-License-Identifier: GPL-3.0-only
from base64 import urlsafe_b64encode
import asyncio
import concurrent.futures
import gc
import io
import sys
import threading
import time
import unittest
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401
import meshtastic_radio
from meshtastic import publishingThread
from meshtastic.protobuf import config_pb2, localonly_pb2
from meshtastic_radio import MeshtasticRadio, channel_key, received_hops
from pubsub import pub

LOCAL = 0x1234


def radio(on_message=None):
    """A MeshtasticRadio wired to a fake interface, without opening a port."""
    device = MeshtasticRadio.__new__(MeshtasticRadio)
    device.messages = meshtastic_radio.Queue()
    device.on_message = on_message
    device.interface = SimpleNamespace(
        myInfo=SimpleNamespace(my_node_num=LOCAL),
        nodes={"!0000abcd": {"user": {"longName": "Hilltop"}}},
    )
    return device


def meshtastic_device(firmware):
    """A MeshtasticRadio on the given firmware that keeps the admin messages it sends instead of sending them."""
    sent = []
    device = MeshtasticRadio.__new__(MeshtasticRadio)
    device.interface = SimpleNamespace(
        metadata=SimpleNamespace(firmware_version=firmware),
        localNode=SimpleNamespace(_sendAdmin=lambda request, wantResponse=False: sent.append(request)),
    )
    return device, sent


def device_config(role="CLIENT", mode="ALL"):
    config = config_pb2.Config.DeviceConfig()
    config.role = config_pb2.Config.DeviceConfig.Role.Value(role)
    config.rebroadcast_mode = config_pb2.Config.DeviceConfig.RebroadcastMode.Value(mode)
    return config


class ConfirmingLink:
    """Writes like bleak's macOS backend: it keeps one write per characteristic waiting for the radio's confirmation,
    and a confirmation finishes whichever write waits on that characteristic then."""
    is_connected = True

    def __init__(self):
        self.waiting, self.written = {}, []

    async def write_gatt_char(self, uuid, data, response=True):
        loop = asyncio.get_running_loop()
        confirmed = self.waiting[uuid] = loop.create_future()
        loop.call_later(0.1, self.confirm, uuid)  # The radio confirms shortly after.
        try:
            await confirmed
            self.written.append(bytes(data))
        finally:
            del self.waiting[uuid]

    def confirm(self, uuid):
        confirmed = self.waiting.get(uuid)
        if confirmed is not None:
            confirmed.set_result(None)

    async def disconnect(self):
        self.is_connected = False


def text_packet(**fields):
    packet = {"from": 0xABCD, "fromId": "!0000abcd", "to": 0xFFFFFFFF, "channel": 1,
              "rxTime": 1700000000, "hopStart": 3, "hopLimit": 1, "decoded": {"text": "hello"}}
    packet.update(fields)
    return packet


class HopsTest(unittest.TestCase):
    def test_hops_are_start_minus_limit(self):
        self.assertEqual(received_hops({"hopStart": 3, "hopLimit": 1}), 2)

    def test_direct_packet_with_bitfield_counts_zero(self):
        self.assertEqual(received_hops({"hopStart": 0, "hopLimit": 0, "decoded": {"bitfield": 1}}), 0)

    def test_unknown_or_invalid_counts_are_none(self):
        for packet in ({}, {"hopStart": 2, "hopLimit": 3}, {"hopStart": 8, "hopLimit": 1},
                       {"hopStart": 3, "hopLimit": 1, "viaMqtt": True},
                       {"hopStart": 3, "hopLimit": 1, "transportMechanism": "TRANSPORT_MQTT"},
                       {"hopStart": "3", "hopLimit": 1}):
            with self.subTest(packet=packet):
                self.assertIsNone(received_hops(packet))


class ChannelKeyTest(unittest.TestCase):
    def test_accepted_keys(self):
        self.assertEqual(channel_key("AQ=="), b"\x01")
        self.assertEqual(channel_key("AQ"), b"\x01")
        self.assertEqual(len(channel_key("00" * 16)), 16)
        self.assertEqual(len(channel_key("ff" * 32)), 32)
        self.assertEqual(channel_key(urlsafe_b64encode(bytes(range(200, 232))).decode().rstrip("=")),
                         bytes(range(200, 232)))

    def test_rejected_keys(self):
        for value in (None, "", "AA==", "Cw==", "abc!", "00" * 15, "AAAA" * 3):
            with self.subTest(value=value), self.assertRaises(ValueError):
                channel_key(value)


class ReceiveTest(unittest.TestCase):
    def test_channel_text_is_saved_on_arrival(self):
        saved = []

        def save(message):
            saved.append(message)
            return {**message, "saved_message": {"id": "1"}}

        device = radio(save)
        device.receive(text_packet(), device.interface)
        self.assertEqual(saved[0]["event"], "channel_message")
        self.assertEqual(saved[0]["data"]["text"], "Hilltop: hello")
        self.assertEqual(saved[0]["data"]["hops"], 2)
        self.assertEqual(device.messages.get_nowait()["saved_message"], {"id": "1"})

    def test_direct_message_to_this_radio(self):
        device = radio()
        device.receive(text_packet(to=LOCAL), device.interface)
        message = device.messages.get_nowait()
        self.assertEqual(message["event"], "contact_message")
        self.assertEqual(message["data"]["pubkey_prefix"], "!0000abcd")

    def test_own_and_foreign_packets_are_ignored(self):
        device = radio()
        device.receive(text_packet(**{"from": LOCAL}), device.interface)
        device.receive(text_packet(), SimpleNamespace())
        device.receive(text_packet(to=0x9999), device.interface)
        self.assertTrue(device.messages.empty())

    def test_failed_save_keeps_the_message_queued(self):
        def broken(message):
            raise OSError("disk full")

        device = radio(broken)
        device.receive(text_packet(), device.interface)
        message = device.messages.get_nowait()
        self.assertNotIn("saved_message", message)
        self.assertEqual(message["data"]["text"], "Hilltop: hello")

    def test_queue_limit_only_skips_messages_already_saved(self):
        device = radio()
        for _ in range(meshtastic_radio.QUEUE_LIMIT):
            device.messages.put({"saved_message": {}})
        device.deliver({"event": "contact_message", "saved_message": {"id": "late"}})
        self.assertEqual(device.messages.qsize(), meshtastic_radio.QUEUE_LIMIT)
        device.deliver({"event": "contact_message", "data": {}})
        self.assertEqual(device.messages.qsize(), meshtastic_radio.QUEUE_LIMIT + 1)

    def test_get_msg_reads_the_queue(self):
        device = radio()
        device.interface.localNode = None
        device.interface.getMyNodeInfo = lambda: {}
        self.assertEqual(device.run("get_msg")["event"], "no_more_messages")


class BluetoothCloseTest(unittest.TestCase):
    """bleak calls BLEInterface's disconnect callback, close(), on the client's own event loop thread."""

    def setUp(self):
        patcher = mock.patch("meshtastic.mesh_interface.MeshInterface.close")
        patcher.start()
        self.addCleanup(patcher.stop)

    def connected(self, interface_class):
        from meshtastic.ble_interface import BLEClient
        interface = interface_class.__new__(interface_class)
        client = BLEClient()  # Starts the library's real event loop thread, without a radio.

        class Link:
            async def disconnect(self):
                # Like bleak: the dropped link is reported on the client's loop, which calls close().
                interface.close()

        client.bleak_client = Link()
        interface.client, interface._want_receive, interface._receiveThread = client, False, None
        interface.isConnected = threading.Event()
        return interface, client

    def finishes(self, action, seconds=5):
        thread = threading.Thread(target=action, daemon=True)
        thread.start()
        thread.join(seconds)
        return not thread.is_alive()

    def test_disconnect_does_not_deadlock(self):
        interface, client = self.connected(meshtastic_radio.DashboardBLEInterface)
        self.assertTrue(self.finishes(interface.close), "close() deadlocked on the Bluetooth thread")
        self.assertIsNone(interface.client)
        self.assertFalse(client._eventThread.is_alive())

    def test_link_dropped_by_the_radio_is_closed_on_another_thread(self):
        interface, client = self.connected(meshtastic_radio.DashboardBLEInterface)

        async def radio_dropped():
            interface.close()

        client.async_run(radio_dropped()).result(5)
        self.assertTrue(self.finishes(client._eventThread.join))
        # The loop thread stops inside cleanup, just before the client is cleared. Wait for cleanup to finish.
        for thread in [t for t in threading.enumerate() if t.name == "BLEClose"]:
            thread.join(5)
        self.assertIsNone(interface.client)

    def test_failed_close_can_be_retried(self):
        interface, client = self.connected(meshtastic_radio.DashboardBLEInterface)
        client.bleak_client.is_connected = True  # The system still holds the link.
        with mock.patch("meshtastic.ble_interface.BLEInterface.close", side_effect=OSError("link busy")):
            with self.assertRaises(OSError):
                interface.close()
        self.assertTrue(self.finishes(interface.close))
        self.assertIsNone(interface.client)

    def test_half_built_interface_is_closed(self):
        closed = []

        class Interface:
            def __init__(self, **options):
                self.link = "open"
                raise TimeoutError("Timed out waiting for the radio's settings")

            def close(self):
                closed.append(self.link)

        with self.assertRaises(TimeoutError):
            meshtastic_radio.open_interface(Interface, lambda interface: None, address="x")
        self.assertEqual(closed, ["open"])

    def test_half_built_interface_that_does_not_close_says_so(self):
        class Interface:
            def __init__(self, **options):
                raise TimeoutError("Timed out waiting for the radio's settings")

            def close(self):
                raise TimeoutError("Meshtastic Bluetooth operation timed out.")  # The system still holds the link.

        log = io.StringIO()
        with mock.patch("sys.stderr", log), self.assertRaises(TimeoutError) as caught:
            meshtastic_radio.open_interface(Interface, lambda interface: None, address="x")
        self.assertIn("settings", str(caught.exception), "The request reports why setup failed")
        self.assertEqual(log.getvalue(), "A Meshtastic radio did not finish disconnecting after a failed connection: "
                                         "Meshtastic Bluetooth operation timed out.\n")

    def test_radio_not_advertising_gets_a_plain_message(self):
        error = Exception("No Meshtastic BLE peripheral found. Try --ble-scan to find it.")
        error.kind = "device_not_found"
        with mock.patch.object(meshtastic_radio, "open_interface", side_effect=error), \
                self.assertRaises(RuntimeError) as caught:
            MeshtasticRadio("ble", "A59352A5-5136-A15A-2293-D8FD6529DB2F")
        self.assertIn("isn't advertising", str(caught.exception))
        self.assertNotIn("--ble-scan", str(caught.exception))

    def test_dropped_link_reports_disconnected_at_once(self):
        interface, client = self.connected(meshtastic_radio.DashboardBLEInterface)
        interface.isConnected.set()
        cleaning, release = threading.Event(), threading.Event()

        def slow_cleanup():
            cleaning.set()
            release.wait(5)

        with mock.patch("meshtastic.ble_interface.BLEInterface.close", side_effect=slow_cleanup):
            async def radio_dropped():
                interface.close()

            client.async_run(radio_dropped()).result(5)
            self.assertFalse(interface.isConnected.is_set(), "A dropped link must read as disconnected at once")
            self.assertTrue(cleaning.wait(5))
            release.set()
            for thread in [t for t in threading.enumerate() if t.name == "BLEClose"]:
                thread.join(5)
        client.close()

    def test_second_close_waits_for_the_first(self):
        interface, client = self.connected(meshtastic_radio.DashboardBLEInterface)
        cleaning, release = threading.Event(), threading.Event()
        calls = []

        def slow_cleanup():
            calls.append(1)
            cleaning.set()
            release.wait(5)

        with mock.patch("meshtastic.ble_interface.BLEInterface.close", side_effect=slow_cleanup):
            first = threading.Thread(target=interface.close, daemon=True)
            first.start()
            self.assertTrue(cleaning.wait(5))
            second = threading.Thread(target=interface.close, daemon=True)
            second.start()
            second.join(0.3)
            self.assertTrue(second.is_alive(), "A second close() returned before the link was released")
            release.set()
            first.join(5)
            second.join(5)
        self.assertFalse(second.is_alive())
        self.assertEqual(len(calls), 1)
        client.close()

    def test_half_built_bluetooth_interface_releases_the_link(self):
        from meshtastic.ble_interface import BLEClient
        made = {}

        def setup_fails_after_connecting(interface, **options):
            # Like BLEInterface: the link is up, then waiting for the radio's settings times out.
            client = made["client"] = BLEClient()

            class Link:
                async def disconnect(self):
                    interface.close()

            client.bleak_client = Link()
            interface.isConnected = threading.Event()
            interface.client, interface._want_receive, interface._receiveThread = client, False, None
            raise TimeoutError("Timed out waiting for the radio's settings")

        with mock.patch("meshtastic.ble_interface.BLEInterface.__init__", setup_fails_after_connecting), \
                self.assertRaises(TimeoutError):
            meshtastic_radio.open_interface(meshtastic_radio.DashboardBLEInterface, lambda interface: None,
                                            address="AA:BB:CC:DD:EE:FF", timeout=20)
        self.assertTrue(self.finishes(made["client"]._eventThread.join), "The half-built link stayed open")


class BluetoothGoodbyeTest(unittest.TestCase):
    """Closing says goodbye to the radio, except when the radio already dropped the link."""

    def connected(self):
        from bleak.exc import BleakError
        interface_class = meshtastic_radio.DashboardBLEInterface
        interface = interface_class.__new__(interface_class)
        # The client the dashboard connects with, whose writes wait their turn. Its event loop runs without a radio.
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        self.writes, self.link_up = [], True
        test = self

        class Link:
            @property
            def is_connected(self):
                return test.link_up

            async def write_gatt_char(self, uuid, data, response=True):
                if not test.link_up:
                    # What bleak raises on macOS once the link is gone and its services are cleared.
                    raise BleakError("Service Discovery has not been performed yet")
                test.writes.append(bytes(data))

            async def disconnect(self):
                interface.close()  # bleak reports our own disconnect too.

        client.bleak_client = Link()
        interface.client, interface._want_receive, interface._receiveThread = client, False, None
        interface.isConnected = threading.Event()
        interface.heartbeatTimer, interface.noProto, interface.queue = None, False, {}
        return interface, client

    def wait_for_cleanup(self):
        # Cleanup after a dropped link runs on a BLEClose thread, and the library's disconnect inside it starts another.
        for _ in range(2):
            for thread in [thread for thread in threading.enumerate() if thread.name == "BLEClose"]:
                thread.join(5)

    def test_disconnect_says_goodbye(self):
        from meshtastic.protobuf import mesh_pb2
        interface, _ = self.connected()
        interface.close()
        self.wait_for_cleanup()
        self.assertEqual(self.writes, [mesh_pb2.ToRadio(disconnect=True).SerializeToString()])
        self.assertIsNone(interface.client)

    def test_goodbye_waits_for_a_write_in_progress(self):
        from meshtastic.ble_interface import TORADIO_UUID
        from meshtastic.protobuf import mesh_pb2
        interface, client = self.connected()
        link = client.bleak_client = ConfirmingLink()
        errors = []

        def heartbeat():
            try:
                client.write_gatt_char(TORADIO_UUID, b"heartbeat", response=True)
            except Exception as error:
                errors.append(error)

        writing = threading.Thread(target=heartbeat, daemon=True)
        writing.start()
        deadline = time.monotonic() + 5
        while not link.waiting and time.monotonic() < deadline:
            time.sleep(0.01)  # The heartbeat waits for the radio's confirmation.
        interface.close()
        writing.join(5)
        self.assertEqual(errors, [], "The goodbye took the heartbeat's confirmation over")
        self.assertEqual(link.written, [b"heartbeat", mesh_pb2.ToRadio(disconnect=True).SerializeToString()])

    def closing_behind_a_heartbeat(self, confirmed_after):
        """Close while a heartbeat waits confirmed_after seconds for the radio's confirmation. The radio never
        confirms the goodbye. Return how long close() took."""
        from meshtastic.ble_interface import TORADIO_UUID
        interface, client = self.connected()
        writing = threading.Event()

        async def radio_confirms(uuid, data, response=True):
            if data == b"heartbeat":
                writing.set()
                await asyncio.sleep(confirmed_after)
            else:
                await asyncio.sleep(3600)  # Out of range: the goodbye is never confirmed.

        client.bleak_client.write_gatt_char = radio_confirms

        def heartbeat():
            try:
                client.write_gatt_char(TORADIO_UUID, b"heartbeat", response=True)
            except Exception:
                pass  # Closing ends a heartbeat that is still waiting.

        beating = threading.Thread(target=heartbeat, daemon=True)
        beating.start()
        self.assertTrue(writing.wait(5))
        started = time.monotonic()
        interface.close()
        took = time.monotonic() - started
        beating.join(5)
        self.wait_for_cleanup()
        self.assertIsNone(interface.client)
        return took

    def test_goodbye_behind_a_write_that_never_finishes_waits_only_the_cleanup_limit(self):
        # Ctrl+C gives radios a few seconds to disconnect, less than a write's own limit.
        with mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 0.3), \
                mock.patch.object(meshtastic_radio, "BLE_IO_TIMEOUT", 2):
            took = self.closing_behind_a_heartbeat(confirmed_after=3600)
        self.assertLess(took, 1.5, "The goodbye waited as long as a request may")

    def test_goodbye_that_waited_its_turn_gets_only_the_rest_of_its_limit(self):
        with mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 1):
            took = self.closing_behind_a_heartbeat(confirmed_after=0.9)
        self.assertLess(took, 1.5, "The goodbye got its whole time limit again after waiting its turn")

    def test_dropped_link_closes_without_a_goodbye_or_an_error(self):
        interface, client = self.connected()
        self.link_up = False

        async def radio_dropped():
            interface.close()  # bleak's disconnect callback, on the client's own thread

        with self.assertNoLogs("meshtastic", level="ERROR"):
            client.async_run(radio_dropped()).result(5)
            self.wait_for_cleanup()
        self.assertEqual(self.writes, [])
        self.assertIsNone(interface.client)

    def test_goodbye_that_fails_logs_no_error(self):
        from bleak.exc import BleakError
        interface, client = self.connected()

        async def link_drops_meanwhile(*args, **kwargs):
            raise BleakError("disconnected")

        client.bleak_client.write_gatt_char = link_drops_meanwhile
        with self.assertNoLogs("meshtastic", level="ERROR"):
            interface.close()
            self.wait_for_cleanup()
        self.assertIsNone(interface.client)


class BluetoothConnectTest(unittest.TestCase):
    """The radio is found and connected as the library does it, which is what works on macOS."""

    ADDRESS = "A59352A5-5136-A15A-2293-D8FD6529DB2F"

    def test_connect_uses_the_address_on_the_new_clients_own_loop(self):
        from bleak.backends.device import BLEDevice
        made = []

        class Bleak:
            """Stands in for bleak's BleakClient, without Bluetooth."""

            def __init__(self, target, **options):
                self.target, self.loops = target, []
                made.append(self)

            async def connect(self, **options):
                self.loops.append(asyncio.get_running_loop())

        async def scan(**options):
            return {}

        # On macOS a device found by a scan belongs to the scanning client's loop. Connecting with it from another
        # client fails, and the link it starts stays up with nothing to close it.
        found = BLEDevice(self.ADDRESS, "Meshtastic_1234", details=object())
        interface = meshtastic_radio.DashboardBLEInterface.__new__(meshtastic_radio.DashboardBLEInterface)
        interface._setup_deadline = time.monotonic() + 30
        with mock.patch("meshtastic.ble_interface.BLEInterface.scan", return_value=[found]), \
                mock.patch("meshtastic.ble_interface.BleakClient", Bleak), \
                mock.patch.object(meshtastic_radio.BleakScanner, "discover", scan):
            client = interface.connect(self.ADDRESS)
        self.addCleanup(client.close)
        self.assertIsInstance(client, meshtastic_radio.DashboardBLEClient)
        self.assertIs(interface.client, client)
        [bleak] = made
        self.assertNotIsInstance(bleak.target, BLEDevice, "Connect by address, not with another client's device")
        self.assertEqual(bleak.target, self.ADDRESS)
        self.assertEqual(bleak.loops, [client._eventLoop], "Connect on the new client's own loop")

    def test_radio_not_found_by_the_scan_gets_a_plain_message(self):
        interface = meshtastic_radio.DashboardBLEInterface.__new__(meshtastic_radio.DashboardBLEInterface)
        with mock.patch("meshtastic.ble_interface.BLEInterface.scan", return_value=[]), \
                self.assertRaises(interface.BLEError) as caught:
            interface.connect(self.ADDRESS)
        self.assertIn("isn't advertising", meshtastic_radio.connection_problem("ble", self.ADDRESS, caught.exception))

    def test_connecting_may_outlast_a_read_but_not_setup(self):
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=time.monotonic() + 1)
        self.addCleanup(client.close)
        waited = []

        class Bleak:
            async def connect(self, timeout=30, **options):
                async with asyncio.timeout(timeout):  # bleak's own time limit, which it applies to each step
                    await asyncio.sleep(30)  # bleak scans for the address first, which can take a while.

        client.bleak_client = Bleak()
        with mock.patch.object(meshtastic_radio, "BLE_IO_TIMEOUT", 0.1), \
                mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 0.1), self.assertRaises(TimeoutError):
            started = time.monotonic()
            try:
                client.connect()
            finally:
                waited.append(time.monotonic() - started)
        self.assertGreater(waited[0], 0.3, "Connecting has more time than a single read or write")
        self.assertLess(waited[0], 2, "Connecting ends with the setup deadline")

    def assert_setup_deadline_withdraws_the_request(self, bleak, calls):
        # Cancelled from outside, bleak's macOS backend doesn't withdraw its connection request. When the radio comes
        # back in range the system links it with nothing to close the link, and it stops advertising for every retry.
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=time.monotonic() + 1)
        self.addCleanup(client.close)
        client.bleak_client = bleak
        with mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 0.2), self.assertRaises(TimeoutError) as caught:
            client.connect()
        self.assertEqual(calls, ["connect", "withdraw the request"], "bleak's own time limit must end the connect")
        self.assertIn("didn't accept the Bluetooth connection",
                      meshtastic_radio.connection_problem("ble", self.ADDRESS, caught.exception))

    def test_setup_deadline_lets_bleak_withdraw_its_connection_request(self):
        calls = []

        class Bleak:
            """Ends like bleak: its own time limit withdraws the system's request, a cancel from outside doesn't."""

            async def connect(self, timeout=30, **options):  # 30 s is bleak's default.
                calls.append("connect")
                try:
                    async with asyncio.timeout(timeout):
                        await asyncio.sleep(3600)  # The radio never answers.
                except TimeoutError:
                    calls.append("withdraw the request")
                    raise

        self.assert_setup_deadline_withdraws_the_request(Bleak(), calls)

    def test_setup_deadline_leaves_bleak_time_to_scan_then_connect(self):
        calls = []

        class Bleak:
            """Spends its time limit twice, as bleak on macOS does: on its scan for the address, then connecting."""

            async def connect(self, timeout=30, **options):
                calls.append("connect")
                await asyncio.sleep(timeout * 0.9)  # The scan finds the radio late.
                try:
                    async with asyncio.timeout(timeout):
                        await asyncio.sleep(3600)  # The radio never answers.
                except TimeoutError:
                    calls.append("withdraw the request")
                    raise

        self.assert_setup_deadline_withdraws_the_request(Bleak(), calls)

    @unittest.skipUnless(sys.platform == "darwin", "bleak's CoreBluetooth backend runs on macOS")
    def test_setup_deadline_withdraws_the_corebluetooth_connection_request(self):
        from bleak.backends.corebluetooth.CentralManagerDelegate import CentralManagerDelegate
        calls = []
        radio = SimpleNamespace(identifier=lambda: "radio")

        class Central:
            """Stands in for the system's Bluetooth manager, so nothing reaches Bluetooth."""

            def connectPeripheral_options_(self, peripheral, options):
                calls.append("connect")  # The radio never answers.

            def cancelPeripheralConnection_(self, peripheral):
                calls.append("withdraw the request")
                manager.event_loop.call_soon(manager._disconnect_futures[peripheral.identifier()].set_result, None)

        manager = SimpleNamespace(central_manager=Central(), _disconnect_callbacks={}, _connect_futures={},
                                  _disconnect_futures={})

        class Bleak:
            async def connect(self, timeout=30, **options):
                # bleak's own macOS connect, called with the time limit the client was given.
                manager.event_loop = asyncio.get_running_loop()
                await CentralManagerDelegate.connect(manager, radio, lambda: None, timeout=timeout)

        self.assert_setup_deadline_withdraws_the_request(Bleak(), calls)


class BluetoothTimeLimitTest(unittest.TestCase):
    def test_operations_are_bounded(self):
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        self.addCleanup(client.close)
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            client.async_await(asyncio.sleep(30), timeout=0.2)
        self.assertLess(time.monotonic() - started, 2)

    def test_scan_after_connecting_is_not_cut_short(self):
        async def scan(timeout=5.0, **options):
            await asyncio.sleep(timeout + 0.1)  # Like bleak: the whole timeout, then the scanner stops.
            return {}

        client = meshtastic_radio.DashboardBLEClient(setup_deadline=time.monotonic() + 30)
        self.addCleanup(client.close)
        with mock.patch.object(meshtastic_radio.BleakScanner, "discover", scan):
            self.assertEqual(client.discover(timeout=0.3), {})

    def test_reader_never_waits_forever_on_a_stopped_loop(self):
        # Closing right as setup finishes can stop the client's loop while the receive thread waits for a read there.
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)

        class Link:
            async def read_gatt_char(self, *args, **kwargs):
                await asyncio.sleep(3600)  # Never answers: its loop stops first.

        client.bleak_client = Link()
        outcome = []

        def read():
            try:
                client.read_gatt_char("2c55e69e-4993-11ed-b878-0242ac120002")
            except Exception as error:
                outcome.append(error)

        with self.assertNoLogs("concurrent.futures", level="ERROR"):
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            time.sleep(0.1)
            client.close()
            reader.join(1)
        self.assertFalse(reader.is_alive(), "The reader still waits on the stopped loop")
        self.assertIsInstance(outcome[0], Exception)
        self.assertEqual(asyncio.all_tasks(client._eventLoop), set(), "Work left waiting logs an error once freed")

    def test_read_queued_as_the_loop_stops_ends_with_its_time_limit(self):
        # A read the receive thread asks for just as close() stops the loop is never started. Its time limit ends the
        # wait, and nothing asks the closed loop to cancel it, which would log an error.
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        busy = threading.Event()
        client._eventLoop.call_soon_threadsafe(busy.wait, 5)  # Hold the loop so the read queues behind it.

        class Link:
            async def read_gatt_char(self, *args, **kwargs):
                return b""

        client.bleak_client = Link()
        outcome = []

        def read():
            try:
                client.read_gatt_char("2c55e69e-4993-11ed-b878-0242ac120002")
            except Exception as error:
                outcome.append(error)

        with mock.patch.object(meshtastic_radio, "BLE_IO_TIMEOUT", 0.5), \
                self.assertNoLogs("concurrent.futures", level="ERROR"):
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            time.sleep(0.1)
            client._eventLoop.call_soon_threadsafe(client._eventLoop.stop)
            busy.set()
            client._eventThread.join(2)
            reader.join(2)
        self.assertFalse(reader.is_alive())
        self.assertIsInstance(outcome[0], TimeoutError)
        for task in asyncio.all_tasks(client._eventLoop):
            # The forced stop closed the loop before this read could start.
            task.get_coro().close()
            task._log_destroy_pending = False  # This test leaves it on the closed loop on purpose.

    def test_cleanup_after_the_setup_deadline_still_disconnects(self):
        interface = meshtastic_radio.DashboardBLEInterface.__new__(meshtastic_radio.DashboardBLEInterface)
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=time.monotonic() - 1)  # Setup ran out of time.
        disconnected = []

        class Link:
            is_connected = True

            async def disconnect(self):
                disconnected.append(True)

        client.bleak_client = Link()
        interface.client, interface._want_receive, interface._receiveThread = client, False, None
        interface.isConnected = threading.Event()
        interface.heartbeatTimer, interface.noProto, interface.queue = None, True, {}
        interface.close()
        self.assertEqual(disconnected, [True])
        self.assertIsNone(interface.client)
        self.assertFalse(client._eventThread.is_alive())

    def test_receive_thread_ending_reports_the_link_down_without_a_goodbye(self):
        interface = meshtastic_radio.DashboardBLEInterface.__new__(meshtastic_radio.DashboardBLEInterface)
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        writes = []

        class Link:
            is_connected = True

            async def write_gatt_char(self, *args, **kwargs):
                writes.append(args)

            async def disconnect(self):
                pass

        client.bleak_client = Link()
        interface.client, interface.isConnected = client, threading.Event()
        interface.isConnected.set()
        interface.heartbeatTimer, interface.noProto, interface.queue = None, False, {}
        interface._want_receive = True

        def receive_fails():
            raise OSError("read failed")

        with mock.patch("meshtastic.ble_interface.BLEInterface._receiveFromRadioImpl", side_effect=receive_fails):
            interface._receiveThread = threading.Thread(target=interface._receiveFromRadioImpl, name="BLEReceive",
                                                        daemon=True)
            interface._receiveThread.start()
            interface._receiveThread.join(2)
        self.assertFalse(interface.isConnected.is_set())
        for thread in [t for t in threading.enumerate() if t.name == "BLEClose"]:
            thread.join(5)
        self.assertIsNone(interface.client)
        self.assertEqual(writes, [], "No goodbye after the link stopped")

    def closing(self, link):
        interface = meshtastic_radio.DashboardBLEInterface.__new__(meshtastic_radio.DashboardBLEInterface)
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        client.bleak_client = link
        interface.client, interface._want_receive, interface._receiveThread = client, False, None
        interface.isConnected = threading.Event()
        interface.isConnected.set()
        interface.heartbeatTimer, interface.noProto, interface.queue = None, True, {}
        return interface, client

    @staticmethod
    def wait_for_cleanup():
        for thread in [thread for thread in threading.enumerate() if thread.name == "BLEClose"]:
            thread.join(5)

    def test_disconnect_that_outlasts_cleanup_still_releases_the_client(self):
        # BlueZ can take up to 10 s to confirm a disconnect. Once bleak stops waiting it reports the link down, so
        # nothing is left to wait for.
        class Link:
            is_connected = True

            async def disconnect(self):
                try:
                    await asyncio.sleep(10)  # The system is slow to confirm.
                finally:
                    self.is_connected = False  # Like bleak's BlueZ backend when its wait is cut short.

        interface, client = self.closing(Link())
        with mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 0.2):
            interface.close()
        self.assertIsNone(interface.client)
        self.assertFalse(client._eventThread.is_alive(), "The client's loop thread was left running")
        self.assertFalse(interface.isConnected.is_set())

    def test_slow_disconnect_after_a_drop_prints_no_traceback_and_finishes_when_reported(self):
        # The system still holds the link after bleak stops waiting, as macOS can. Its later report finishes the close.
        class Link:
            is_connected = True

            async def disconnect(self):
                if self.is_connected:
                    await asyncio.sleep(10)  # The system is slow to confirm.

        link = Link()
        interface, client = self.closing(link)

        async def dropped():
            interface.close()  # bleak's disconnect callback, on the client's own thread

        with mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 0.2), \
                mock.patch.object(threading, "excepthook") as unhandled:
            client.async_run(dropped()).result(5)
            self.wait_for_cleanup()
            unhandled.assert_not_called()
            self.assertIs(interface.client, client, "The link is still up, so keep the loop that will hear of it")
            link.is_connected = False
            client.async_run(dropped()).result(5)  # The system reports the disconnect.
            self.wait_for_cleanup()
            unhandled.assert_not_called()
        self.assertIsNone(interface.client)
        self.assertFalse(client._eventThread.is_alive())

    def test_write_that_runs_out_of_time_gets_a_plain_message(self):
        from meshtastic.protobuf import mesh_pb2
        interface = meshtastic_radio.DashboardBLEInterface.__new__(meshtastic_radio.DashboardBLEInterface)
        client = interface.client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        self.addCleanup(client.close)

        class Link:
            async def write_gatt_char(self, *args, **kwargs):
                await asyncio.sleep(3600)  # The radio never confirms the write.

        client.bleak_client = Link()
        with mock.patch.object(meshtastic_radio, "BLE_IO_TIMEOUT", 0.2), \
                self.assertRaises(interface.BLEError) as caught:
            interface._sendToRadioImpl(mesh_pb2.ToRadio(disconnect=True))
        self.assertNotIn("user group", str(caught.exception), "The library's hint is about Linux permissions")
        self.assertIn("Bluetooth range", str(caught.exception))


class BluetoothWriteTest(unittest.TestCase):
    """The library writes from more than one thread: requests, its heartbeat and the goodbye."""

    @staticmethod
    def wait_until(condition):
        deadline = time.monotonic() + 5
        while not condition() and time.monotonic() < deadline:
            time.sleep(0.01)

    def test_writes_from_two_threads_both_finish(self):
        from meshtastic.ble_interface import TORADIO_UUID
        client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        self.addCleanup(client.close)
        link = client.bleak_client = ConfirmingLink()
        errors = []

        def write(data):
            try:
                client.write_gatt_char(TORADIO_UUID, data, response=True)
            except Exception as error:
                errors.append(repr(error))  # Not the error itself: its traceback would keep the failed write alive.

        with mock.patch.object(meshtastic_radio, "BLE_IO_TIMEOUT", 1), self.assertNoLogs("asyncio", level="ERROR"):
            first = threading.Thread(target=write, args=(b"first",), daemon=True)
            first.start()
            self.wait_until(lambda: link.waiting)  # The first write waits for the radio's confirmation.
            second = threading.Thread(target=write, args=(b"second",), daemon=True)
            second.start()
            first.join(5)
            second.join(5)
            client.close()
            gc.collect()  # A write whose error nobody read logs "Task exception was never retrieved" once collected.
        self.assertEqual(errors, [])
        self.assertEqual(link.written, [b"first", b"second"])

    def test_write_that_waits_its_turn_too_long_gets_a_plain_message(self):
        from meshtastic.ble_interface import TORADIO_UUID
        from meshtastic.protobuf import mesh_pb2
        interface = meshtastic_radio.DashboardBLEInterface.__new__(meshtastic_radio.DashboardBLEInterface)
        client = interface.client = meshtastic_radio.DashboardBLEClient(setup_deadline=None)
        self.addCleanup(client.close)
        written = []

        class Link:
            async def write_gatt_char(self, uuid, data, response=True):
                written.append(bytes(data))
                await asyncio.sleep(1)  # The radio is slow to confirm.

        client.bleak_client = Link()
        first = threading.Thread(target=client.write_gatt_char, args=(TORADIO_UUID, b"first"),
                                 kwargs={"response": True, "timeout": 5}, daemon=True)
        first.start()
        self.wait_until(lambda: written)
        with mock.patch.object(meshtastic_radio, "BLE_IO_TIMEOUT", 0.2), \
                self.assertRaises(interface.BLEError) as caught:
            started = time.monotonic()
            interface._sendToRadioImpl(mesh_pb2.ToRadio(disconnect=True))
        waited = time.monotonic() - started
        first.join(5)
        self.assertEqual(written, [b"first"], "A write started while another waits for the radio's confirmation")
        self.assertLess(waited, 0.8, "A write waits for its turn only as long as its own time limit")
        self.assertIsInstance(caught.exception.__cause__, TimeoutError)
        self.assertEqual(str(caught.exception), meshtastic_radio.write_problem(TimeoutError()))

    def test_refused_write_suggests_pairing_where_the_system_must_pair_first(self):
        from bleak.exc import BleakError
        refused = BleakError("Could not write value to characteristic: Protocol Error 0x05: Insufficient Authentication")
        for platform, hint in (("linux", "pair the radio in the system's Bluetooth settings first"),
                               ("win32", "pair the radio in Windows Bluetooth settings first"), ("darwin", None)):
            with self.subTest(platform=platform), mock.patch.object(meshtastic_radio.sys, "platform", platform):
                problem = meshtastic_radio.write_problem(refused)
                if hint:
                    self.assertIn(hint, problem)
                else:
                    self.assertNotIn("pair", problem)


class BluetoothSetupTest(unittest.TestCase):
    """The library's own Bluetooth setup, from its scan to the radio's settings, against a fake bleak link."""

    ADDRESS = "A59352A5-5136-A15A-2293-D8FD6529DB2F"

    def setUp(self):
        from bleak.backends.device import BLEDevice
        from meshtastic.protobuf import mesh_pb2
        test = self
        self.link = None
        self.scan_after_connecting = self.subscribe = self.no_wait
        self.on_write = lambda link: None
        self.answer = lambda request: []  # What the radio sends back for each write. Its settings never come.

        class Link:
            """Stands in for bleak's BleakClient, without Bluetooth."""

            def __init__(self, address, disconnected_callback=None, **options):
                self.report_drop, self.is_connected, self.loop = disconnected_callback, False, None
                self.services = SimpleNamespace(get_characteristic=lambda uuid: object())
                self.unread, self.written = [], []  # What the radio has for the dashboard, and what it was sent.
                test.link = self

            async def connect(self, **options):
                self.loop = asyncio.get_running_loop()
                self.is_connected = True

            async def start_notify(self, *args, **kwargs):
                await test.subscribe()

            async def write_gatt_char(self, uuid, data, response=True):
                test.on_write(self)
                request = mesh_pb2.ToRadio.FromString(bytes(data))
                self.written.append(request)
                self.unread += test.answer(request)

            async def read_gatt_char(self, uuid):
                return self.unread.pop(0) if self.unread else b""

            async def disconnect(self):
                self.is_connected = False

            def drop(self):
                """The radio drops the link. bleak's macOS backend reports it from the system's thread, on the
                client's loop."""
                def dropped():
                    self.is_connected = False
                    self.report_drop(self)

                self.loop.call_soon_threadsafe(dropped)

        async def discover(**options):
            return await test.scan_after_connecting(**options)

        found = BLEDevice(self.ADDRESS, "Meshtastic_1234", details=object())
        for patcher in (mock.patch("meshtastic.ble_interface.BLEInterface.scan", return_value=[found]),
                        mock.patch("meshtastic.ble_interface.BleakClient", Link),
                        mock.patch.object(meshtastic_radio.BleakScanner, "discover", discover)):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    async def no_wait(*args, **kwargs):
        return {}

    @staticmethod
    def settings(request):
        """What a Meshtastic radio sends when the library asks for its settings."""
        from meshtastic.protobuf import channel_pb2, config_pb2, mesh_pb2
        if request.WhichOneof("payload_variant") != "want_config_id":
            return []
        frames = (mesh_pb2.FromRadio(my_info=mesh_pb2.MyNodeInfo(my_node_num=LOCAL)),
                  mesh_pb2.FromRadio(node_info=mesh_pb2.NodeInfo(num=LOCAL, user=mesh_pb2.User(id="!00001234"))),
                  mesh_pb2.FromRadio(config=config_pb2.Config(lora=config_pb2.Config.LoRaConfig(region=1))),
                  mesh_pb2.FromRadio(channel=channel_pb2.Channel(index=0, role=channel_pb2.Channel.Role.PRIMARY)),
                  mesh_pb2.FromRadio(config_complete_id=request.want_config_id))
        return [frame.SerializeToString() for frame in frames]

    def connect(self):
        """Connect as the dashboard does. Return the error setup ended with, and how long setup took."""
        started = time.monotonic()
        with self.assertRaises(Exception) as caught:
            MeshtasticRadio("ble", self.ADDRESS)
        took = time.monotonic() - started
        for thread in [t for t in threading.enumerate() if t.name == "BLEClose"]:
            thread.join(5)  # Cleanup after a dropped link.
        return caught.exception, took

    def test_link_dropped_during_the_scan_after_connecting_says_so(self):
        # On macOS a drop mostly reaches setup here: close() stops the client's loop and cancels the scan.
        async def scan(timeout=5.0, **options):
            threading.Timer(0.1, self.link.drop).start()
            await asyncio.sleep(timeout)
            return {}

        self.scan_after_connecting = scan
        error, took = self.connect()
        self.assertNotIsInstance(error, concurrent.futures.CancelledError, "The dashboard takes it for its own")
        self.assertEqual(str(error), meshtastic_radio.BLE_SETUP_DROPPED)
        self.assertLess(took, 4)

    def test_link_dropped_while_waiting_for_the_settings_ends_setup_at_once(self):
        def drop_after_the_settings_request(link):
            threading.Timer(0.1, link.drop).start()

        self.on_write = drop_after_the_settings_request
        with mock.patch.object(meshtastic_radio, "BLE_SETUP_TIMEOUT", 5):
            error, took = self.connect()
        self.assertEqual(str(error), meshtastic_radio.BLE_SETUP_DROPPED)
        self.assertLess(took, 2, "Setup waited out its deadline after the link dropped")

    def test_step_that_stalls_after_connecting_is_not_called_a_refused_connection(self):
        async def never_confirms():
            await asyncio.sleep(3600)

        self.subscribe = never_confirms
        with mock.patch.object(meshtastic_radio, "BLE_IO_TIMEOUT", 0.3):
            error, _ = self.connect()
        self.assertTrue(self.link.loop is not None, "The radio accepted the link")
        self.assertIn("connected over Bluetooth but stopped answering during setup", str(error))

    def test_radio_that_finished_setup_keeps_working_after_the_setup_deadline(self):
        from meshtastic.protobuf import mesh_pb2, portnums_pb2
        self.answer = self.settings
        radio = MeshtasticRadio("ble", self.ADDRESS)
        self.addCleanup(radio.close)
        text = mesh_pb2.FromRadio(packet=mesh_pb2.MeshPacket(
            **{"from": 0xABCD}, to=0xFFFFFFFF, id=7,
            decoded=mesh_pb2.Data(portnum=portnums_pb2.TEXT_MESSAGE_APP, payload=b"still here")))
        later = time.monotonic() + 2 * meshtastic_radio.BLE_SETUP_TIMEOUT
        with mock.patch.object(meshtastic_radio, "monotonic", lambda: later):  # Setup's deadline passed long ago.
            self.link.unread.append(text.SerializeToString())  # A text waits on the radio.
            sent = radio.run("send_chan_msg", msg="hello", chan=0)
            self.assertEqual(sent["event"], "command_ok")
            received = radio.messages.get(timeout=5)  # The library reads from the radio after each write.
        # The SDK's initial heartbeat can be written after the text.
        packets = [frame.packet for frame in self.link.written
                   if frame.HasField("packet") and frame.packet.id == sent["data"]["packet_id"]]
        self.assertEqual(len(packets), 1)
        self.assertEqual(packets[0].decoded.portnum, portnums_pb2.TEXT_MESSAGE_APP)
        self.assertEqual(packets[0].decoded.payload, b"hello")
        self.assertEqual(received["data"]["text"], "!0000abcd: still here")
        self.assertTrue(radio.is_connected)
        self.assertIsNone(radio.interface._setup_deadline,
                          "The library's own waits, such as before a send, would still end with the setup deadline")

    def test_settings_that_never_arrive_end_with_the_setup_deadline(self):
        # The library waits 60 s for them, so the request would time out first and not say why.
        with mock.patch.object(meshtastic_radio, "BLE_SETUP_TIMEOUT", 1), \
                mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 0.2):
            error, took = self.connect()
        self.assertIn("connected over Bluetooth but didn't send its settings", str(error))
        self.assertLess(took, 3, "Setup outlasted its deadline")

    def test_step_that_stalls_after_connecting_ends_with_the_setup_deadline(self):
        async def never_confirms():
            await asyncio.sleep(3600)

        self.subscribe = never_confirms
        with mock.patch.object(meshtastic_radio, "BLE_SETUP_TIMEOUT", 1), \
                mock.patch.object(meshtastic_radio, "BLE_CLEANUP_TIMEOUT", 0.2):
            error, took = self.connect()
        self.assertIn("stopped answering during setup", str(error))
        self.assertLess(took, 3, "The step had its own time limit, past the setup deadline")


class PacketSignalTest(unittest.TestCase):
    class Interface:
        def __init__(self, devPath, timeout):
            self.myInfo = SimpleNamespace(my_node_num=LOCAL)
            self.localNode = None
            self.nodes = {}

        def getMyNodeInfo(self):
            return {"deviceMetrics": {"channelUtilization": 12.5}, "snr": -9}

        def close(self):
            pass

    def open_radio(self, on_message=None):
        with mock.patch("meshtastic.serial_interface.SerialInterface", self.Interface):
            return MeshtasticRadio("usb", "/dev/ttyACM0", on_message)

    def report(self, device, topic="position", **fields):
        packet = {"from": 0xABCD, "rxRssi": -90, "rxSnr": -2.25, "transportMechanism": "TRANSPORT_LORA"}
        packet.update(fields)
        pub.sendMessage(f"meshtastic.receive.{topic}", packet=packet, interface=device.interface)

    def test_last_packet_signal_comes_from_all_local_lora_packets(self):
        saved = []
        device = self.open_radio(lambda message: saved.append(message) or message)
        self.addCleanup(device.close)
        self.assertIsNone(device.run("get_stats_radio")["data"].get("last_rssi"))

        self.report(device)
        self.assertEqual(device.run("get_stats_radio")["data"],
                         {"channel_utilization": 12.5, "last_rssi": -90, "last_snr": -2.25})

        self.report(device, "text", rxRssi=-84, rxSnr=None, to=LOCAL, decoded={"text": "hello"})
        self.assertEqual(device.run("get_stats_radio")["data"],
                         {"channel_utilization": 12.5, "last_rssi": -84, "last_snr": None})
        self.assertEqual([message["data"]["text"] for message in saved], ["hello"])

        self.report(device, rxRssi=9)
        self.assertEqual(device.run("get_stats_radio")["data"]["last_rssi"], 9)

    def test_non_lora_and_unmeasured_packets_leave_the_last_signal_in_place(self):
        device = self.open_radio()
        self.addCleanup(device.close)
        self.report(device)
        for fields in ({"from": LOCAL}, {"from": 0}, {"viaMqtt": True},
                       {"transportMechanism": "TRANSPORT_MQTT"}, {"transportMechanism": "TRANSPORT_API"},
                       {"rxRssi": 0}, {"rxRssi": None}, {"rxRssi": True}):
            with self.subTest(fields=fields):
                self.report(device, **({"rxRssi": -73} | fields))
                self.assertEqual(device.run("get_stats_radio")["data"].get("last_rssi"), -90)

    def test_signal_is_local_to_each_connection_and_stops_on_close(self):
        first = self.open_radio()
        second = self.open_radio()
        self.addCleanup(second.close)
        try:
            self.report(first)
            self.assertEqual(first.run("get_stats_radio")["data"].get("last_rssi"), -90)
            self.assertIsNone(second.run("get_stats_radio")["data"].get("last_rssi"))
        finally:
            first.close()

        self.report(first, rxRssi=-55)
        self.assertEqual(first.run("get_stats_radio")["data"].get("last_rssi"), -90)
        self.assertIsNone(second.run("get_stats_radio")["data"].get("last_rssi"))


class SetupTextsTest(unittest.TestCase):
    """Texts the library hands over while the radio connects or closes are saved too."""

    def test_texts_during_setup_are_saved_on_arrival(self):
        saved = []

        class Interface:
            def __init__(self, devPath, timeout):
                self.myInfo = SimpleNamespace(my_node_num=LOCAL)
                self.nodes = {}
                self.isConnected = threading.Event()
                self.isConnected.set()
                # The library publishes texts queued on the radio while it connects.
                pub.sendMessage("meshtastic.receive.text", interface=self,
                                packet={"from": 0xABCD, "fromId": "!0000abcd", "to": LOCAL, "decoded": {"text": "early"}})

            def close(self):
                pass

        with mock.patch("meshtastic.serial_interface.SerialInterface", Interface):
            device = MeshtasticRadio("usb", "/dev/ttyACM0", lambda m: saved.append(m) or m)
        self.assertEqual([m["data"]["text"] for m in saved], ["early"])
        device.close()

    def test_close_saves_texts_already_handed_to_the_publisher(self):
        saved = []

        class Interface:
            def __init__(self, devPath, timeout):
                self.myInfo = SimpleNamespace(my_node_num=LOCAL)
                self.nodes = {}
                self.isConnected = threading.Event()

            def close(self):
                gate = threading.Event()
                publishingThread.queueWork(gate.wait)  # The publisher is busy with earlier work.
                publishingThread.queueWork(lambda: pub.sendMessage(
                    "meshtastic.receive.text", interface=self,
                    packet={"from": 0xABCD, "fromId": "!0000abcd", "to": LOCAL, "decoded": {"text": "last"}}))
                threading.Timer(0.2, gate.set).start()

        with mock.patch("meshtastic.serial_interface.SerialInterface", Interface):
            device = MeshtasticRadio("usb", "/dev/ttyACM0", lambda m: saved.append(m) or m)
        device.close()
        self.assertEqual([m["data"]["text"] for m in saved], ["last"])

    def test_text_before_the_node_id_waits_in_line_unsaved(self):
        saved = []
        device = radio(lambda m: saved.append(m) or {**m, "saved_message": {}})
        device.interface.myInfo = None
        device.receive(text_packet(to=LOCAL), device.interface)
        device.interface.localNode, device.interface.getMyNodeInfo = None, lambda: {}
        self.assertEqual(device.run("get_msg")["event"], "no_more_messages", "Its sender can't be told apart yet")
        device.interface.myInfo = SimpleNamespace(my_node_num=LOCAL)
        message = device.run("get_msg")
        self.assertEqual(message["event"], "contact_message")
        self.assertNotIn("saved_message", message, "Reading it saves it")
        self.assertEqual(saved, [])


class ConnectionProblemTest(unittest.TestCase):
    """Timeouts while connecting say what to check instead of the library's own wording."""

    def failure(self, transport, address, error):
        with mock.patch.object(meshtastic_radio, "open_interface", side_effect=error), \
                self.assertRaises(Exception) as caught:
            MeshtasticRadio(transport, address)
        return caught.exception

    def test_port_without_a_meshtastic_radio_is_named(self):
        from meshtastic.mesh_interface import MeshInterface
        error = self.failure("usb", "/dev/cu.usbmodem1101",
                             MeshInterface.MeshInterfaceError("Timed out waiting for connection completion"))
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("No Meshtastic radio answered on /dev/cu.usbmodem1101", str(error))
        self.assertIn("MeshCore", str(error))

    def test_settings_that_stop_arriving_get_a_plain_message(self):
        from meshtastic.mesh_interface import MeshInterface
        for transport, address in (("usb", "COM4"), ("ble", "A59352A5-5136-A15A-2293-D8FD6529DB2F")):
            with self.subTest(transport=transport):
                error = self.failure(transport, address,
                                     MeshInterface.MeshInterfaceError("Timed out waiting for interface config"))
                self.assertIn("settings", str(error))
                self.assertNotIn("Timed out", str(error))

    def test_bluetooth_timeouts_get_plain_messages(self):
        from bleak.exc import BleakDeviceNotFoundError
        address = "A59352A5-5136-A15A-2293-D8FD6529DB2F"
        cases = ((meshtastic_radio.ConnectTimeout(), "didn't accept the Bluetooth connection"),
                 # A step after the radio accepted the link ran out of time.
                 (TimeoutError(), "connected over Bluetooth but stopped answering during setup"),
                 (BleakDeviceNotFoundError(address, f"Device with address {address} was not found"), "isn't advertising"))
        for raised, expected in cases:
            with self.subTest(raised=type(raised).__name__):
                self.assertIn(expected, str(self.failure("ble", address, raised)))

    def test_other_errors_keep_the_library_message(self):
        raised = OSError("[Errno 16] Resource busy: '/dev/cu.usbmodem1101'")
        self.assertIs(self.failure("usb", "/dev/cu.usbmodem1101", raised), raised)


class SetNameTest(unittest.TestCase):
    def test_blank_name_is_refused_before_the_library_sees_it(self):
        device = radio()
        device.interface.localNode = mock.Mock()
        device.interface.getMyNodeInfo = lambda: {}
        with self.assertRaises(ValueError):
            device.run("set_name", name="   ")
        device.interface.localNode.setOwner.assert_not_called()

    def test_name_is_sent_without_surrounding_spaces(self):
        device = radio()
        device.interface.localNode = mock.Mock()
        device.interface.getMyNodeInfo = lambda: {}
        self.assertEqual(device.run("set_name", name="  Hilltop  ")["event"], "command_ok")
        device.interface.localNode.setOwner.assert_called_once_with(long_name="Hilltop")


class ContactsTest(unittest.TestCase):
    def test_contacts_include_reported_roles_and_exclude_the_local_node(self):
        device = radio()
        device.interface.localNode = mock.Mock()
        device.interface.getMyNodeInfo = lambda: {"user": {"id": "!00000001"}}
        device.interface.nodes = {
            "!00000001": {"user": {"longName": "Local radio"}},
            "!00000002": {
                "user": {"longName": "Hilltop", "shortName": "HILL", "role": "ROUTER"},
                "lastHeard": 1700000000,
            },
            "!00000003": {"user": {"shortName": "TRK"}},
            "!00000004": {},
        }

        self.assertEqual(device.run("get_contacts"), {"event": "contacts", "data": {
            "!00000002": {"adv_name": "Hilltop", "short_name": "HILL", "role": "ROUTER", "last_heard": 1700000000},
            "!00000003": {"adv_name": "TRK", "short_name": "TRK", "role": None, "last_heard": None},
            "!00000004": {"adv_name": "!00000004", "short_name": None, "role": None, "last_heard": None},
        }})


class LoRaSettingsTest(unittest.TestCase):
    def setUp(self):
        self.device, self.sent = meshtastic_device("2.7.26")
        self.current = config_pb2.Config.LoRaConfig(
            region=config_pb2.Config.LoRaConfig.US, use_preset=True,
            hop_limit=3, tx_enabled=True, tx_power=30, ignore_mqtt=True,
        )
        self.device.read_lora_settings = lambda: self.current
        self.args = {"region": self.current.region, "preset": self.current.modem_preset,
                     "frequency_slot": self.current.channel_num, "clear_frequency_override": False,
                     "revision": meshtastic_radio.lora_config_view(self.current)["revision"]}

    def test_save_sends_zero_and_false_and_preserves_other_fields(self):
        settings = dict(self.args, frequency_slot=12, hop_limit=0, tx_enabled=False, tx_power=0)
        result, changed = self.device.write_lora_settings(**settings)
        self.assertTrue(changed)
        self.assertEqual(len(self.sent), 1)
        written = self.sent[0].set_config.lora
        self.assertEqual((written.channel_num, written.hop_limit, written.tx_enabled, written.tx_power), (12, 0, False, 0))
        self.assertTrue(written.ignore_mqtt)
        self.assertTrue(written.use_preset)
        self.assertEqual(result, meshtastic_radio.lora_config_view(written))
        self.assertEqual(self.current.tx_power, 30)

    def test_legacy_write_keeps_hops_and_transmit_settings(self):
        result, changed = self.device.write_lora_settings(**dict(self.args, frequency_slot=12))
        self.assertTrue(changed)
        self.assertEqual(len(self.sent), 1)
        for field in ("hop_limit", "tx_enabled", "tx_power"):
            self.assertEqual(result["settings"][field], getattr(self.current, field))

    def test_invalid_fields_and_stale_read_do_not_send_any_config(self):
        for field, value in (("hop_limit", -1), ("hop_limit", 8), ("hop_limit", True), ("tx_enabled", 1),
                             ("tx_power", -1), ("tx_power", 37), ("tx_power", "20"), ("revision", "stale")):
            with self.subTest(field=field, value=value):
                with self.assertRaises(ValueError):
                    self.device.write_lora_settings(**dict(self.args, **{field: value}))
        self.assertEqual(self.sent, [])


class DeviceSettingsTest(unittest.TestCase):
    """Role and rebroadcast choices follow the firmware, so the radio never gets one it rejects or rewrites."""

    def test_roles_offered_follow_the_firmware(self):
        cases = {"2.3.14": ({"ROUTER_CLIENT", "REPEATER"}, {"ROUTER_LATE", "CLIENT_BASE"}),
                 "2.5.18": ({"REPEATER", "ROUTER_LATE"}, {"ROUTER_CLIENT", "CLIENT_BASE"}),
                 "2.7.11": ({"ROUTER_LATE", "CLIENT_BASE"}, {"ROUTER_CLIENT", "REPEATER"})}
        for firmware, (offered, withheld) in cases.items():
            with self.subTest(firmware=firmware):
                roles = set(meshtastic_device(firmware)[0].device_config_view(device_config())["options"]["roles"])
                self.assertLessEqual(offered, roles)
                self.assertFalse(withheld & roles)
        modes = meshtastic_device("2.5.7")[0].device_config_view(device_config())["options"]["rebroadcast_modes"]
        self.assertNotIn("CORE_PORTNUMS_ONLY", modes)

    def test_save_is_refused_without_sending_when_the_rules_are_broken(self):
        for role, mode, error in [("CLIENT", "ALL_SKIP_DECODING", "requires a different"),
                                  ("CLIENT", "NONE", "requires a different"),
                                  ("ROUTER", "ALL", "applies CORE_PORTNUMS_ONLY"),
                                  ("REPEATER", "ALL", "available on this firmware")]:
            with self.subTest(role=role, mode=mode):
                device, sent = meshtastic_device("2.7.15")
                current = device_config()
                revision = device.device_config_view(current)["revision"]
                with self.assertRaisesRegex(ValueError, error):
                    device.write_device_settings(current, role, mode, revision)
                self.assertEqual(sent, [])

    def test_allowed_change_is_sent_once_with_the_other_device_settings_kept(self):
        device, sent = meshtastic_device("2.7.15")
        current = device_config()
        current.button_gpio = 12
        revision = device.device_config_view(current)["revision"]
        self.assertTrue(device.write_device_settings(current, "ROUTER", "CORE_PORTNUMS_ONLY", revision))
        self.assertEqual(len(sent), 1)
        saved = sent[0].set_config.device
        self.assertEqual((saved.role, saved.rebroadcast_mode, saved.button_gpio),
                         (device_config("ROUTER", "CORE_PORTNUMS_ONLY").role,
                          device_config("ROUTER", "CORE_PORTNUMS_ONLY").rebroadcast_mode, 12))


class AppStartTest(unittest.TestCase):
    def test_region_newer_than_the_library_is_reported_by_number(self):
        # Firmware newer than the installed library can use a region the library doesn't name yet.
        device = radio()
        device.interface.getMyNodeInfo = lambda: {"user": {"longName": "Hilltop", "shortName": "HT"}}
        config = localonly_pb2.LocalConfig()
        device.interface.localNode = SimpleNamespace(localConfig=config)
        config.lora.region = 250
        self.assertEqual(device.run("send_appstart")["data"]["region"], "250")
        config.lora.region = config_pb2.Config.LoRaConfig.RegionCode.Value("EU_868")
        self.assertEqual(device.run("send_appstart")["data"]["region"], "EU_868")


class BatteryTest(unittest.TestCase):
    def battery(self, metrics):
        device = radio()
        device.interface.localNode = mock.Mock()
        device.interface.getMyNodeInfo = lambda: {"deviceMetrics": metrics}
        return device.run("get_bat")

    def test_level_above_100_means_external_power(self):
        # The firmware reports a level above 100 while the radio runs on external power.
        self.assertEqual(self.battery({"batteryLevel": 101, "voltage": 4.98}), {
            "event": "battery_info",
            "data": {"level": 4980, "reported_battery_percent": None, "external_power": True}})

    def test_battery_power_is_reported_as_before(self):
        self.assertEqual(self.battery({"batteryLevel": 87, "voltage": 3.95}), {
            "event": "battery_info", "data": {"level": 3950, "reported_battery_percent": 87}})
        # 100 is a full battery, not external power.
        self.assertEqual(self.battery({"batteryLevel": 100, "voltage": 4.2}), {
            "event": "battery_info", "data": {"level": 4200, "reported_battery_percent": 100}})


if __name__ == "__main__":
    unittest.main()
