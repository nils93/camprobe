"""One-camera benchmark orchestration and negotiated-mode verification."""

from __future__ import annotations

import math
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from camprobe.capture.ffmpeg import CaptureTelemetry, FFmpegCapture
from camprobe.capture.inputs import linux_input_format
from camprobe.metrics.storage import calculate_storage_metrics
from camprobe.metrics.throughput import (
    calculate_throughput_metrics,
    estimate_raw_payload,
)
from camprobe.metrics.timing import calculate_timing_metrics
from camprobe.models import (
    BenchmarkResult,
    CaptureMode,
    CaptureRequest,
    EvidenceStatus,
    JsonValue,
    Rational,
    TimestampSource,
    to_json_value,
)


class CaptureProvider(Protocol):
    """Camera packet capture boundary used by benchmark orchestration."""

    def capture(
        self,
        request: CaptureRequest,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ) -> CaptureTelemetry:
        """Capture one request and optionally stream-copy it to a file."""


def run_benchmark(
    request: CaptureRequest,
    *,
    capture: CaptureProvider | None = None,
    warmup_seconds: float = 1.0,
    retain_packets: bool = True,
    temporary_output_path: Path | None = None,
    temporary_output_max_bytes: int | None = None,
    temporary_output_duration_seconds: float | None = None,
) -> BenchmarkResult:
    """Capture one requested mode and derive auditable metrics.

    Warm-up is additional to ``request.duration_seconds`` and is removed by PTS,
    not by an assumed frame count.
    """
    if warmup_seconds < 0:
        raise ValueError("warmup_seconds must be non-negative")
    active_capture = capture or FFmpegCapture()
    started_at = datetime.now(UTC)
    capture_request = replace(
        request, duration_seconds=request.duration_seconds + warmup_seconds
    )
    if temporary_output_duration_seconds is not None:
        if temporary_output_path is None:
            raise ValueError(
                "temporary_output_duration_seconds requires a temporary "
                "output path"
            )
        if (
            isinstance(temporary_output_duration_seconds, bool)
            or not isinstance(temporary_output_duration_seconds, (int, float))
            or not math.isfinite(temporary_output_duration_seconds)
            or temporary_output_duration_seconds <= 0
        ):
            raise ValueError(
                "temporary_output_duration_seconds must be positive and finite"
            )
        if temporary_output_duration_seconds > capture_request.duration_seconds:
            raise ValueError(
                "temporary_output_duration_seconds must not exceed the total "
                "capture duration"
            )
    if temporary_output_path is None:
        telemetry = active_capture.capture(capture_request)
    else:
        telemetry = active_capture.capture(
            capture_request,
            output_path=temporary_output_path,
            max_output_bytes=temporary_output_max_bytes,
            output_duration_seconds=temporary_output_duration_seconds,
        )
    measured_packets = _measurement_packets(
        telemetry,
        warmup_seconds=warmup_seconds,
        duration_seconds=request.duration_seconds,
    )

    timing = None
    throughput = None
    metric_error: str | None = None
    measurement_duration = _measurement_duration(measured_packets, request)
    if measured_packets:
        try:
            timing = calculate_timing_metrics(measured_packets, request.fps)
        except (TypeError, ValueError) as exc:
            metric_error = f"TIMESTAMP_DISCONTINUITY: {exc}"
        try:
            throughput = calculate_throughput_metrics(
                measured_packets,
                measurement_duration,
                start_timestamp_seconds=measured_packets[0].pts_seconds,
            )
        except (TypeError, ValueError) as exc:
            metric_error = metric_error or f"THROUGHPUT_UNAVAILABLE: {exc}"
    negotiation = _negotiation_state(
        request,
        telemetry,
        actual_fps=timing.actual_fps if timing is not None else None,
    )
    delivered_fps_mismatch = _delivered_fps_mismatch(
        request,
        telemetry,
        actual_fps=timing.actual_fps if timing is not None else None,
    )
    negotiated_mode = _negotiated_mode(
        telemetry,
        allow_rate_hint=negotiation == "matched",
    )

    error_code = telemetry.error_code or metric_error
    if not measured_packets:
        status = EvidenceStatus.FAILED
        error_code = error_code or "NO_PACKETS_RECEIVED"
        result_state = "failed"
    elif (
        telemetry.error_code
        or metric_error
        or negotiation == "mismatched"
        or delivered_fps_mismatch
    ):
        status = EvidenceStatus.FAILED
        if negotiation == "mismatched":
            error_code = error_code or "MODE_NEGOTIATION_MISMATCH"
        elif delivered_fps_mismatch:
            error_code = error_code or "DELIVERED_FPS_MISMATCH"
        result_state = "partial"
    elif negotiation == "unknown":
        status = EvidenceStatus.UNKNOWN
        error_code = "NEGOTIATED_MODE_UNKNOWN"
        result_state = "partial"
    else:
        status = EvidenceStatus.SUPPORTED
        result_state = "completed"

    storage = (
        calculate_storage_metrics(throughput.average_bytes_per_second)
        if throughput is not None and throughput.average_bytes_per_second > 0
        else None
    )
    raw_payload = estimate_raw_payload(
        request.width, request.height, request.fps, request.pixel_format
    )
    first_host_ns = (
        measured_packets[0].host_observed_ns if measured_packets else None
    )
    nominal_expected_frames = round(
        request.duration_seconds * request.fps.as_float()
    )
    nominal_window_deficit = max(
        0, nominal_expected_frames - len(measured_packets)
    )
    has_host_observations = any(
        packet.host_observed_ns is not None for packet in telemetry.packets
    )
    if telemetry.packet_evidence_source in {
        "ffmpeg_stats_mux_pre",
        "ffmpeg_debug_ts_muxer",
    }:
        timestamp_evidence_source = telemetry.packet_evidence_source
        host_observation = (
            "time.monotonic_ns after reading a subprocess pipe; buffered"
            if has_host_observations
            else "unavailable despite live FFmpeg packet evidence"
        )
    elif telemetry.packet_evidence_source == "ffprobe_temporary_nut_packet_pts":
        timestamp_evidence_source = telemetry.packet_evidence_source
        host_observation = (
            "unavailable for post-capture ffprobe packet evidence"
        )
    elif has_host_observations:
        timestamp_evidence_source = "ffmpeg_input_packet_pts_rebased_for_output"
        host_observation = (
            "time.monotonic_ns after reading a subprocess pipe; buffered"
        )
    elif telemetry.packets:
        timestamp_evidence_source = "ffprobe_temporary_nut_packet_pts"
        host_observation = (
            "unavailable for post-capture ffprobe packet evidence"
        )
    else:
        timestamp_evidence_source = "unavailable_no_packet_evidence"
        host_observation = "unavailable because no packets were observed"
    metadata: dict[str, JsonValue] = {
        "result": result_state,
        "negotiation": negotiation,
        "qualification_mismatch": (
            "negotiated_mode"
            if negotiation == "mismatched"
            else "delivered_fps"
            if delivered_fps_mismatch
            else None
        ),
        "negotiated_stream": (
            to_json_value(telemetry.negotiated)
            if telemetry.negotiated
            else None
        ),
        "negotiation_evidence": _negotiation_evidence(
            telemetry,
            actual_fps=timing.actual_fps if timing is not None else None,
        ),
        "requested_measurement_seconds": request.duration_seconds,
        "warmup_seconds": warmup_seconds,
        "actual_metric_window_seconds": measurement_duration,
        "capture_wall_seconds": telemetry.wall_duration_seconds,
        "capture_backend": telemetry.backend,
        "backend_drop_policy": (
            "drop_late_frames=0"
            if telemetry.backend == "avfoundation"
            else "backend_default"
        ),
        "timestamp_semantics": {
            "source": timestamp_evidence_source,
            "clock_domain": "backend-dependent; not proven common across cameras",
            "host_observation": host_observation,
        },
        "byte_rate_semantics": telemetry.byte_rate_semantics,
        "packet_count_measured": len(measured_packets),
        "packet_count_retained": len(measured_packets) if retain_packets else 0,
        "nominal_expected_packet_frames": nominal_expected_frames,
        "nominal_window_deficit": nominal_window_deficit,
        "nominal_window_deficit_uncertainty_frames": 1,
        "packet_is_frame_assumption": (
            "one capture-device packet is treated as one delivered frame; codec packetization "
            "may invalidate this for some inter-frame codecs"
        ),
        "probable_duplicate_frames": {
            "status": "UNKNOWN",
            "reason": (
                "packet telemetry does not decode pixels; static scenes also make near-duplicate "
                "classification ambiguous"
            ),
        },
        "first_packet_host_observed_ns": first_host_ns,
        "process_started_monotonic_ns": telemetry.process_started_ns,
        "process_ended_monotonic_ns": telemetry.process_ended_ns,
        "ffmpeg_returncode": telemetry.returncode,
        "wall_timeout": telemetry.wall_timeout,
        "resource_usage": to_json_value(telemetry.resource_usage),
        "storage_projection": to_json_value(storage),
        "theoretical_raw_payload": to_json_value(raw_payload),
        "measurement_methods": {
            "actual_fps": "(packet_count - 1) / (last_pts - first_pts)",
            "jitter": "population standard deviation of consecutive packet PTS intervals",
            "estimated_missing_frames": (
                "cumulative timestamp-slot estimate relative to the first "
                "measured packet"
            ),
            "nominal_window_deficit": (
                "max(0, round(requested_duration * requested_fps) - observed packets); "
                "boundary uncertainty ±1"
            ),
            "payload_rate": "sum of demuxed packet bytes / actual metric window",
            "peak_and_p95_rate": "fixed one-second bins",
            "storage": "observed payload projection, excluding container/recording overhead",
        },
        "stderr_tail": list(telemetry.stderr_tail[-40:]) if error_code else [],
    }
    return BenchmarkResult(
        request=request,
        status=status,
        packets=measured_packets if retain_packets else (),
        negotiated_mode=negotiated_mode,
        timing=timing,
        throughput=throughput,
        timestamp_source=TimestampSource.FFMPEG_PACKET_PTS,
        started_at_utc=started_at,
        elapsed_seconds=telemetry.wall_duration_seconds,
        error=error_code,
        metadata=metadata,
    )


