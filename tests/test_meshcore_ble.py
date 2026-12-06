# SPDX-License-Identifier: GPL-3.0-only
"""MeshCore over Bluetooth, with fake bleak clients instead of a radio."""
import asyncio
import unittest
from unittest import mock

import support  # noqa: F401
import meshcore_ble
from bleak.backends.device import BLEDevice
from bleak.exc import BleakDeviceNotFoundError, BleakError

ADDRESS = "A59352A5-5136-A15A-2293-D8FD6529DB2F"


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


if __name__ == "__main__":
    unittest.main()
