from __future__ import annotations

import math
import unittest

from camprobe.metrics.storage import (
    IEC_BYTES_PER_GIBIBYTE,
    IEC_BYTES_PER_MEBIBYTE,
    calculate_storage_from_bitrate,
    calculate_storage_metrics,
)


class StorageMetricTests(unittest.TestCase):

    def test_si_and_iec_units_are_both_explicit(self) -> None:
        metrics = calculate_storage_metrics(1_000_000, [300, 3600])

        self.assertEqual(metrics.si_megabytes_per_second, 1)
        self.assertAlmostEqual(
            metrics.iec_mebibytes_per_second,
            1_000_000 / IEC_BYTES_PER_MEBIBYTE,
        )
        self.assertEqual(metrics.si_megabytes_per_minute, 60)
        self.assertEqual(metrics.si_gigabytes_per_hour, 3.6)
        self.assertAlmostEqual(
            metrics.iec_gibibytes_per_hour,
            3_600_000_000 / IEC_BYTES_PER_GIBIBYTE,
        )
        self.assertEqual(metrics.projections[0].si_megabytes, 300)
        self.assertEqual(metrics.projections[0].si_gigabytes, 0.3)
        self.assertEqual(metrics.projections[1].duration_seconds, 3600)

    def test_bitrate_conversion_uses_eight_bits_per_byte(self) -> None:
        metrics = calculate_storage_from_bitrate(8_000_000, [60])
        self.assertEqual(metrics.bytes_per_second, 1_000_000)
        self.assertEqual(metrics.projections[0].si_megabytes, 60)

    def test_rejects_non_positive_non_finite_and_empty_values(self) -> None:
        for rate in (0, -1, math.inf, math.nan):
            with self.subTest(rate=rate), self.assertRaises(ValueError):
                calculate_storage_metrics(rate)
        with self.assertRaises(ValueError):
            calculate_storage_metrics(1, [])
        with self.assertRaises(ValueError):
            calculate_storage_metrics(1, [0])


if __name__ == "__main__":
    unittest.main()