def _measurement_packets(
    telemetry: CaptureTelemetry,
    *,
    warmup_seconds: float,
    duration_seconds: float,
) -> tuple:
    if not telemetry.packets:
        return ()
    origin = telemetry.packets[0].pts_seconds
    start = origin + warmup_seconds
    end = start + duration_seconds
    tolerance = max(1e-6, duration_seconds * 1e-9)
    return tuple(
        packet
        for packet in telemetry.packets
        if packet.pts_seconds + tolerance >= start
        and packet.pts_seconds <= end + tolerance
    )


def _measurement_duration(packets: tuple, request: CaptureRequest) -> float:
    if len(packets) < 2:
        return request.duration_seconds
    packet_span = packets[-1].pts_seconds - packets[0].pts_seconds
    one_period = request.fps.denominator / request.fps.numerator
    return min(
        request.duration_seconds, max(one_period, packet_span + one_period)
    )


def _negotiated_mode(
    telemetry: CaptureTelemetry,
    *,
    allow_rate_hint: bool,
) -> CaptureMode | None:
    negotiated = telemetry.negotiated
    if negotiated is None:
        return None
    reported_rate = negotiated.reported_fps
    if reported_rate is None and allow_rate_hint:
        reported_rate = negotiated.rate_hint_fps
    if (
        negotiated.width is None
        or negotiated.height is None
        or reported_rate is None
        or not math.isfinite(reported_rate)
        or reported_rate <= 0
    ):
        return None
    actual_format = negotiated.codec
    if actual_format in {None, "rawvideo", "wrapped_avframe"}:
        actual_format = negotiated.pixel_format
    if not actual_format:
        return None
    return CaptureMode(
        width=negotiated.width,
        height=negotiated.height,
        fps=Rational.from_value(reported_rate),
        pixel_format=actual_format,
    )


