"""Concurrent multi-camera qualification without synchronization claims."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from camprobe.benchmarking.single import CaptureProvider, run_benchmark
from camprobe.capture.ffmpeg import FFmpegCapture
from camprobe.models import (
    BenchmarkResult,
    CaptureRequest,
    EvidenceStatus,
    JsonMixin,
    JsonValue,
)


@dataclass(frozen=True, slots=True)
class MultiCameraResult(JsonMixin):
    """Concurrent camera results and explicitly limited timing evidence."""

    result: str
    coordinator_epoch_monotonic_ns: int
    concurrent: tuple[BenchmarkResult, ...]
    baseline: tuple[BenchmarkResult, ...]
    total_observed_payload_bytes_per_second: float | None
    first_observed_offsets_ms: tuple[dict[str, JsonValue], ...]
    baseline_comparison: tuple[dict[str, JsonValue], ...]
    synchronization: dict[str, JsonValue]
    warnings: tuple[str, ...]


def run_multi_camera(
    requests: Sequence[CaptureRequest],
    *,
    warmup_seconds: float = 1.0,
    run_baseline: bool = False,
    capture_factory: Callable[[], CaptureProvider] = FFmpegCapture,
    output_paths: Mapping[str, Path] | None = None,
    output_max_bytes: int | None = None,
    output_duration_seconds: float | None = None,
) -> MultiCameraResult:
    """Benchmark all devices concurrently, optionally writing temporary clips.

    Args:
        requests: One explicit mode for each distinct camera.
        warmup_seconds: Initial PTS interval excluded from metrics.
        run_baseline: Whether to benchmark each camera alone first.
        capture_factory: Factory for isolated capture providers.
        output_paths: Optional unique temporary clip path per device.
        output_max_bytes: Optional per-clip hard limit.
        output_duration_seconds: Optional shortened duration for every NUT
            output while full-duration telemetry continues to a null output.

    Returns:
        Concurrent per-camera metrics and host-observation comparisons.
    """
    request_tuple = tuple(requests)
    if len(request_tuple) < 2:
        raise ValueError(
            "multi-camera qualification requires at least two devices"
        )
    if len({request.device for request in request_tuple}) != len(request_tuple):
        raise ValueError(
            "each device may appear only once in a multi-camera run"
        )
    temporary_paths = dict(output_paths or {})
    if temporary_paths and set(temporary_paths) != {
        request.device for request in request_tuple
    }:
        raise ValueError(
            "output_paths must contain exactly one path per device"
        )
    if len({path.resolve() for path in temporary_paths.values()}) != len(
        temporary_paths
    ):
        raise ValueError("output_paths must be unique")
    if output_duration_seconds is not None and not temporary_paths:
        raise ValueError("output_duration_seconds requires output_paths")
    if run_baseline and temporary_paths:
        raise ValueError(
            "temporary concurrent clips cannot be combined with internal "
            "baseline runs"
        )

    baselines = (
        tuple(
            run_benchmark(
                request,
                capture=capture_factory(),
                warmup_seconds=warmup_seconds,
                retain_packets=False,
            )
            for request in request_tuple
        )
        if run_baseline
        else ()
    )

    barrier = threading.Barrier(len(request_tuple) + 1)

    def worker(request: CaptureRequest) -> BenchmarkResult:
        barrier.wait()
        return run_benchmark(
            request,
            capture=capture_factory(),
            warmup_seconds=warmup_seconds,
            retain_packets=False,
            temporary_output_path=temporary_paths.get(request.device),
            temporary_output_max_bytes=output_max_bytes,
            temporary_output_duration_seconds=output_duration_seconds,
        )

    with ThreadPoolExecutor(
        max_workers=len(request_tuple), thread_name_prefix="camprobe"
    ) as pool:
        futures = [pool.submit(worker, request) for request in request_tuple]
        barrier.wait()
        epoch_ns = time.monotonic_ns()
        concurrent = tuple(future.result() for future in futures)

    rates = [
        result.throughput.average_bytes_per_second
        for result in concurrent
        if result.throughput is not None
    ]
    total_rate = sum(rates) if rates else None
    offsets = _first_observed_offsets(concurrent)
    comparison = _compare_baselines(baselines, concurrent)
    if all(result.status is EvidenceStatus.SUPPORTED for result in concurrent):
        state = "completed"
    elif any(
        result.status is EvidenceStatus.SUPPORTED for result in concurrent
    ):
        state = "partial"
    else:
        state = "failed"

    warnings = (
        "First-observed offsets are host pipe-read observations and include subprocess buffering.",
        "Independent cameras are not synchronized; no exposure-time alignment is claimed.",
        "Backend packet byte rates exclude USB transaction and protocol overhead.",
    )
    return MultiCameraResult(
        result=state,
        coordinator_epoch_monotonic_ns=epoch_ns,
        concurrent=concurrent,
        baseline=baselines,
        total_observed_payload_bytes_per_second=total_rate,
        first_observed_offsets_ms=offsets,
        baseline_comparison=comparison,
        synchronization={
            "status": "UNKNOWN",
            "claim": "none",
            "timestamp_clock_commonality": "not established by the FFmpeg CLI backend",
            "relative_drift": None,
        },
        warnings=warnings,
    )


def _first_observed_offsets(
    results: Sequence[BenchmarkResult],
) -> tuple[dict[str, JsonValue], ...]:
    observations = [
        (
            result.request.device,
            result.metadata.get("first_packet_host_observed_ns"),
        )
        for result in results
    ]
    valid = [value for _, value in observations if isinstance(value, int)]
    if not valid:
        return tuple(
            {"device": device, "offset_ms": None, "status": "UNKNOWN"}
            for device, _ in observations
        )
    origin = min(valid)
    return tuple(
        {
            "device": device,
            "offset_ms": (value - origin) / 1_000_000
            if isinstance(value, int)
            else None,
            "status": "SUPPORTED" if isinstance(value, int) else "UNKNOWN",
        }
        for device, value in observations
    )


def _compare_baselines(
    baselines: Sequence[BenchmarkResult], concurrent: Sequence[BenchmarkResult]
) -> tuple[dict[str, JsonValue], ...]:
    baseline_by_device = {item.request.device: item for item in baselines}
    comparisons: list[dict[str, JsonValue]] = []
    for result in concurrent:
        baseline = baseline_by_device.get(result.request.device)
        if baseline is None:
            continue
        baseline_fps = baseline.timing.actual_fps if baseline.timing else None
        concurrent_fps = result.timing.actual_fps if result.timing else None
        baseline_rate = (
            baseline.throughput.average_bytes_per_second
            if baseline.throughput
            else None
        )
        concurrent_rate = (
            result.throughput.average_bytes_per_second
            if result.throughput
            else None
        )
        comparisons.append(
            {
                "device": result.request.device,
                "actual_fps_delta": (
                    concurrent_fps - baseline_fps
                    if concurrent_fps is not None and baseline_fps is not None
                    else None
                ),
                "payload_bytes_per_second_delta": (
                    concurrent_rate - baseline_rate
                    if concurrent_rate is not None and baseline_rate is not None
                    else None
                ),
                "estimated_missing_frames_delta": (
                    result.timing.estimated_missing_frames
                    - baseline.timing.estimated_missing_frames
                    if result.timing and baseline.timing
                    else None
                ),
            }
        )
    return tuple(comparisons)
