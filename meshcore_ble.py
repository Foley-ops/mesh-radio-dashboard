# SPDX-License-Identifier: GPL-3.0-only
"""Use a bounded Windows Bluetooth connection for the MeshCore SDK."""

import asyncio
import sys

from bleak import BleakClient
from bleak.backends.device import BLEDevice
from bleak.exc import BleakDeviceNotFoundError, BleakError
from meshcore import MeshCore
from meshcore.ble_cx import BLEConnection, UART_RX_CHAR_UUID, UART_SERVICE_UUID, UART_TX_CHAR_UUID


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
        raise ConnectionError("Windows could not find the MeshCore radio. "
                              "Check that it is powered on, in range, and paired.") from error
    except TimeoutError as error:
        raise ConnectionError("Bluetooth setup timed out for the MeshCore radio. "
                              "Check that it is powered on, in range, and available.") from error
    except (BleakError, OSError) as error:
        if isinstance(error, ConnectionError):
            raise
        raise ConnectionError("Windows could not open the MeshCore Bluetooth connection. "
                              "Check its pairing and whether another app is connected.") from error
    if reply is None or not radio.is_connected:
        await radio.disconnect()
        raise ConnectionError("The MeshCore radio did not answer after Bluetooth connected.")
    return radio
