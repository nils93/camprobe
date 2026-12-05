from __future__ import annotations

import math
import unittest

from camprobe.metrics.throughput import (
    calculate_throughput_metrics,
    estimate_raw_payload,
)
from camprobe.models import EvidenceStatus, PacketSample, Rational


class ThroughputMetricTests(unittest.TestCase):

    def test_totals_average_and_fixed_one_second_bins(self) -> None:
        metrics = calculate_throughput_metrics(
            (
                PacketSample(0.0, 100),
                PacketSample(0.5, 100),
                PacketSample(1.0, 100),
                PacketSample(1.5, 100),
            ),
            2.0,
        )

        self.assertEqual(metrics.packet_count, 4)
        self.assertEqual(metrics.total_bytes, 400)
        self.assertEqual(metrics.average_bytes_per_packet, 100)
        self.assertEqual(metrics.average_bytes_per_second, 200)
        self.assertEqual([item.bytes for item in metrics.bins], [200, 200])
        self.assertEqual(metrics.peak_bytes_per_second, 200)
        self.assertEqual(metrics.p95_bytes_per_second, 200)

    def test_peak_and_p95_bins(self) -> None:
        metrics = calculate_throughput_metrics(
            (
                PacketSample(10.0, 100),
                PacketSample(11.0, 300),
                PacketSample(12.0, 200),
            ),
            3.0,
        )

        self.assertEqual(
            [item.bytes_per_second for item in metrics.bins], [100, 300, 200]
        )
        self.assertEqual(metrics.peak_bytes_per_second, 300)
        self.assertAlmostEqual(metrics.p95_bytes_per_second, 290)
        self.assertAlmostEqual(metrics.average_bytes_per_second, 200)

    def test_partial_final_bin_uses_its_actual_duration(self) -> None:
        metrics = calculate_throughput_metrics(
            (
                PacketSample(0.0, 100),
                PacketSample(1.0, 100),
                PacketSample(2.0, 100),
            ),
            2.5,
        )

        self.assertEqual(
            [item.duration_seconds for item in metrics.bins], [1, 1, 0.5]
        )
        self.assertEqual(
            [item.bytes_per_second for item in metrics.bins], [100, 100, 200]
        )

    def test_empty_capture_reports_zero_observed_throughput(self) -> None:
        metrics = calculate_throughput_metrics([], 2)
        self.assertEqual(metrics.total_bytes, 0)
        self.assertEqual(metrics.average_bytes_per_second, 0)
        self.assertIsNone(metrics.average_bytes_per_packet)
        self.assertEqual([item.bytes for item in metrics.bins], [0, 0])

    def test_rejects_invalid_measurement_inputs(self) -> None:
        for duration in (0, -1, math.inf, math.nan):
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                calculate_throughput_metrics([], duration)
        with self.assertRaises(ValueError):
            calculate_throughput_metrics(
                [PacketSample(1, 1), PacketSample(0, 1)],
                2,
            )
        with self.assertRaises(ValueError):
            calculate_throughput_metrics(
                [PacketSample(3, 1)], 2, start_timestamp_seconds=0
            )


class RawPayloadTests(unittest.TestCase):

    def test_yuyv_1080p30_estimate(self) -> None:
        evidence = estimate_raw_payload(1920, 1080, Rational(30), "YUYV")

        self.assertEqual(evidence.status, EvidenceStatus.SUPPORTED)
        assert evidence.value is not None
        self.assertEqual(evidence.value.bits_per_pixel, Rational(16))
        self.assertEqual(evidence.value.bytes_per_frame, 1920 * 1080 * 2)
        self.assertEqual(evidence.value.bytes_per_second, 124_416_000)
        self.assertAlmostEqual(evidence.value.megabits_per_second, 995.328)

    def test_planar_420_estimate(self) -> None:
        evidence = estimate_raw_payload(1280, 720, 25, "nv12")
        assert evidence.value is not None
        self.assertEqual(evidence.value.bytes_per_frame, 1280 * 720 * 3 // 2)

    def test_zero_rgb_estimate(self) -> None:
        evidence = estimate_raw_payload(640, 480, 30, "0rgb")
        assert evidence.value is not None
        self.assertEqual(evidence.value.bits_per_pixel, Rational(32))
        self.assertEqual(evidence.value.bytes_per_frame, 640 * 480 * 4)

    def test_compressed_unknown_and_alignment_unknown(self) -> None:
        compressed = estimate_raw_payload(1920, 1080, 30, "MJPG")
        odd_420 = estimate_raw_payload(1279, 719, 30, "NV12")
        unfamiliar = estimate_raw_payload(640, 480, 30, "mystery")

        self.assertEqual(compressed.status, EvidenceStatus.UNKNOWN)
        self.assertEqual(odd_420.status, EvidenceStatus.UNKNOWN)
        self.assertEqual(unfamiliar.status, EvidenceStatus.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
