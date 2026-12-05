from __future__ import annotations

import math
import unittest

from camprobe.metrics.timing import calculate_timing_metrics
from camprobe.models import PacketSample, Rational


class TimingMetricTests(unittest.TestCase):

    def test_perfect_30_fps_series(self) -> None:
        metrics = calculate_timing_metrics(
            [PacketSample(index / 30, 100) for index in range(31)],
            Rational(30),
        )

        self.assertEqual(metrics.frame_count, 31)
        self.assertEqual(metrics.interval_count, 30)
        self.assertAlmostEqual(metrics.duration_seconds, 1.0)
        self.assertAlmostEqual(metrics.actual_fps or 0, 30.0)
        self.assertAlmostEqual(metrics.interval_mean_seconds or 0, 1 / 30)
        self.assertAlmostEqual(metrics.interval_stddev_seconds or 1, 0.0)
        self.assertEqual(metrics.late_frame_count, 0)
        self.assertEqual(metrics.stall_count, 0)
        self.assertEqual(metrics.estimated_missing_frames, 0)
        self.assertEqual(metrics.expected_frame_count, 31)

    def test_steady_20_fps_series_has_global_30_fps_slot_deficit(
        self,
    ) -> None:
        metrics = calculate_timing_metrics(
            [PacketSample(index / 20, 100) for index in range(21)],
            Rational(30),
        )

        self.assertAlmostEqual(metrics.duration_seconds, 1.0)
        self.assertAlmostEqual(metrics.actual_fps or 0, 20.0)
        self.assertEqual(metrics.estimated_missing_frames, 10)
        self.assertEqual(metrics.expected_frame_count, 31)

    def test_requested_slot_deficit_is_stable_across_interval_jitter(
        self,
    ) -> None:
        intervals = [0.044, 0.044, 0.062] * 6 + [0.05, 0.05]
        timestamps = [0.0]
        for interval in intervals:
            timestamps.append(timestamps[-1] + interval)

        metrics = calculate_timing_metrics(timestamps, 30)

        self.assertAlmostEqual(metrics.duration_seconds, 1.0)
        self.assertAlmostEqual(metrics.actual_fps or 0, 20.0)
        self.assertEqual(metrics.estimated_missing_frames, 10)
        self.assertEqual(metrics.expected_frame_count, 31)

    def test_requested_slots_preserve_phase_offset_and_same_slot_packets(
        self,
    ) -> None:
        cases = (
            ([0.0, 0.05, 0.10], 1, 4),
            ([1234.5, 1234.55, 1234.60], 1, 4),
            ([0.0, 0.01, 0.10], 2, 5),
        )

        for timestamps, missing, expected in cases:
            with self.subTest(timestamps=timestamps):
                metrics = calculate_timing_metrics(timestamps, 30)
                self.assertEqual(metrics.estimated_missing_frames, missing)
                self.assertEqual(metrics.expected_frame_count, expected)

    def test_late_stall_and_missing_frame_definitions(self) -> None:
        metrics = calculate_timing_metrics([0.0, 0.1, 0.3, 0.9], 10)

        self.assertAlmostEqual(metrics.actual_fps or 0, 3 / 0.9)
        self.assertEqual(metrics.late_frame_count, 2)
        self.assertEqual(metrics.stall_count, 1)
        self.assertEqual(metrics.estimated_missing_frames, 6)
        self.assertEqual(metrics.expected_frame_count, 10)
        self.assertAlmostEqual(metrics.late_frame_threshold_seconds, 0.15)
        self.assertAlmostEqual(metrics.stall_threshold_seconds, 0.5)

    def test_percentiles_use_linear_interpolation(self) -> None:
        metrics = calculate_timing_metrics([0, 1, 3, 6, 10], 1)

        self.assertAlmostEqual(metrics.interval_p95_seconds or 0, 3.85)
        self.assertAlmostEqual(metrics.interval_p99_seconds or 0, 3.97)
        self.assertAlmostEqual(metrics.interval_median_seconds or 0, 2.5)

    def test_late_threshold_is_strict(self) -> None:
        metrics = calculate_timing_metrics([0.0, 0.75], 2)
        self.assertEqual(metrics.late_frame_count, 0)

    def test_empty_and_single_frame_have_unknown_rates(self) -> None:
        empty = calculate_timing_metrics([], 30)
        single = calculate_timing_metrics([42], 30)

        self.assertIsNone(empty.actual_fps)
        self.assertEqual(empty.expected_frame_count, 0)
        self.assertIsNone(single.actual_fps)
        self.assertEqual(single.expected_frame_count, 1)
        self.assertIsNone(single.interval_p99_seconds)

    def test_rejects_invalid_rate_or_timestamp_series(self) -> None:
        for bad_fps in (0, -1, math.inf, math.nan):
            with self.subTest(fps=bad_fps), self.assertRaises(ValueError):
                calculate_timing_metrics([0, 1], bad_fps)
        with self.assertRaises(ValueError):
            calculate_timing_metrics([0, 0], 30)
        with self.assertRaises(ValueError):
            calculate_timing_metrics([0, -1], 30)
        with self.assertRaises(ValueError):
            calculate_timing_metrics([0, math.nan], 30)


if __name__ == "__main__":
    unittest.main()
