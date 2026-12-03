# ruff: noqa: ANN001, ANN002, ANN003, ANN201, ANN202, ANN204, ARG002, D101, D102, I001, PT009, PT027, SIM117, SLF001

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bleak import BleakError
from bleak.exc import BleakDBusError
from dbus_fast import DBusError, Message, MessageType
from pyftms import ResultCode

from bleaksport import linux_bluez
from bleaksport.device_info import DeviceInfo, UUID_BATTERY_LEVEL
from bleaksport.heart_rate import HeartRateMux
from bleaksport.mux_base import MuxBase
from bleaksport.trainer import TrainerMux


class _FakeBus:
    def __init__(
        self,
        *,
        fail_connect=False,
        fail_call=False,
        error_reply=False,
        fail_disconnect=False,
    ):
        self.fail_connect = fail_connect
        self.fail_call = fail_call
        self.error_reply = error_reply
        self.fail_disconnect = fail_disconnect
        self.disconnect_called = False
        self.wait_called = False
        self.messages = []

    async def connect(self):
        if self.fail_connect:
            msg = "connect failed"
            raise RuntimeError(msg)
        return self

    async def call(self, _message):
        self.messages.append(_message)
        if self.fail_call:
            msg = "method call failed"
            raise RuntimeError(msg)
        if self.error_reply:
            return Message(
                message_type=MessageType.ERROR,
                reply_serial=_message.serial or 1,
                error_name="org.bluez.Error.Failed",
                signature="s",
                body=["BlueZ rejected disconnect"],
            )
        return Message(
            message_type=MessageType.METHOD_RETURN,
            reply_serial=_message.serial or 1,
        )

    def disconnect(self):
        self.disconnect_called = True
        if self.fail_disconnect:
            msg = "disconnect cleanup failed"
            raise RuntimeError(msg)

    async def wait_for_disconnect(self):
        self.wait_called = True


class BlueZDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_bus_is_closed_after_success(self):
        bus = _FakeBus()
        with (
            patch.object(linux_bluez, "_is_linux", return_value=True),
            patch.object(linux_bluez, "MessageBus", return_value=bus),
        ):
            await linux_bluez.bluez_disconnect("AA:BB:CC:DD:EE:FF")

        self.assertTrue(bus.disconnect_called)
        self.assertTrue(bus.wait_called)
        self.assertEqual(bus.messages[0].path, "/org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF")

    async def test_bus_is_closed_when_connect_fails(self):
        bus = _FakeBus(fail_connect=True)
        with (
            patch.object(linux_bluez, "_is_linux", return_value=True),
            patch.object(linux_bluez, "MessageBus", return_value=bus),
            self.assertRaises(RuntimeError),
        ):
            await linux_bluez.bluez_disconnect("AA:BB:CC:DD:EE:FF")

        self.assertTrue(bus.disconnect_called)
        self.assertTrue(bus.wait_called)

    async def test_bus_is_closed_when_method_call_fails(self):
        bus = _FakeBus(fail_call=True)
        with (
            patch.object(linux_bluez, "_is_linux", return_value=True),
            patch.object(linux_bluez, "MessageBus", return_value=bus),
            self.assertRaises(RuntimeError),
        ):
            await linux_bluez.bluez_disconnect("AA:BB:CC:DD:EE:FF")

        self.assertTrue(bus.disconnect_called)
        self.assertTrue(bus.wait_called)

    async def test_bluez_error_reply_raises_dbus_error_and_closes_bus(self):
        bus = _FakeBus(error_reply=True)
        with (
            patch.object(linux_bluez, "_is_linux", return_value=True),
            patch.object(linux_bluez, "MessageBus", return_value=bus),
            self.assertRaises(DBusError),
        ):
            await linux_bluez.bluez_disconnect("AA:BB:CC:DD:EE:FF")

        self.assertTrue(bus.disconnect_called)
        self.assertTrue(bus.wait_called)

    async def test_disconnect_cleanup_error_does_not_replace_original_error(self):
        bus = _FakeBus(fail_call=True, fail_disconnect=True)
        with (
            patch.object(linux_bluez, "_is_linux", return_value=True),
            patch.object(linux_bluez, "MessageBus", return_value=bus),
            self.assertRaisesRegex(RuntimeError, "method call failed"),
        ):
            await linux_bluez.bluez_disconnect("AA:BB:CC:DD:EE:FF")

        self.assertTrue(bus.disconnect_called)
        self.assertTrue(bus.wait_called)


