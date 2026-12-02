"""Decode real heart-rate notifications without Bluetooth hardware."""

# ruff: noqa: PT009

import asyncio
import unittest
from unittest.mock import Mock, patch

from bleak import BleakClient
from bleaksport.heart_rate import HeartRateSession
from bleaksport.models import HeartRateSample

_FRAME_TIME_NS = 1_700_000_000_123_456_789
_FRAME_TIME_MS = _FRAME_TIME_NS // 1_000_000


class HeartRateSessionTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the session through the real bleakheart notification decoder."""

    async def asyncSetUp(self) -> None:
        """Capture the notification handler on a fake connected client."""
        self.client = Mock(spec=BleakClient)
        self.samples: asyncio.Queue[HeartRateSample] = asyncio.Queue()
        self.session = HeartRateSession()
        self.session.on_heart_rate(self.samples.put_nowait)
        await self.session.start(self.client)
        self.addAsyncCleanup(self.session.stop, self.client)

    async def _notify(
        self,
        packet: bytes,
        *,
        expected_samples: int = 1,
    ) -> list[HeartRateSample]:
        handler = self.client.start_notify.call_args.args[1]
        with patch("bleakheart._core.time_ns", return_value=_FRAME_TIME_NS):
            await handler(Mock(), bytearray(packet))
        return [
            await asyncio.wait_for(self.samples.get(), timeout=1) for _ in range(expected_samples)
        ]

    async def test_bpm_only_notification_delivers_sensor_reading(self) -> None:
        """Optical sensors can report BPM without any RR interval field."""
        (sample,) = await self._notify(bytes([0x06, 72]))

        self.assertEqual(sample.heart_rate_bpm, 72)
        self.assertIsNone(sample.rr_interval_ms)
        self.assertEqual(sample.timestamp_ms, _FRAME_TIME_MS)

    async def test_bpm_only_notification_supports_uint16_readings(self) -> None:
        """The BPM fallback respects the measurement's value-format flag."""
        (sample,) = await self._notify(bytes([0x07, 0x2C, 0x01]))

        self.assertEqual(sample.heart_rate_bpm, 300)
        self.assertIsNone(sample.rr_interval_ms)

    async def test_zero_bpm_without_rr_is_delivered(self) -> None:
        """A sensor's explicit zero reading is still a measurement."""
        (sample,) = await self._notify(bytes([0x06, 0]))

        self.assertEqual(sample.heart_rate_bpm, 0)
        self.assertIsNone(sample.rr_interval_ms)

    async def test_rr_intervals_preserve_per_beat_rates_and_timestamps(self) -> None:
        """Chest straps still emit one instantaneous sample per RR interval."""
        samples = await self._notify(
            bytes([0x16, 99, 0x00, 0x02, 0x00, 0x04]),
            expected_samples=2,
        )

        self.assertEqual([sample.heart_rate_bpm for sample in samples], [120, 60])
        self.assertEqual([sample.rr_interval_ms for sample in samples], [500.0, 1000.0])
        self.assertEqual(
            [sample.timestamp_ms for sample in samples],
            [_FRAME_TIME_MS - 1000, _FRAME_TIME_MS],
        )

    async def test_rr_availability_can_change_between_notifications(self) -> None:
        """A notification without RR data must not interrupt an active stream."""
        samples = []
        for packet in (
            bytes([0x16, 99, 0x00, 0x02]),
            bytes([0x06, 72]),
            bytes([0x16, 99, 0x00, 0x04]),
        ):
            samples.extend(await self._notify(packet))

        self.assertEqual([sample.heart_rate_bpm for sample in samples], [120, 72, 60])
        self.assertEqual([sample.rr_interval_ms for sample in samples], [500.0, None, 1000.0])

    async def test_bpm_only_readings_reach_async_callbacks(self) -> None:
        """Both synchronous and asynchronous subscribers receive BPM-only data."""
        async_samples: asyncio.Queue[HeartRateSample] = asyncio.Queue()
        self.session.on_heart_rate(async_samples.put)

        (sample,) = await self._notify(bytes([0x06, 72]))

        self.assertEqual(await asyncio.wait_for(async_samples.get(), timeout=1), sample)


if __name__ == "__main__":
    unittest.main()