def _negotiation_state(
    request: CaptureRequest,
    telemetry: CaptureTelemetry,
    *,
    actual_fps: float | None,
) -> str:
    negotiated = telemetry.negotiated
    if negotiated is None:
        return "unknown"

    if (negotiated.width is not None and negotiated.width != request.width) or (
        negotiated.height is not None and negotiated.height != request.height
    ):
        return "mismatched"
    dimensions_known = (
        negotiated.width is not None and negotiated.height is not None
    )

    fps_tolerance = max(0.01, request.fps.as_float() * 0.01)
    fps_known = False
    if negotiated.reported_fps is not None:
        if (
            abs(negotiated.reported_fps - request.fps.as_float())
            > fps_tolerance
        ):
            return "mismatched"
        fps_known = True
    elif negotiated.rate_hint_fps is not None and actual_fps is not None:
        hint_matches = (
            abs(negotiated.rate_hint_fps - request.fps.as_float())
            <= fps_tolerance
        )
        measured_matches = (
            abs(actual_fps - request.fps.as_float()) <= fps_tolerance
        )
        fps_known = hint_matches and measured_matches

    expected_formats = {
        request.pixel_format.strip().lower(),
        linux_input_format(request.pixel_format).lower(),
    }
    observed_formats = {
        value.lower()
        for value in (
            negotiated.pixel_format,
            (
                negotiated.codec
                if negotiated.codec not in {None, "rawvideo", "wrapped_avframe"}
                else None
            ),
        )
        if value
    }
    if observed_formats and not expected_formats & observed_formats:
        return "mismatched"
    format_known = bool(observed_formats)
    return (
        "matched"
        if dimensions_known and fps_known and format_known
        else "unknown"
    )