class _FakeBleakClient:
    def __init__(self, *, connect_error=None, disconnect_error=False, address="AA:BB"):
        self.address = address
        self.connect_error = connect_error
        self.is_connected = False
        self.disconnect_error = disconnect_error
        self.disconnect_calls = 0
        self.services = None

    async def connect(self):
        if self.connect_error:
            raise self.connect_error
        self.is_connected = True

    async def disconnect(self):
        self.disconnect_calls += 1
        if self.disconnect_error:
            msg = "disconnect failed"
            raise RuntimeError(msg)
        self.is_connected = False


class _LifecycleMux(MuxBase):
    def __init__(self, *, start_error=None, attempt_pairing=False):
        self.statuses = []
        self.status_event = asyncio.Event()

        def on_status(message):
            self.statuses.append(message)
            self.status_event.set()

        super().__init__(
            roles_to_addrs={"sensor": "AA:BB"},
            on_status=on_status,
            reconnect_backoff_s=0,
        )
        self._pair_before_connect = attempt_pairing
        self.start_error = start_error
        self.session_stopped = False

    async def _make_session(self, client):
        return object()

    async def _start_session(self, session, client):
        self._stop_evt.set()
        client.is_connected = False
        if self.start_error:
            raise self.start_error

    async def _stop_session(self, session, client):
        self.session_stopped = True


