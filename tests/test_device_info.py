"""Optional metadata must never interfere with the sensor connection."""

# ruff: noqa: ANN001, ANN201, ANN202, ASYNC110, D101, D102, D103, PT009, PT027, SLF001

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bleak.backends import BleakBackend
from bleaksport import DeviceInfo
from bleaksport.core import s
from bleaksport.device_info import UUID_BATTERY_LEVEL, DeviceInfoSession


def client_with(values, *, notify=False):
    chars = {uuid: SimpleNamespace(uuid=uuid, properties=["read"]) for uuid in values}
    if notify:
        chars[UUID_BATTERY_LEVEL].properties.append("notify")

    async def read(char):
        value = values[char.uuid]
        if isinstance(value, Exception):
            raise value
        return bytearray(value)

    return SimpleNamespace(
        services=SimpleNamespace(characteristics=dict(enumerate(chars.values()))),
        is_connected=True,
        read_gatt_char=AsyncMock(side_effect=read),
        start_notify=AsyncMock(),
        stop_notify=AsyncMock(),
    )


class DeviceInfoTests(unittest.IsolatedAsyncioTestCase):
    def session(self, client):
        updates = []
        session = DeviceInfoSession(
            "AA:BB",
            lambda addr, info: updates.append((addr, info)),
            asyncio.Lock(),
        )
        self.addCleanup(session.stop)
        session.start(client)
        return session, updates

    async def wait_for_battery(self, updates, expected):
        async with asyncio.timeout(1):
            while not updates or updates[-1][1].battery_percent != expected:
                await asyncio.sleep(0)

    async def test_reads_battery_and_static_metadata_on_existing_client(self):
        client = client_with(
            {
                UUID_BATTERY_LEVEL: b"\x51",
                s(0x2A29): b"Manufacturer\x00",
                s(0x2A24): b"Model",
                s(0x2A26): b"1.2.3",
            },
            notify=True,
        )
        session, updates = self.session(client)
        await session._task

        self.assertEqual(
            updates[-1],
            (
                "AA:BB",
                DeviceInfo(
                    battery_percent=81,
                    manufacturer="Manufacturer",
                    model="Model",
                    firmware="1.2.3",
                ),
            ),
        )
        self.assertTrue(client.is_connected)

    async def test_duplicate_uuid_does_not_hide_battery_or_other_metadata(self):
        manufacturer = s(0x2A29)
        client = client_with({UUID_BATTERY_LEVEL: b"\x51", manufacturer: b"Maker"}, notify=True)
        client.services.characteristics = {
            99: SimpleNamespace(uuid=UUID_BATTERY_LEVEL, properties=["write"]),
            **client.services.characteristics,
            100: SimpleNamespace(uuid=UUID_BATTERY_LEVEL, properties=["read"]),
            101: SimpleNamespace(uuid=manufacturer, properties=["read"]),
        }
        session, updates = self.session(client)
        await asyncio.wait_for(session._task, 1)
        self.assertEqual(updates[-1][1], DeviceInfo(battery_percent=81, manufacturer="Maker"))
        self.assertIs(client.start_notify.call_args.args[0], client.services.characteristics[0])

    async def test_absent_metadata_leaves_connection_untouched(self):
        client = client_with({})
        session, updates = self.session(client)
        await session._task
        self.assertEqual(updates, [])
        client.read_gatt_char.assert_not_called()
        client.start_notify.assert_not_called()
        self.assertTrue(client.is_connected)

    async def test_invalid_or_unreadable_battery_is_unknown(self):
        for value in (b"", b"\xff", b"\x32\x00", RuntimeError("not permitted")):
            with self.subTest(value=value):
                client = client_with({UUID_BATTERY_LEVEL: value}, notify=True)
                session, updates = self.session(client)
                async with asyncio.timeout(1):
                    while not client.read_gatt_char.await_count:
                        await asyncio.sleep(0)
                self.assertEqual(updates, [])
                self.assertTrue(client.is_connected)
                session.stop()

    async def test_zero_and_full_are_valid_battery_readings(self):
        for value in (0, 100):
            client = client_with({UUID_BATTERY_LEVEL: bytes([value])}, notify=True)
            session, updates = self.session(client)
            await session._task
            self.assertEqual(updates[-1][1].battery_percent, value)
            session.stop()

    async def test_notifications_update_battery_and_stop_rejects_queued_callbacks(self):
        client = client_with({UUID_BATTERY_LEVEL: b"\x51"}, notify=True)
        session, updates = self.session(client)
        await session._task
        callback = client.start_notify.call_args.args[1]
        callback(None, bytearray([20]))
        self.assertEqual(updates[-1][1].battery_percent, 20)
        session.stop()
        self.assertEqual(updates[-1][1], DeviceInfo())
        count = len(updates)
        callback(None, bytearray([80]))
        self.assertEqual(len(updates), count)
        client.stop_notify.assert_not_called()

    async def test_waiting_for_the_shared_lock_does_not_use_the_gatt_timeout(self):
        client = client_with({UUID_BATTERY_LEVEL: b"\x51"}, notify=True)
        gate = asyncio.Lock()
        updates = []
        session = DeviceInfoSession("AA:BB", lambda _addr, info: updates.append(info), gate)
        self.addCleanup(session.stop)
        with patch("bleaksport.device_info._GATT_TIMEOUT_S", 0.005):
            async with gate:
                session.start(client)
                await asyncio.sleep(0.02)
                self.assertEqual(updates, [])
            await asyncio.wait_for(session._task, 1)
        self.assertEqual(updates, [DeviceInfo(battery_percent=81)])

    async def test_initial_read_captures_changes_before_notifications_are_enabled(self):
        values = {UUID_BATTERY_LEVEL: b"\x51"}
        client = client_with(values, notify=True)

        def enable_notifications(*_args: object):
            values[UUID_BATTERY_LEVEL] = b"\x50"

        client.start_notify.side_effect = enable_notifications
        session, updates = self.session(client)
        await asyncio.wait_for(session._task, 1)
        self.assertEqual([info.battery_percent for _, info in updates], [80])

    async def test_notification_during_initial_read_takes_precedence(self):
        client = client_with({UUID_BATTERY_LEVEL: b"\x51"}, notify=True)

        def read_snapshot(char):
            client.start_notify.call_args.args[1](char, bytearray([80]))
            return bytearray([81])

        client.read_gatt_char.side_effect = read_snapshot
        session, updates = self.session(client)
        await asyncio.wait_for(session._task, 1)
        self.assertEqual([info.battery_percent for _, info in updates], [80])

    async def test_readable_bluez_battery_polls_without_duplicate_notifications(self):
        client = client_with({UUID_BATTERY_LEVEL: b"\x51"}, notify=True)
        client.backend_id = BleakBackend.BLUEZ_DBUS
        client.read_gatt_char.side_effect = [bytearray([81]), bytearray([80])]
        with patch("bleaksport.device_info._BATTERY_POLL_S", 0.001):
            session, updates = self.session(client)
            await self.wait_for_battery(updates, 80)
            session.stop()
        self.assertEqual([info.battery_percent for _, info in updates[:-1]], [81, 80])
        client.start_notify.assert_not_called()

    async def test_bluez_uses_notifications_when_advertised_battery_read_is_rejected(self):
        client = client_with({UUID_BATTERY_LEVEL: RuntimeError("NotPermitted")}, notify=True)
        client.backend_id = BleakBackend.BLUEZ_DBUS
        subscribed = asyncio.Event()
        client.start_notify.side_effect = lambda *_args: subscribed.set()
        _session, updates = self.session(client)
        await asyncio.wait_for(subscribed.wait(), 1)

        client.start_notify.assert_awaited_once()
        char, callback = client.start_notify.call_args.args
        callback(char, bytearray([80]))
        self.assertEqual([info.battery_percent for _, info in updates], [80])
        client.read_gatt_char.assert_awaited_once()

    async def test_silent_bluez_subscription_resumes_polling_after_a_timeout(self):
        client = client_with({UUID_BATTERY_LEVEL: b"\x51"}, notify=True)
        client.backend_id = BleakBackend.BLUEZ_DBUS
        calls = []

        def read(_char):
            calls.append("read")
            if len(calls) == 1:
                msg = "initial read timed out"
                raise TimeoutError(msg)
            return bytearray([81])

        client.read_gatt_char.side_effect = read
        client.start_notify.side_effect = lambda *_args: calls.append("subscribe")
        client.stop_notify.side_effect = lambda *_args: calls.append("unsubscribe")
        with patch("bleaksport.device_info._BATTERY_POLL_S", 0.001):
            session, updates = self.session(client)
            await self.wait_for_battery(updates, 81)
            char, callback = client.start_notify.call_args.args
            callback(char, bytearray([80]))
            self.assertEqual([info.battery_percent for _, info in updates], [81])
            session.stop()
        self.assertEqual(calls, ["read", "subscribe", "unsubscribe", "read"])

    async def test_bluez_restores_notifications_when_the_retry_read_fails(self):
        client = client_with({UUID_BATTERY_LEVEL: RuntimeError("NotPermitted")}, notify=True)
        client.backend_id = BleakBackend.BLUEZ_DBUS
        resubscribed = asyncio.Event()
        callbacks = []

        def subscribe(char, callback):
            callbacks.append((char, callback))
            if len(callbacks) == 2:  # noqa: PLR2004 - signal on the second subscription
                resubscribed.set()

        client.start_notify.side_effect = subscribe
        with patch("bleaksport.device_info._BATTERY_POLL_S", 0.001):
            session, updates = self.session(client)
            await asyncio.wait_for(resubscribed.wait(), 1)
            old_char, old_callback = callbacks[0]
            old_callback(old_char, bytearray([18]))
            self.assertEqual(updates, [])
            char, callback = callbacks[1]
            callback(char, bytearray([80]))
            await asyncio.wait_for(session._task, 1)
        self.assertEqual([info.battery_percent for _, info in updates], [80])
        client.stop_notify.assert_awaited_once()

    async def test_polling_refreshes_battery_when_notifications_fail(self):
        values = {UUID_BATTERY_LEVEL: b"\x51"}
        client = client_with(values, notify=True)
        client.start_notify.side_effect = RuntimeError("notifications unavailable")
        with patch("bleaksport.device_info._BATTERY_POLL_S", 0.001):
            session, updates = self.session(client)
            await self.wait_for_battery(updates, 81)
            values[UUID_BATTERY_LEVEL] = b"\x14"
            await self.wait_for_battery(updates, 20)
            session.stop()
        self.assertTrue(client.is_connected)

    async def test_polling_recovers_when_initial_read_fails_after_subscription(self):
        client = client_with({UUID_BATTERY_LEVEL: b"\x51"}, notify=True)
        client.read_gatt_char.side_effect = [RuntimeError("unavailable"), bytearray([81])]
        with patch("bleaksport.device_info._BATTERY_POLL_S", 0.001):
            session, updates = self.session(client)
            await asyncio.wait_for(session._task, 1)
        self.assertEqual(updates[-1][1].battery_percent, 81)
        client.start_notify.assert_awaited_once()

    async def test_failed_or_invalid_polls_keep_the_last_valid_battery_value(self):
        client = client_with({UUID_BATTERY_LEVEL: b"\x51"})
        client.read_gatt_char.side_effect = [
            bytearray([81]),
            RuntimeError("read failed"),
            bytearray(),
            bytearray([255]),
            bytearray([20]),
        ]
        with patch("bleaksport.device_info._BATTERY_POLL_S", 0.001):
            session, updates = self.session(client)
            await self.wait_for_battery(updates, 20)
            self.assertEqual([info.battery_percent for _, info in updates], [81, 20])
            session.stop()

    async def test_stop_cancels_an_in_progress_read_and_releases_lock(self):
        entered = asyncio.Event()

        async def blocked_read(_char):
            entered.set()
            await asyncio.Future()

        client = client_with({UUID_BATTERY_LEVEL: b"\x51"})
        client.read_gatt_char.side_effect = blocked_read
        session, updates = self.session(client)
        await asyncio.wait_for(entered.wait(), 1)
        task = session._task
        session.stop()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 1)
        self.assertFalse(session._ble_lock.locked())
        self.assertEqual(updates[-1][1], DeviceInfo())

    async def test_read_timeout_is_optional_and_callback_errors_are_isolated(self):
        read_finished = asyncio.Event()

        async def blocked_read(_char):
            try:
                await asyncio.Future()
            finally:
                read_finished.set()

        client = client_with({UUID_BATTERY_LEVEL: b"\x51"}, notify=True)
        client.read_gatt_char.side_effect = blocked_read
        callback = Mock(side_effect=RuntimeError("consumer failed"))
        session = DeviceInfoSession("AA:BB", callback, asyncio.Lock())
        with patch("bleaksport.device_info._GATT_TIMEOUT_S", 0.001):
            session.start(client)
            await asyncio.wait_for(read_finished.wait(), 1)
            session.stop()
        self.assertTrue(client.is_connected)
        self.assertFalse(session._ble_lock.locked())