def _delivered_fps_mismatch(
    request: CaptureRequest,
    telemetry: CaptureTelemetry,
    *,
    actual_fps: float | None,
) -> bool:
    """Return whether a tbr hint and packet PTS confirm under/over-delivery."""
    negotiated = telemetry.negotiated
    if (
        negotiated is None
        or negotiated.rate_hint_fps is None
        or actual_fps is None
    ):
        return False
    tolerance = max(0.01, request.fps.as_float() * 0.01)
    hint_matches = (
        abs(negotiated.rate_hint_fps - request.fps.as_float()) <= tolerance
    )
    measured_matches = abs(actual_fps - request.fps.as_float()) <= tolerance
    sources_agree = abs(negotiated.rate_hint_fps - actual_fps) <= tolerance
    return sources_agree and not hint_matches and not measured_matches


def _negotiation_evidence(
    telemetry: CaptureTelemetry,
    *,
    actual_fps: float | None,
) -> dict[str, JsonValue]:
    """Describe direct and corroborating rate evidence without conflating it."""
    negotiated = telemetry.negotiated
    return {
        "reported_fps": (
            negotiated.reported_fps if negotiated is not None else None
        ),
        "reported_fps_source": (
            "ffmpeg_fps"
            if negotiated is not None and negotiated.reported_fps is not None
            else None
        ),
        "rate_hint_fps": (
            negotiated.rate_hint_fps if negotiated is not None else None
        ),
        "rate_hint_source": (
            negotiated.rate_hint_source if negotiated is not None else None
        ),
        "measured_packet_pts_fps": actual_fps,
        "tbr_policy": (
            "a tbr hint establishes requested-rate agreement only when packet "
            "PTS measurements agree"
        ),
    }