class MuxLifecycleTests(unittest.IsolatedAsyncioTestCase):
    _SESSIONS_BEFORE_RESTART = 2
    _FULL_BATTERY_PERCENT = 100

    async def test_device_metadata_uses_streaming_client_and_cleans_up_on_cancellation(self):
        client = _FakeBleakClient()
        char = SimpleNamespace(uuid=UUID_BATTERY_LEVEL, properties=["read", "notify"])
        client.services = SimpleNamespace(characteristics={1: char})
        client.read_gatt_char = AsyncMock(return_value=bytearray([100]))
        client.start_notify = AsyncMock()
        client.stop_notify = AsyncMock()
        mux = _LifecycleMux()
        mux._start_session = AsyncMock()
        seen = asyncio.Event()
        updates = []

        def on_info(address, info):
            updates.append((address, info))
            if info.battery_percent == self._FULL_BATTERY_PERCENT:
                seen.set()

        mux._on_device_info = on_info
        with patch("bleaksport.mux_base.BleakClient", return_value=client) as make_client:
            task = asyncio.create_task(mux._run_device("AA:BB", {"sensor"}))
            await asyncio.wait_for(seen.wait(), 1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        make_client.assert_called_once()
        self.assertIn(("AA:BB", DeviceInfo(battery_percent=100)), updates)
        self.assertEqual(updates[-1], ("AA:BB", DeviceInfo()))
        self.assertTrue(mux.session_stopped)
        self.assertEqual(client.disconnect_calls, 1)
        client.stop_notify.assert_not_called()

    async def test_pairing_failures_continue_with_hr_samples_and_clean_up(self):
        for error in (
            BleakDBusError("org.bluez.Error.AuthenticationFailed", ["Authentication failed"]),
            BleakDBusError("org.bluez.Error.AuthenticationRejected", ["Pairing rejected"]),
            BleakDBusError("org.bluez.Error.AuthenticationCanceled", ["Pairing canceled"]),
            BleakDBusError("org.bluez.Error.AuthenticationTimeout", ["Pairing timed out"]),
            BleakDBusError("org.bluez.Error.NotSupported", ["Pairing not supported"]),
            BleakError("Pairing failed: PairingResultStatus.FAILED"),
            NotImplementedError("Pairing is unavailable"),
            TimeoutError("Pairing timed out"),
        ):
            with self.subTest(error=str(error)):
                paired = _FakeBleakClient(connect_error=error)
                unpaired = _FakeBleakClient()
                samples = []
                statuses = []
                mux = HeartRateMux(
                    addr="AA:BB",
                    on_sample=samples.append,
                    on_status=statuses.append,
                )

                async def start_notify(_uuid, callback, target=mux):
                    for bpm in (97, 98, 99):
                        await callback(None, bytearray([0, bpm]))
                    target._stop_evt.set()

                unpaired.start_notify = AsyncMock(side_effect=start_notify)
                unpaired.stop_notify = AsyncMock()

                def make_client(_addr, *, pair, first=paired, second=unpaired, **_kwargs):
                    if pair:
                        return first
                    self.assertEqual(first.disconnect_calls, 1)
                    return second

                with (
                    patch("bleaksport.mux_base.BleakClient", side_effect=make_client) as factory,
                    patch("bleaksport.mux_base.logger.warning") as warning,
                ):
                    await asyncio.wait_for(mux._run_device("AA:BB", {"hr"}), timeout=1)
                    await asyncio.sleep(0)

                self.assertEqual(
                    [call.kwargs["pair"] for call in factory.call_args_list],
                    [True, False],
                )
                self.assertEqual([sample.heart_rate_bpm for sample in samples], [97, 98, 99])
                self.assertEqual(statuses, [])
                self.assertEqual(paired.disconnect_calls, 1)
                self.assertEqual(unpaired.disconnect_calls, 1)
                unpaired.stop_notify.assert_awaited_once()
                self.assertIn(str(error), warning.call_args.args[0])
                self.assertEqual(mux._clients, {})
                self.assertEqual(mux._sessions, {})

    async def test_pairing_timeout_retries_unpaired(self):
        paired = _FakeBleakClient()
        paired.connect = AsyncMock(side_effect=asyncio.Event().wait)
        unpaired = _FakeBleakClient()
        mux = _LifecycleMux(attempt_pairing=True)

        with (
            patch("bleaksport.mux_base.PAIRING_TIMEOUT_S", 0.01),
            patch("bleaksport.mux_base.BleakClient", side_effect=[paired, unpaired]) as factory,
        ):
            await asyncio.wait_for(mux._run_device("AA:BB", {"sensor"}), timeout=1)

        self.assertEqual([call.kwargs["pair"] for call in factory.call_args_list], [True, False])
        self.assertEqual(paired.disconnect_calls, 1)
        self.assertEqual(unpaired.disconnect_calls, 1)
        self.assertTrue(mux.session_stopped)
        self.assertEqual(mux.statuses, [])

    async def test_stopping_during_pairing_does_not_retry_unpaired(self):
        connecting = asyncio.Event()

        async def connect():
            connecting.set()
            await asyncio.Event().wait()

        client = _FakeBleakClient()
        client.connect = AsyncMock(side_effect=connect)
        mux = _LifecycleMux(attempt_pairing=True)

        with patch("bleaksport.mux_base.BleakClient", return_value=client) as factory:
            task = asyncio.create_task(mux.start())
            await asyncio.wait_for(connecting.wait(), timeout=1)
            await asyncio.wait_for(mux.stop(), timeout=1)
            await task

        self.assertEqual(factory.call_count, 1)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertEqual(mux.statuses, [])

    async def test_failed_unpaired_connection_reports_error(self):
        paired = _FakeBleakClient(connect_error=BleakError("Pairing refused"))
        unpaired = _FakeBleakClient(connect_error=BleakError("Connection refused"))
        mux = _LifecycleMux(attempt_pairing=True)

        def stop_on_error(message):
            mux.statuses.append(message)
            mux._stop_evt.set()

        mux._on_status = stop_on_error
        with patch("bleaksport.mux_base.BleakClient", side_effect=[paired, unpaired]) as factory:
            await asyncio.wait_for(mux._run_device("AA:BB", {"sensor"}), timeout=1)

        self.assertEqual([call.kwargs["pair"] for call in factory.call_args_list], [True, False])
        self.assertEqual(mux.statuses, ["Bleak error @ AA:BB: BleakError: Connection refused"])
        self.assertEqual(paired.disconnect_calls, 1)
        self.assertEqual(unpaired.disconnect_calls, 1)

    async def test_reconnects_remember_pairing_failure_until_restart(self):
        for pairing_error in (None, BleakError("Pairing unsupported")):
            with self.subTest(pairing_error=pairing_error):
                clients = [_FakeBleakClient(), _FakeBleakClient()]
                if pairing_error:
                    clients.insert(0, _FakeBleakClient(connect_error=pairing_error))
                mux = _LifecycleMux(attempt_pairing=True)
                sessions = []

                async def start_session(_session, client, target=mux, started=sessions):
                    started.append(client)
                    client.is_connected = False
                    if len(started) >= self._SESSIONS_BEFORE_RESTART:
                        target._stop_evt.set()

                mux._start_session = start_session
                with patch("bleaksport.mux_base.BleakClient", side_effect=clients) as factory:
                    await asyncio.wait_for(mux._run_device("AA:BB", {"sensor"}), timeout=1)
                    mux._stop_evt.clear()
                    restarted = _FakeBleakClient()
                    factory.side_effect = [restarted]
                    await asyncio.wait_for(mux._run_device("AA:BB", {"sensor"}), timeout=1)

                expected_pairs = [True, False, False, True] if pairing_error else [True, True, True]
                self.assertEqual(
                    [call.kwargs["pair"] for call in factory.call_args_list],
                    expected_pairs,
                )
                self.assertTrue(
                    all(client.disconnect_calls == 1 for client in [*clients, restarted]),
                )
                self.assertEqual(mux.statuses, [])

    async def test_notification_failure_does_not_retry_unpaired(self):
        error = BleakDBusError("org.bluez.Error.NotSupported", ["Notifications not supported"])
        client = _FakeBleakClient()
        mux = _LifecycleMux(attempt_pairing=True, start_error=error)

        with patch("bleaksport.mux_base.BleakClient", return_value=client) as factory:
            await mux._run_device("AA:BB", {"sensor"})

        self.assertEqual(factory.call_count, 1)
        self.assertTrue(factory.call_args.kwargs["pair"])
        self.assertTrue(mux.session_stopped)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertIn(str(error), mux.statuses[0])

    async def test_reconnects_use_updated_address_and_keep_configured_identity(self):
        configured_addr = "AA:BB"
        device_path = "/org/bluez/hci1/dev_AA_BB"
        for resolved_addr in (configured_addr, "CC:DD"):
            for pairing_error in (None, BleakError("Service discovery failed after pairing")):
                with self.subTest(resolved_addr=resolved_addr, pairing_error=pairing_error):
                    first = _FakeBleakClient(disconnect_error=True)
                    second = _FakeBleakClient(address=resolved_addr, disconnect_error=True)
                    first._backend = SimpleNamespace(_device_path=device_path)
                    second._backend = SimpleNamespace(_device_path=device_path)
                    mux = _LifecycleMux(attempt_pairing=True)
                    mux._on_link = Mock()

                    async def connect(target=first, address=resolved_addr, error=pairing_error):
                        target.address = address
                        if error:
                            raise error
                        target.is_connected = True

                    async def start_session(session, client, target=mux, last=second):
                        self.assertEqual(target._clients, {configured_addr: client})
                        self.assertEqual(target._sessions, {configured_addr: session})
                        client.is_connected = False
                        if client is last:
                            target._stop_evt.set()

                    first.connect = AsyncMock(side_effect=connect)
                    mux._start_session = start_session
                    buses = [_FakeBus(), _FakeBus()]
                    with (
                        patch(
                            "bleaksport.mux_base.BleakClient",
                            side_effect=[first, second],
                        ) as factory,
                        patch.object(linux_bluez, "_is_linux", return_value=True),
                        patch.object(linux_bluez, "MessageBus", side_effect=buses),
                    ):
                        await asyncio.wait_for(
                            mux._run_device(configured_addr, {"sensor"}),
                            timeout=1,
                        )

                    self.assertEqual(
                        [call.args[0] for call in factory.call_args_list],
                        [configured_addr, resolved_addr],
                    )
                    self.assertEqual(
                        [call.kwargs["pair"] for call in factory.call_args_list],
                        [True, pairing_error is None],
                    )
                    self.assertEqual(
                        {call.args[0] for call in mux._on_link.call_args_list},
                        {configured_addr},
                    )
                    messages = [message for bus in buses for message in bus.messages]
                    self.assertEqual(
                        [message.path for message in messages],
                        [device_path] * len(buses),
                    )
                    for message in messages:
                        self.assertEqual(message.destination, "org.bluez")
                        self.assertEqual(message.interface, "org.bluez.Device1")
                        self.assertEqual(message.member, "Disconnect")
                    self.assertTrue(all(bus.disconnect_called and bus.wait_called for bus in buses))
                    self.assertEqual(first.disconnect_calls, 1)
                    self.assertEqual(second.disconnect_calls, 1)
                    self.assertEqual(mux._clients, {})
                    self.assertEqual(mux._sessions, {})
                    self.assertEqual(mux.statuses, [])

    async def test_heart_rate_attempts_pairing_before_notifications(self):
        client = _FakeBleakClient()
        mux = HeartRateMux(addr="AA:BB")
        client.start_notify = AsyncMock(side_effect=lambda *_args: mux._stop_evt.set())
        client.stop_notify = AsyncMock()

        with patch("bleaksport.mux_base.BleakClient", return_value=client) as factory:
            await mux._run_device("AA:BB", {"hr"})

        self.assertTrue(factory.call_args.kwargs["pair"])
        client.start_notify.assert_awaited_once()
        client.stop_notify.assert_awaited_once()
        self.assertEqual(client.disconnect_calls, 1)

    async def test_other_muxes_keep_pairing_optional(self):
        client = _FakeBleakClient()
        mux = _LifecycleMux()

        with patch("bleaksport.mux_base.BleakClient", return_value=client) as factory:
            await mux._run_device("AA:BB", {"sensor"})

        self.assertFalse(factory.call_args.kwargs["pair"])

    async def test_non_inprogress_bleak_error_reports_device_context(self):
        client = _FakeBleakClient(connect_error=BleakError("connection rejected"))
        mux = _LifecycleMux()

        with patch("bleaksport.mux_base.BleakClient", return_value=client):
            task = asyncio.create_task(mux._run_device("AA:BB", {"sensor"}))
            await asyncio.wait_for(mux.status_event.wait(), timeout=1)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        self.assertEqual(
            mux.statuses,
            ["Bleak error @ AA:BB: BleakError: connection rejected"],
        )

    async def test_partial_session_setup_still_disconnects_client(self):
        client = _FakeBleakClient()
        mux = _LifecycleMux(start_error=RuntimeError("session setup failed"))
        fallback = AsyncMock()

        with (
            patch("bleaksport.mux_base.BleakClient", return_value=client),
            patch("bleaksport.mux_base.bluez_disconnect", fallback),
        ):
            await mux._run_device("AA:BB", {"sensor"})

        self.assertTrue(mux.session_stopped)
        self.assertEqual(client.disconnect_calls, 1)
        self.assertEqual(mux._clients, {})
        self.assertEqual(mux._sessions, {})
        fallback.assert_not_awaited()

    async def test_failed_bleak_disconnect_uses_bluez_fallback(self):
        client = _FakeBleakClient(disconnect_error=True)
        mux = _LifecycleMux()
        fallback = AsyncMock()

        with (
            patch("bleaksport.mux_base.BleakClient", return_value=client),
            patch("bleaksport.mux_base.bluez_disconnect", fallback),
        ):
            await mux._run_device("AA:BB", {"sensor"})

        fallback.assert_awaited_once_with("AA:BB", device_path=None)


class _TrainerBleakClient:
    def __init__(self):
        self.disconnect_calls = 0

    async def disconnect(self):
        self.disconnect_calls += 1


class _FakeMachine:
    def __init__(self, *, connect_error=None, supported_settings=None):
        self.connect_error = connect_error
        self._cli = _TrainerBleakClient()
        self.disconnect_calls = 0
        self.disconnect_callback = None
        self.machine_type = object()
        self.supported_properties = []
        self.supported_settings = supported_settings or []
        self.supported_ranges = {}
        self.target_resistance = None

    def set_disconnect_callback(self, callback):
        self.disconnect_callback = callback

    async def connect(self):
        if self.connect_error:
            raise self.connect_error

    async def disconnect(self):
        self.disconnect_calls += 1

    async def start_resume(self):
        return ResultCode.SUCCESS

    async def set_target_resistance(self, level):
        self.target_resistance = level
        return ResultCode.SUCCESS


class _Device:
    address = "AA:BB"


class TrainerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_target_heart_rate_support_tracks_active_connection(self):
        machine = _FakeMachine(supported_settings=["target_heart_rate"])
        mux = TrainerMux(addr=_Device(), machine_type=object())

        self.assertFalse(mux.supports_target_heart_rate)
        with patch("bleaksport.trainer.get_client", return_value=machine):
            await mux._connect_and_stream()

        self.assertTrue(mux.supports_target_heart_rate)
        machine.disconnect_callback(machine)
        self.assertFalse(mux.supports_target_heart_rate)
        await mux._disconnect()

    async def test_partial_machine_setup_remains_owned_for_cleanup(self):
        machine = _FakeMachine(connect_error=RuntimeError("feature read failed"))
        mux = TrainerMux(addr=_Device(), machine_type=object())

        with patch("bleaksport.trainer.get_client", return_value=machine):
            with self.assertRaises(RuntimeError):
                await mux._connect_and_stream()

        self.assertIs(mux._machine, machine)
        self.assertTrue(await mux._disconnect())
        self.assertEqual(machine.disconnect_calls, 1)
        self.assertEqual(machine._cli.disconnect_calls, 1)

    async def test_machine_disconnect_callback_clears_link_state(self):
        machine = _FakeMachine()
        mux = TrainerMux(addr=_Device(), machine_type=object())

        with patch("bleaksport.trainer.get_client", return_value=machine):
            await mux._connect_and_stream()

        self.assertTrue(mux.is_connected)
        machine.disconnect_callback(machine)
        self.assertFalse(mux.is_connected)
        await mux._disconnect()

    async def test_stale_machine_notifications_are_ignored_after_disconnect(self):
        machine_a = _FakeMachine()
        machine_b = _FakeMachine()
        samples = []
        captured_callbacks = []
        machines = iter((machine_a, machine_b))

        def make_client(*_args, **kwargs):
            captured_callbacks.append(kwargs["on_ftms_event"])
            return next(machines)

        mux = TrainerMux(addr=_Device(), machine_type=object(), on_sample=samples.append)
        with patch("bleaksport.trainer.get_client", side_effect=make_client):
            await mux._connect_and_stream()

            event = SimpleNamespace(
                event_id="update",
                event_data={"heart_rate": 99, "resistance_level": 19},
            )

            # The low-level disconnect callback clears lifecycle state before
            # TrainerMux._disconnect() clears its machine reference.
            machine_a.disconnect_callback(machine_a)
            self.assertIs(mux._machine, machine_a)
            captured_callbacks[0](event)
            self.assertEqual(samples, [])

            # A queued callback from the replaced machine must also be ignored.
            await mux._connect_and_stream()
            self.assertIs(mux._machine, machine_b)
            self.assertIsNot(captured_callbacks[0], captured_callbacks[1])
            captured_callbacks[0](event)
            self.assertEqual(samples, [])

        await mux._disconnect()


if __name__ == "__main__":
    unittest.main()
