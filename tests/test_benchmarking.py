from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from camprobe.benchmarking.single import run_benchmark
from camprobe.capture.ffmpeg import CaptureTelemetry
from camprobe.capture.parsing import NegotiatedVideo
from camprobe.models import (
    CaptureRequest,
    EvidenceStatus,
    PacketSample,
    Rational,
)
from tests.helpers import (
    FakeCapture,
    make_packets,
    make_request,
    make_telemetry,
)


class _OutputAwareCapture:
    """Record optional-output arguments while returning full telemetry."""

    def __init__(self) -> None:
        self.calls: list[
            tuple[CaptureRequest, Path | None, int | None, float | None]
        ] = []

    def capture(
        self,
        request: CaptureRequest,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ) -> CaptureTelemetry:
        self.calls.append(
            (
                request,
                output_path,
                max_output_bytes,
                output_duration_seconds,
            )
        )
        fps = request.fps.as_float()
        packets = make_packets(
            index / fps
            for index in range(round(request.duration_seconds * fps) + 1)
        )
        return make_telemetry(request=request, packets=packets)


def test_single_benchmark_removes_warmup_by_pts_and_measures_requested_window() -> (
    None
):
    request = make_request(duration_seconds=2.0)
    packets = make_packets(
        (100.0 + index / 10 for index in range(31)),
        host_start_ns=2_000_000_000,
    )
    fake = FakeCapture(make_telemetry(request=request, packets=packets))

    result = run_benchmark(request, capture=fake, warmup_seconds=1.0)

    assert len(fake.requests) == 1
    assert fake.requests[0].duration_seconds == pytest.approx(3.0)
    assert request.duration_seconds == pytest.approx(2.0)
    assert result.status is EvidenceStatus.SUPPORTED
    assert result.error is None
    assert result.metadata["negotiation"] == "matched"
    assert result.metadata["warmup_seconds"] == pytest.approx(1.0)
    assert result.metadata["packet_count_measured"] == 21
    assert len(result.packets) == 21
    assert result.packets[0].pts_seconds == pytest.approx(101.0)
    assert result.packets[-1].pts_seconds == pytest.approx(103.0)
    assert result.metadata["first_packet_host_observed_ns"] == 3_000_000_000

    assert result.timing is not None
    assert result.timing.frame_count == 21
    assert result.timing.actual_fps == pytest.approx(10.0)
    assert result.throughput is not None
    assert result.throughput.total_bytes == 21_000
    assert result.throughput.average_bytes_per_second == pytest.approx(10_500)


