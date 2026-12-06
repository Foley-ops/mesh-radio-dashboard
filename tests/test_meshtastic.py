# SPDX-License-Identifier: GPL-3.0-only
from base64 import urlsafe_b64encode
import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401
import meshtastic_radio
from meshtastic_radio import MeshtasticRadio, channel_key, received_hops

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
        interface, client = self.connected(meshtastic_radio.bluetooth_interface())
        self.assertTrue(self.finishes(interface.close), "close() deadlocked on the Bluetooth thread")
        self.assertIsNone(interface.client)
        self.assertFalse(client._eventThread.is_alive())

    def test_link_dropped_by_the_radio_is_closed_on_another_thread(self):
        interface, client = self.connected(meshtastic_radio.bluetooth_interface())

        async def radio_dropped():
            interface.close()

        client.async_run(radio_dropped()).result(5)
        self.assertTrue(self.finishes(client._eventThread.join))
        # The loop thread stops inside cleanup, just before the client is cleared. Wait for cleanup to finish.
        for thread in [t for t in threading.enumerate() if t.name == "BLEClose"]:
            thread.join(5)
        self.assertIsNone(interface.client)

    def test_failed_close_can_be_retried(self):
        interface, client = self.connected(meshtastic_radio.bluetooth_interface())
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
            meshtastic_radio.open_interface(Interface, address="x")
        self.assertEqual(closed, ["open"])

    def test_radio_not_advertising_gets_a_plain_message(self):
        error = Exception("No Meshtastic BLE peripheral found. Try --ble-scan to find it.")
        error.kind = "device_not_found"
        with mock.patch.object(meshtastic_radio, "open_interface", side_effect=error), \
                self.assertRaises(RuntimeError) as caught:
            MeshtasticRadio("ble", "A59352A5-5136-A15A-2293-D8FD6529DB2F")
        self.assertIn("isn't advertising", str(caught.exception))
        self.assertNotIn("--ble-scan", str(caught.exception))

    def test_dropped_link_reports_disconnected_at_once(self):
        interface, client = self.connected(meshtastic_radio.bluetooth_interface())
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
        interface, client = self.connected(meshtastic_radio.bluetooth_interface())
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
            meshtastic_radio.open_interface(meshtastic_radio.bluetooth_interface(),
                                            address="AA:BB:CC:DD:EE:FF", timeout=20)
        self.assertTrue(self.finishes(made["client"]._eventThread.join), "The half-built link stayed open")


class BluetoothGoodbyeTest(unittest.TestCase):
    """Closing says goodbye to the radio, except when the radio already dropped the link."""

    def connected(self):
        from bleak.exc import BleakError
        from meshtastic.ble_interface import BLEClient
        interface_class = meshtastic_radio.bluetooth_interface()
        interface = interface_class.__new__(interface_class)
        client = BLEClient()  # Starts the library's real event loop thread, without a radio.
        self.writes, self.link_up = [], True
        test = self

        class Link:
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
        cases = ((TimeoutError(), "didn't accept the Bluetooth connection"),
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


if __name__ == "__main__":
    unittest.main()
