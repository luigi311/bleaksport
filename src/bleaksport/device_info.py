"""Optional device metadata collected on an existing BLE connection."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING

from bleak.backends import BleakBackend
from loguru import logger
from pydantic import BaseModel, ConfigDict, Field

from bleaksport.core import s

if TYPE_CHECKING:
    from bleak import BleakClient
    from bleak.backends.characteristic import BleakGATTCharacteristic
    from bleak.backends.service import BleakGATTServiceCollection

UUID_BATTERY_LEVEL = s(0x2A19)
_TEXT_FIELDS = {
    "manufacturer": s(0x2A29),
    "model": s(0x2A24),
    "firmware": s(0x2A26),
}
_GATT_TIMEOUT_S = 2.0
_BATTERY_POLL_S = 300.0
_MAX_BATTERY_PERCENT = 100


class DeviceInfo(BaseModel):
    """Best-effort metadata belonging to one physical device."""

    model_config = ConfigDict(frozen=True)

    battery_percent: int | None = Field(default=None, ge=0, le=100)
    manufacturer: str | None = None
    model: str | None = None
    firmware: str | None = None


DeviceInfoCallback = Callable[[str, DeviceInfo], None]


def _find_characteristic(
    services: BleakGATTServiceCollection,
    uuid: str,
    *properties: str,
) -> BleakGATTCharacteristic | None:
    # A device can expose multiple instances of the same UUID. Pass a specific
    # characteristic to Bleak so it can address that instance by handle.
    return next(
        (
            char for char in services.characteristics.values()
            if char.uuid == uuid and any(prop in char.properties for prop in properties)
        ),
        None,
    )


class DeviceInfoSession:
    """Read metadata and monitor battery without owning the BLE connection."""

    def __init__(
        self,
        address: str,
        on_update: DeviceInfoCallback,
        ble_lock: asyncio.Lock,
    ) -> None:
        self._address = address
        self._on_update = on_update
        self._ble_lock = ble_lock
        self._info = DeviceInfo()
        self._client: BleakClient | None = None
        self._notification_token: object | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self, client: BleakClient) -> None:
        """Start optional reads in the background after streaming is connected."""
        self._client = client
        self._task = asyncio.create_task(self._run(client))

    def stop(self) -> None:
        """Invalidate queued callbacks, cancel polling, and clear cached metadata."""
        client, self._client = self._client, None
        if client is None:
            return
        task, self._task = self._task, None
        self._notification_token = None
        if task is not None:
            task.cancel()
        self._publish(DeviceInfo())
        # The mux takes the same lock before disconnecting, which lets pending
        # I/O unwind. Bleak stops notifications on disconnect.

    def _publish(self, info: DeviceInfo) -> None:
        self._info = info
        try:
            self._on_update(self._address, info)
        except Exception as exc:
            logger.debug("Device info callback failed for {}: {}", self._address, exc)

    def _battery_update(self, data: bytearray) -> None:
        if (
            len(data) != 1
            or data[0] > _MAX_BATTERY_PERCENT
            or self._client is None
            or not self._client.is_connected
        ):
            return
        percent = data[0]
        if percent != self._info.battery_percent:
            self._publish(self._info.model_copy(update={"battery_percent": percent}))

    async def _read(self, client: BleakClient, char: BleakGATTCharacteristic) -> bytearray:
        try:
            async with self._ble_lock, asyncio.timeout(_GATT_TIMEOUT_S):
                if self._client is client and client.is_connected:
                    return await client.read_gatt_char(char)
        except Exception as exc:
            logger.debug("Optional device info read failed for {}: {}", self._address, exc)
        return bytearray()

    async def _read_battery(
        self,
        client: BleakClient,
        char: BleakGATTCharacteristic,
        *,
        notifying: bool,
    ) -> None:
        if notifying and self._info.battery_percent is not None:
            return
        data = await self._read(client, char)
        # A notification may have arrived after the read was sent.
        if not notifying or self._info.battery_percent is None:
            self._battery_update(data)

    async def _read_text_fields(self, client: BleakClient) -> None:
        services = client.services
        for field, uuid in _TEXT_FIELDS.items():
            char = _find_characteristic(services, uuid, "read")
            if char is None:
                continue
            data = await self._read(client, char)
            if self._client is not client or not client.is_connected:
                return
            value = data.decode("utf-8", errors="replace").strip("\x00 ")
            if value:
                self._publish(self._info.model_copy(update={field: value}))

    async def _subscribe_battery(self, client: BleakClient, char: BleakGATTCharacteristic) -> bool:
        if "notify" not in char.properties:
            return False

        token = object()

        def on_notification(_char: BleakGATTCharacteristic, data: bytearray) -> None:
            if self._notification_token is token:
                self._battery_update(data)

        try:
            async with self._ble_lock, asyncio.timeout(_GATT_TIMEOUT_S):
                if self._client is client and client.is_connected:
                    self._notification_token = token
                    await client.start_notify(char, on_notification)
                    return True
        except Exception as exc:
            logger.debug("Battery notifications unavailable for {}: {}", self._address, exc)
        self._notification_token = None
        return False

    async def _unsubscribe_battery(
        self,
        client: BleakClient,
        char: BleakGATTCharacteristic,
    ) -> bool:
        """Switch BlueZ back to polling only after the notification stream has stopped."""
        try:
            async with self._ble_lock, asyncio.timeout(_GATT_TIMEOUT_S):
                if (
                    self._client is client
                    and client.is_connected
                    and self._info.battery_percent is None
                ):
                    await client.stop_notify(char)
                    self._notification_token = None
                    return True
        except Exception as exc:
            logger.debug("Could not stop battery notifications for {}: {}", self._address, exc)
        return False

    async def _poll_battery(
        self,
        client: BleakClient,
        battery: BleakGATTCharacteristic,
        *,
        notifying: bool,
        bluez: bool,
    ) -> None:
        while self._client is client and client.is_connected:
            if notifying and self._info.battery_percent is not None:
                return
            await asyncio.sleep(_BATTERY_POLL_S)
            if self._client is not client or not client.is_connected or (
                notifying and self._info.battery_percent is not None
            ):
                return
            if bluez and notifying:
                # Some devices notify only on change. Retry the read after
                # giving a silent BlueZ subscription one polling interval.
                if not await self._unsubscribe_battery(client, battery):
                    continue
                notifying = False
            await self._read_battery(client, battery, notifying=notifying)
            if bluez and self._info.battery_percent is None:
                # Reading may still be unavailable. Restore the notification
                # path until the next retry or until a sensor reports a level.
                notifying = await self._subscribe_battery(client, battery)

    async def _run(self, client: BleakClient) -> None:
        try:
            services = client.services
            battery = _find_characteristic(services, UUID_BATTERY_LEVEL, "read", "notify")
            readable = battery is not None and "read" in battery.properties
            notifying = False
            # BlueZ StartNotify also forwards read responses as notifications.
            # Use one stream there. Try reading before falling back to notify.
            bluez = getattr(client, "backend_id", None) == BleakBackend.BLUEZ_DBUS
            if readable and bluez:
                await self._read_battery(client, battery, notifying=False)
            if battery is not None and (not bluez or self._info.battery_percent is None):
                notifying = await self._subscribe_battery(client, battery)
            if readable and not bluez:
                await self._read_battery(client, battery, notifying=notifying)
            await self._read_text_fields(client)

            if readable:
                await self._poll_battery(client, battery, notifying=notifying, bluez=bluez)
        except Exception as exc:
            logger.debug("Optional device info unavailable for {}: {}", self._address, exc)