def test_single_benchmark_keeps_metrics_but_fails_negotiated_mode_mismatch() -> (
    None
):
    request = make_request(duration_seconds=0.3)
    packets = make_packets(index / 10 for index in range(4))
    wrong_mode = NegotiatedVideo(
        codec="mjpeg",
        pixel_format="yuvj422p",
        width=1280,
        height=720,
        reported_fps=10.0,
        raw_line="Stream #0:0: Video: mjpeg, yuvj422p, 1280x720, 10 fps",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=wrong_mode,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.FAILED
    assert result.error == "MODE_NEGOTIATION_MISMATCH"
    assert result.metadata["result"] == "partial"
    assert result.metadata["negotiation"] == "mismatched"
    assert result.negotiated_mode is not None
    assert (result.negotiated_mode.width, result.negotiated_mode.height) == (
        1280,
        720,
    )
    assert result.timing is not None
    assert result.throughput is not None


def test_single_benchmark_fails_when_tbr_and_pts_confirm_fps_mismatch() -> None:
    request = make_request(
        width=480,
        height=320,
        fps=Rational(30),
        pixel_format="NV12",
        duration_seconds=0.2,
    )
    packets = make_packets(index / 20 for index in range(5))
    negotiated = NegotiatedVideo(
        codec="rawvideo",
        pixel_format="nv12",
        width=480,
        height=320,
        reported_fps=None,
        raw_line="Stream #0:0: Video: rawvideo, nv12, 480x320, 19.92 tbr",
        rate_hint_fps=19.92,
        rate_hint_source="ffmpeg_tbr",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=negotiated,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.FAILED
    assert result.error == "DELIVERED_FPS_MISMATCH"
    assert result.metadata["negotiation"] == "unknown"
    assert result.metadata["qualification_mismatch"] == "delivered_fps"
    assert result.metadata["negotiation_evidence"]["rate_hint_source"] == (
        "ffmpeg_tbr"
    )
    assert result.metadata["negotiation_evidence"][
        "measured_packet_pts_fps"
    ] == pytest.approx(20)
    assert result.negotiated_mode is None
    assert result.timing is not None
    assert result.timing.actual_fps == pytest.approx(20)


def test_single_benchmark_supports_matching_tbr_and_packet_timestamps() -> None:
    request = make_request(
        width=480,
        height=320,
        fps=Rational(20),
        pixel_format="NV12",
        duration_seconds=0.2,
    )
    packets = make_packets(index / 20 for index in range(5))
    negotiated = NegotiatedVideo(
        codec="rawvideo",
        pixel_format="nv12",
        width=480,
        height=320,
        reported_fps=None,
        raw_line="Stream #0:0: Video: rawvideo, nv12, 480x320, 19.92 tbr",
        rate_hint_fps=19.92,
        rate_hint_source="ffmpeg_tbr",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=negotiated,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.SUPPORTED
    assert result.error is None
    assert result.metadata["negotiation"] == "matched"
    assert result.negotiated_mode is not None
    assert result.negotiated_mode.fps.as_float() == pytest.approx(19.92)
    assert result.timing is not None
    assert result.timing.actual_fps == pytest.approx(20)


def test_single_benchmark_keeps_conflicting_tbr_and_pts_evidence_unknown() -> (
    None
):
    request = make_request(
        width=480,
        height=320,
        fps=Rational(30),
        pixel_format="NV12",
        duration_seconds=0.2,
    )
    packets = make_packets(index / 25 for index in range(6))
    negotiated = NegotiatedVideo(
        codec="rawvideo",
        pixel_format="nv12",
        width=480,
        height=320,
        reported_fps=None,
        raw_line="Stream #0:0: Video: rawvideo, nv12, 480x320, 20 tbr",
        rate_hint_fps=20,
        rate_hint_source="ffmpeg_tbr",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=negotiated,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.UNKNOWN
    assert result.error == "NEGOTIATED_MODE_UNKNOWN"
    assert result.metadata["negotiation"] == "unknown"
    assert result.negotiated_mode is None
    assert result.timing is not None
    assert result.timing.actual_fps == pytest.approx(25)


def test_single_benchmark_accepts_rates_within_request_tolerance() -> None:
    request = make_request(
        width=480,
        height=320,
        fps=Rational(30),
        pixel_format="NV12",
        duration_seconds=0.2,
    )
    packets = make_packets(index / 30.25 for index in range(7))
    negotiated = NegotiatedVideo(
        codec="rawvideo",
        pixel_format="nv12",
        width=480,
        height=320,
        reported_fps=None,
        raw_line=("Stream #0:0: Video: rawvideo, nv12, 480x320, 29.75 tbr"),
        rate_hint_fps=29.75,
        rate_hint_source="ffmpeg_tbr",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=negotiated,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.SUPPORTED
    assert result.error is None
    assert result.metadata["negotiation"] == "matched"
    assert result.timing is not None
    assert result.timing.actual_fps == pytest.approx(30.25)


def test_single_benchmark_fails_known_mode_conflict_without_rate() -> None:
    request = make_request(duration_seconds=0.2)
    packets = make_packets(index / 10 for index in range(3))
    negotiated = NegotiatedVideo(
        codec="rawvideo",
        pixel_format="nv12",
        width=1280,
        height=720,
        reported_fps=None,
        raw_line="Stream #0:0: Video: rawvideo, nv12, 1280x720",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=negotiated,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.FAILED
    assert result.error == "MODE_NEGOTIATION_MISMATCH"
    assert result.metadata["negotiation"] == "mismatched"
    assert result.timing is not None


def test_single_benchmark_fails_known_partial_dimension_conflict() -> None:
    request = make_request(duration_seconds=0.2)
    packets = make_packets(index / 10 for index in range(3))
    negotiated = NegotiatedVideo(
        codec="mjpeg",
        pixel_format="yuvj422p",
        width=request.width + 1,
        height=None,
        reported_fps=None,
        raw_line="synthetic partial diagnostic",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=negotiated,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.FAILED
    assert result.error == "MODE_NEGOTIATION_MISMATCH"
    assert result.metadata["negotiation"] == "mismatched"


def test_single_benchmark_keeps_unknown_when_rate_evidence_is_missing() -> None:
    request = make_request(duration_seconds=0.2)
    packets = make_packets(index / 10 for index in range(3))
    negotiated = NegotiatedVideo(
        codec="mjpeg",
        pixel_format="yuvj422p",
        width=request.width,
        height=request.height,
        reported_fps=None,
        raw_line="Stream #0:0: Video: mjpeg, yuvj422p, 640x480",
    )
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=packets,
            negotiated=negotiated,
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.UNKNOWN
    assert result.error == "NEGOTIATED_MODE_UNKNOWN"
    assert result.metadata["negotiation"] == "unknown"
    assert result.timing is not None


def test_single_benchmark_labels_posthoc_ffprobe_timestamps() -> None:
    request = make_request(duration_seconds=0.2)
    packets = tuple(
        PacketSample(
            pts_seconds=index / 10,
            size_bytes=1_000,
            keyframe=index == 0,
            host_observed_ns=None,
        )
        for index in range(3)
    )
    telemetry = replace(
        make_telemetry(request=request, packets=packets),
        packet_evidence_source="ffprobe_temporary_nut_packet_pts",
    )
    fake = FakeCapture(telemetry)

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    semantics = result.metadata["timestamp_semantics"]
    assert semantics["source"] == "ffprobe_temporary_nut_packet_pts"
    assert "unavailable" in semantics["host_observation"]
    assert result.metadata["first_packet_host_observed_ns"] is None


@pytest.mark.parametrize(
    "packet_evidence_source",
    ("ffmpeg_stats_mux_pre", "ffmpeg_debug_ts_muxer"),
)
def test_single_benchmark_preserves_live_packet_evidence_source(
    packet_evidence_source: str,
) -> None:
    request = make_request(duration_seconds=0.2)
    telemetry = replace(
        make_telemetry(
            request=request,
            packets=make_packets(index / 10 for index in range(3)),
        ),
        packet_evidence_source=packet_evidence_source,
    )

    result = run_benchmark(
        request,
        capture=FakeCapture(telemetry),
        warmup_seconds=0,
    )

    semantics = result.metadata["timestamp_semantics"]
    assert semantics["source"] == packet_evidence_source
    assert "subprocess pipe" in semantics["host_observation"]


def test_single_benchmark_reports_nonmonotonic_pts_without_hiding_capture_data() -> (
    None
):
    request = make_request(duration_seconds=0.2)
    packets = make_packets((0.0, 0.1, 0.05, 0.2))
    fake = FakeCapture(make_telemetry(request=request, packets=packets))

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.FAILED
    assert result.error is not None
    assert result.error.startswith("TIMESTAMP_DISCONTINUITY:")
    assert "strictly increasing" in result.error
    assert result.metadata["result"] == "partial"
    assert result.metadata["packet_count_measured"] == 4
    assert tuple(packet.pts_seconds for packet in result.packets) == (
        0.0,
        0.1,
        0.05,
        0.2,
    )
    assert result.timing is None
    assert result.throughput is None


def test_single_benchmark_propagates_disconnect_as_failed_evidence() -> None:
    request = make_request(duration_seconds=1.0)
    fake = FakeCapture(
        make_telemetry(
            request=request,
            packets=(),
            negotiated=None,
            returncode=1,
            error_code="DEVICE_DISCONNECTED",
            stderr_tail=("ioctl(VIDIOC_DQBUF): No such device",),
        )
    )

    result = run_benchmark(request, capture=fake, warmup_seconds=0)

    assert result.status is EvidenceStatus.FAILED
    assert result.error == "DEVICE_DISCONNECTED"
    assert result.metadata["result"] == "failed"
    assert result.metadata["packet_count_measured"] == 0
    assert result.metadata["ffmpeg_returncode"] == 1
    assert result.metadata["stderr_tail"] == [
        "ioctl(VIDIOC_DQBUF): No such device"
    ]
    assert result.packets == ()
    assert result.timing is None
    assert result.throughput is None


def test_single_benchmark_rejects_negative_warmup_before_capture() -> None:
    request = make_request()
    fake = FakeCapture(make_telemetry(request=request))

    with pytest.raises(ValueError, match="warmup_seconds"):
        run_benchmark(request, capture=fake, warmup_seconds=-0.1)

    assert fake.requests == []


def test_single_benchmark_forwards_short_output_without_shortening_telemetry(
    tmp_path: Path,
) -> None:
    request = make_request(duration_seconds=2.0)
    output_path = tmp_path / "validation.nut"
    fake = _OutputAwareCapture()

    result = run_benchmark(
        request,
        capture=fake,
        warmup_seconds=1.0,
        temporary_output_path=output_path,
        temporary_output_max_bytes=123_456,
        temporary_output_duration_seconds=0.5,
    )

    assert len(fake.calls) == 1
    capture_request, path, byte_limit, output_duration = fake.calls[0]
    assert capture_request.duration_seconds == pytest.approx(3.0)
    assert path == output_path
    assert byte_limit == 123_456
    assert output_duration == pytest.approx(0.5)
    assert result.request.duration_seconds == pytest.approx(2.0)
    assert result.metadata["requested_measurement_seconds"] == pytest.approx(
        2.0
    )
    assert result.metadata["packet_count_measured"] == 21
    assert result.timing is not None
    assert result.timing.actual_fps == pytest.approx(10.0)


@pytest.mark.parametrize(
    ("output_path", "duration"),
    (
        (None, 0.5),
        (Path("validation.nut"), 0.0),
        (Path("validation.nut"), 3.1),
    ),
)
def test_single_benchmark_rejects_invalid_short_output_before_capture(
    output_path: Path | None,
    duration: float,
) -> None:
    fake = _OutputAwareCapture()

    with pytest.raises(ValueError, match="temporary_output_duration_seconds"):
        run_benchmark(
            make_request(duration_seconds=2.0),
            capture=fake,
            warmup_seconds=1.0,
            temporary_output_path=output_path,
            temporary_output_duration_seconds=duration,
        )

    assert fake.calls == []
