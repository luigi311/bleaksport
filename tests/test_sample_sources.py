"""Check which sensor addresses survive sample fusion."""

# ruff: noqa: PT009

import unittest

from bleaksport.models import CyclingSample, RunningSample
from bleaksport.utils import merge_sensor_sample


class SampleSourceTests(unittest.TestCase):
    """Keep measurement attribution even when another sensor updates the sample."""

    def test_stride_length_keeps_the_footpod_address(self) -> None:
        """A power-only update retains the footpod's stride and address."""
        motion = merge_sensor_sample(
            RunningSample(timestamp_ms=1, stride_length_m=1.2),
            None,
            "footpod",
        )
        fused = merge_sensor_sample(RunningSample(timestamp_ms=2, power_watts=200), motion, "meter")

        self.assertEqual(fused.stride_length_m, 1.2)
        self.assertEqual(
            fused.source_addresses,
            {"stride_length_m": "footpod", "power_watts": "meter"},
        )

    def test_wheel_rpm_keeps_the_wheel_sensor_address(self) -> None:
        """Wheel RPM is attributed and the underlying counters and event times remain raw data."""
        motion = merge_sensor_sample(
            CyclingSample(
                timestamp_ms=1,
                wheel_rpm=120,
                cum_wheel_revs=12,
                last_wheel_event_time_s=1.0,
                cum_crank_revs=8,
                last_crank_event_time_s=0.75,
            ),
            None,
            "wheel",
        )
        fused = merge_sensor_sample(CyclingSample(timestamp_ms=2, power_watts=200), motion, "meter")

        self.assertEqual(fused.wheel_rpm, 120)
        self.assertEqual(fused.source_addresses, {"wheel_rpm": "wheel", "power_watts": "meter"})
