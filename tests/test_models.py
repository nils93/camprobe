from __future__ import annotations

import json
import math
import unittest
from datetime import UTC, datetime

from camprobe.models import (
    BenchmarkResult,
    CaptureMode,
    CaptureRequest,
    Evidence,
    EvidenceStatus,
    PacketSample,
    Rational,
    TimestampSource,
    canonical_json,
)


class RationalTests(unittest.TestCase):

    def test_normalizes_sign_and_common_factor(self) -> None:
        self.assertEqual(Rational(60_000, -2_002), Rational(-30_000, 1_001))
        self.assertEqual(str(Rational(30, 1)), "30")

    def test_parses_decimal_without_binary_float_noise(self) -> None:
        self.assertEqual(Rational.from_value(29.97), Rational(2_997, 100))
        self.assertEqual(
            Rational.from_value("30000/1001"), Rational(30_000, 1_001)
        )

    def test_rejects_invalid_values(self) -> None:
        with self.assertRaises(ValueError):
            Rational(1, 0)
        with self.assertRaises(TypeError):
            Rational(True)
        with self.assertRaises(ValueError):
            Rational.from_value(math.inf)


class EvidenceTests(unittest.TestCase):

    def test_explicit_status_and_json_value(self) -> None:
        evidence = Evidence.supported(False, source="fixture")
        self.assertEqual(evidence.status, EvidenceStatus.SUPPORTED)
        self.assertEqual(
            evidence.to_dict(),
            {
                "status": "SUPPORTED",
                "value": False,
                "source": "fixture",
                "reason": None,
            },
        )

        unknown = Evidence[int].unknown("not exposed", source="avfoundation")
        self.assertEqual(unknown.status, EvidenceStatus.UNKNOWN)
        self.assertIsNone(unknown.value)

    def test_enforces_value_status_invariant(self) -> None:
        with self.assertRaises(ValueError):
            Evidence(EvidenceStatus.SUPPORTED)
        with self.assertRaises(ValueError):
            Evidence(EvidenceStatus.FAILED, value=1, reason="bad")


class CaptureModelTests(unittest.TestCase):

    def setUp(self) -> None:
        self.request = CaptureRequest(
            device="/dev/video2",
            width=1920,
            height=1080,
            fps=Rational(30),
            pixel_format="MJPG",
            duration_seconds=10,
        )

    def test_request_exposes_exact_mode(self) -> None:
        self.assertEqual(
            self.request.mode,
            CaptureMode(1920, 1080, Rational(30), "MJPG"),
        )
        self.assertEqual(self.request.duration_seconds, 10.0)

    def test_packet_validation(self) -> None:
        sample = PacketSample(-0.25, 1234, keyframe=True, host_observed_ns=99)
        self.assertEqual(sample.pts_seconds, -0.25)
        with self.assertRaises(ValueError):
            PacketSample(0.0, -1)
        with self.assertRaises(ValueError):
            PacketSample(float("nan"), 1)

    def test_request_rejects_invalid_values(self) -> None:
        with self.assertRaises(ValueError):
            CaptureRequest("", 1, 1, Rational(1), "Y8", 1)
        with self.assertRaises(ValueError):
            CaptureRequest("0", 0, 1, Rational(1), "Y8", 1)
        with self.assertRaises(ValueError):
            CaptureRequest("0", 1, 1, Rational(0), "Y8", 1)
        with self.assertRaises(ValueError):
            CaptureRequest("0", 1, 1, Rational(1), "Y8", math.inf)

    def test_benchmark_result_serializes_nested_models_canonically(
        self,
    ) -> None:
        result = BenchmarkResult(
            request=self.request,
            status=EvidenceStatus.SUPPORTED,
            packets=(PacketSample(0.0, 10),),
            negotiated_mode=self.request.mode,
            timestamp_source=TimestampSource.FFMPEG_PACKET_PTS,
            started_at_utc=datetime(2026, 7, 26, tzinfo=UTC),
            elapsed_seconds=10.1,
            metadata={"tool": "ffmpeg", "version": 8},
        )
        document = json.loads(result.to_json())
        self.assertEqual(
            document["request"]["fps"], {"denominator": 1, "numerator": 30}
        )
        self.assertEqual(document["status"], "SUPPORTED")
        self.assertEqual(
            document["started_at_utc"], "2026-07-26T00:00:00.000000Z"
        )
        self.assertEqual(document["metadata"], {"tool": "ffmpeg", "version": 8})

    def test_failed_benchmark_requires_error(self) -> None:
        with self.assertRaises(ValueError):
            BenchmarkResult(request=self.request, status=EvidenceStatus.FAILED)

    def test_canonical_json_rejects_non_finite_data(self) -> None:
        self.assertEqual(canonical_json({"b": 1, "a": 2}), '{"a":2,"b":1}')
        with self.assertRaises(ValueError):
            canonical_json({"bad": float("nan")})


if __name__ == "__main__":
    unittest.main()
