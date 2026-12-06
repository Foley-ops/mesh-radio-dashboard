# SPDX-License-Identifier: GPL-3.0-only
"""MeshCore over Bluetooth, with fake bleak clients instead of a radio."""
import asyncio
import unittest
from types import SimpleNamespace
from unittest import mock

import support  # noqa: F401
import meshcore_ble
from bleak.backends.device import BLEDevice
from bleak.exc import BleakDeviceNotFoundError, BleakError
from meshcore import MeshCore
from meshcore.commands import CommandHandler

ADDRESS = "A59352A5-5136-A15A-2293-D8FD6529DB2F"


class Link:
    """Stands in for bleak's BleakClient: the radio links and offers the MeshCore service, but never answers."""

    def __init__(self, target=ADDRESS, disconnected_callback=None, **options):
        self.is_connected = False
        characteristic = object()
        service = SimpleNamespace(get_characteristic=lambda uuid: characteristic)
        self.services = SimpleNamespace(get_service=lambda uuid: service)

    async def connect(self):
        self.is_connected = True

    async def start_notify(self, characteristic, handler):
        pass

    async def write_gatt_char(self, characteristic, data, response=True):
        pass

    async def disconnect(self):
        await asyncio.sleep(0.1)  # The system takes a moment to let go of the link.
        self.is_connected = False


class MeshCoreBluetoothTest(unittest.TestCase):
    def attempt(self, platform, failure):
        """Connect on one platform with every connection failing. Return what was connected to, and the message."""
        targets = []

        async def open_client(connection, target):
            targets.append(target)
            raise failure

        with mock.patch.object(meshcore_ble.sys, "platform", platform), \
                mock.patch.object(meshcore_ble.DashboardMeshCoreBLE, "_open_client", open_client), \
                self.assertRaises(ConnectionError) as caught:
            asyncio.run(meshcore_ble.connect_meshcore_ble(ADDRESS))
        return targets, str(caught.exception)

    def test_macos_and_linux_connect_by_address(self):
        # bleak finds the radio by its address there. A device object made from the address alone fails.
        for platform in ("darwin", "linux"):
            with self.subTest(platform=platform):
                targets, _ = self.attempt(platform, BleakDeviceNotFoundError(ADDRESS))
                self.assertEqual(targets, [ADDRESS])

    def test_windows_tries_the_known_address_first(self):
        targets, _ = self.attempt("win32", BleakDeviceNotFoundError(ADDRESS))
        self.assertIsInstance(targets[0], BLEDevice)
        self.assertEqual(targets[1:], [ADDRESS])

    def test_messages_name_no_operating_system(self):
        for platform in ("darwin", "linux", "win32"):
            for failure in (BleakError("busy"), OSError("off"), BleakDeviceNotFoundError(ADDRESS)):
                with self.subTest(platform=platform, failure=type(failure).__name__):
                    message = self.attempt(platform, failure)[1]
                    self.assertNotIn("Windows", message)
                    self.assertIn("MeshCore radio", message)

    def test_bluetooth_off_or_not_allowed_says_so_instead_of_pairing(self):
        from bleak.exc import BleakBluetoothNotAvailableError, BleakBluetoothNotAvailableReason
        failures = (BleakBluetoothNotAvailableError("Bluetooth device is turned off",
                                                    BleakBluetoothNotAvailableReason.POWERED_OFF),
                    BleakBluetoothNotAvailableError("Bluetooth access is denied",
                                                    BleakBluetoothNotAvailableReason.DENIED_BY_USER),
                    PermissionError(13, "Permission denied"))
        for platform in ("darwin", "linux", "win32"):
            for failure in failures:
                with self.subTest(platform=platform, failure=failure):
                    message = self.attempt(platform, failure)[1]
                    self.assertIn("Bluetooth on this computer is off or not allowed", message)
                    self.assertNotIn("pairing", message)

    def test_docker_without_bluetooth_names_the_add_on(self):
        with mock.patch.object(meshcore_ble, "DISTRIBUTION", "docker"):
            message = self.attempt("linux", FileNotFoundError(2, "No such file or directory"))[1]
        self.assertIn("compose.bluetooth.yaml", message)
        # A system without Bluetooth fails the same way outside a container, where the add-on means nothing.
        with mock.patch.object(meshcore_ble, "DISTRIBUTION", ""):
            message = self.attempt("linux", FileNotFoundError(2, "No such file or directory"))[1]
        self.assertNotIn("compose.bluetooth.yaml", message)
        self.assertNotIn("container", message)
        self.assertIn("MeshCore radio", message)

    def test_timeout_releases_the_link(self):
        released = []

        async def hangs(connection, target):
            connection.client = mock.Mock(is_connected=True)
            await asyncio.sleep(30)

        async def disconnect(connection):
            released.append(True)

        with mock.patch.object(meshcore_ble, "CONNECT_TIMEOUT", 0.2), \
                mock.patch.object(meshcore_ble.DashboardMeshCoreBLE, "_open_client", hangs), \
                mock.patch.object(meshcore_ble.DashboardMeshCoreBLE, "disconnect", disconnect), \
                self.assertRaises(ConnectionError) as caught:
            asyncio.run(meshcore_ble.connect_meshcore_ble(ADDRESS))
        self.assertTrue(released, "A Bluetooth setup that ran out of time left the link open")
        self.assertIn("timed out", str(caught.exception))

    def test_radio_that_does_not_answer_after_connecting_is_released(self):
        # The SDK leaves the link up when the radio doesn't answer its first command. Left up, the radio stops
        # advertising, and every later connection fails until it restarts.
        links = []
        ask = CommandHandler.send_appstart

        def link(*args, **options):
            links.append(Link(*args, **options))
            return links[-1]

        async def ask_briefly(commands, timeout=None):
            return await ask(commands, timeout=0.2)  # The SDK waits 2 s for the answer that never comes.

        with mock.patch.object(meshcore_ble, "BleakClient", link), \
                mock.patch.object(CommandHandler, "send_appstart", ask_briefly), \
                self.assertRaises(ConnectionError) as caught:
            asyncio.run(meshcore_ble.connect_meshcore_ble(ADDRESS))
        self.assertIn("did not answer", str(caught.exception))
        self.assertFalse(links[-1].is_connected, "The link was left up with nothing to close it")

    def test_disconnect_returns_once_the_link_is_released(self):
        # The next connection to this address, as either firmware, scans for the radio. It doesn't advertise until
        # the system lets go of the link.
        link = Link()
        link.is_connected = True
        connection = meshcore_ble.DashboardMeshCoreBLE(ADDRESS)
        connection.client = link

        async def disconnect():
            await MeshCore(connection).disconnect()
            return link.is_connected

        self.assertFalse(asyncio.run(disconnect()), "Disconnect returned while the link was still up")


if __name__ == "__main__":
    unittest.main()
