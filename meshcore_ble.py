# SPDX-License-Identifier: GPL-3.0-only
"""Connect the MeshCore SDK to a radio over Bluetooth, with a time limit."""

import asyncio
import sys

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakBluetoothNotAvailableError, BleakDeviceNotFoundError, BleakError
from meshcore import MeshCore
from meshcore.ble_cx import BLEConnection, UART_RX_CHAR_UUID, UART_SERVICE_UUID, UART_TX_CHAR_UUID

from dashboard_platform import DISTRIBUTION


CONNECT_TIMEOUT = 20


class DashboardMeshCoreBLE(BLEConnection):
    DISCONNECT_TIMEOUT = 5

    def __init__(self, address):
        super().__init__(address=address)
        self._closing = None

    async def _open_client(self, target):
        self.client = BleakClient(target, disconnected_callback=self.handle_disconnect,
                                  timeout=10, winrt={"use_cached_services": False})
        await self.client.connect()

    async def connect(self):
        if sys.platform == "win32":
            # WinRT accepts a known address without first waiting for the radio
            # to advertise. A scan can still recover a device Windows forgot.
            try:
                await self._open_client(BLEDevice(self.address, None, None))
            except BleakDeviceNotFoundError:
                await self.disconnect()
                await self._open_client(self.address)
        else:
            # bleak on macOS and Linux needs a device it found itself, so it scans for the address first.
            await self._open_client(self.address)

        client = self.client
        if client is None:
            raise ConnectionError("The MeshCore radio disconnected during Bluetooth setup.")
        service = client.services.get_service(UART_SERVICE_UUID)
        rx_char = service.get_characteristic(UART_RX_CHAR_UUID) if service else None
        tx_char = service.get_characteristic(UART_TX_CHAR_UUID) if service else None
        if rx_char is None or tx_char is None:
            raise ConnectionError("Bluetooth connected, but the radio did not offer the MeshCore service. "
                                  "Check its pairing and firmware.")
        self.rx_char = rx_char
        await client.start_notify(tx_char, self.handle_rx)
        if self.client is not client or not client.is_connected:
            raise ConnectionError("The MeshCore radio disconnected during Bluetooth setup.")
        return self.address

    def _release_client(self, client):
        self.client = None
        self.rx_char = None
        self._closing = self._spawn_background(self._release_dropped_client(client))

    def handle_disconnect(self, client):
        if self.client is client:
            self._release_client(client)
            if self._disconnect_callback:
                self._spawn_background(self._disconnect_callback("ble_disconnect"))

    async def disconnect(self):
        if self.client is not None:
            self._release_client(self.client)
        if self._closing is not None:
            await asyncio.shield(self._closing)


async def connect_meshcore_ble(address):
    radio = MeshCore(DashboardMeshCoreBLE(address), default_timeout=4)
    try:
        async with asyncio.timeout(CONNECT_TIMEOUT):
            reply = await radio.connect()
    except BleakDeviceNotFoundError as error:
        raise ConnectionError("The MeshCore radio isn't advertising over Bluetooth. Check that it's on and in range, "
                              "and disconnect any other app or phone using it.") from error
    except TimeoutError as error:
        raise ConnectionError("Bluetooth setup timed out for the MeshCore radio. "
                              "Check that it is powered on, in range, and available.") from error
    except (BleakError, OSError) as error:
        if isinstance(error, ConnectionError):
            raise
        # These are about this computer, not the radio, so pairing advice would mislead.
        if isinstance(error, (BleakBluetoothNotAvailableError, PermissionError)):
            raise ConnectionError("Bluetooth on this computer is off or not allowed. Turn it on and allow Bluetooth "
                                  "access, then try again.") from error
        if DISTRIBUTION == "docker" and isinstance(error, FileNotFoundError):
            raise ConnectionError("This container has no Bluetooth. Add compose.bluetooth.yaml to use it.") from error
        raise ConnectionError("Could not open the Bluetooth connection to the MeshCore radio. "
                              "Check its pairing and that no other app or phone is connected to it.") from error
    if reply is None or not radio.is_connected:
        await radio.disconnect()
        raise ConnectionError("The MeshCore radio did not answer after Bluetooth connected.")
    return radio
