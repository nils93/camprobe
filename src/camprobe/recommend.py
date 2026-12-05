"""Transparent, lexicographic mode recommendations without opaque scores."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from camprobe.models import (
    BenchmarkResult,
    EvidenceStatus,
    JsonValue,
    to_json_value,
)

SUPPORTED_PROFILES = ("motion-cv", "static-cv", "low-bandwidth", "multi-camera")


@dataclass(frozen=True, slots=True)
class _Candidate:
    index: int
    device: str
    width: int
    height: int
    fps_numerator: int
    fps_denominator: int
    pixel_format: str
    actual_fps: float
    jitter_seconds: float
    missing: int
    expected: int
    stalls: int
    bytes_per_second: float

    @property
    def pixels(self) -> int:
        return self.width * self.height

    @property
    def missing_ratio(self) -> float:
        return self.missing / self.expected if self.expected else 1.0

    @property
    def requested_fps(self) -> float:
        return self.fps_numerator / self.fps_denominator

    @property
    def fps_ratio(self) -> float:
        return self.actual_fps / self.requested_fps

    @property
    def bandwidth_efficiency(self) -> float:
        if self.bytes_per_second <= 0:
            return 0.0
        return self.pixels * self.actual_fps / self.bytes_per_second

    def summary(self) -> dict[str, JsonValue]:
        return {
            "benchmark_index": self.index,
            "device": self.device,
            "mode": {
                "width": self.width,
                "height": self.height,
                "fps": {
                    "numerator": self.fps_numerator,
                    "denominator": self.fps_denominator,
                },
                "pixel_format": self.pixel_format,
            },
            "actual_fps": self.actual_fps,
            "jitter_ms": self.jitter_seconds * 1000,
            "estimated_missing_ratio": self.missing_ratio,
            "stall_count": self.stalls,
            "observed_payload_bytes_per_second": self.bytes_per_second,
        }


def recommend_results(
    results: list[BenchmarkResult] | tuple[BenchmarkResult, ...],
    *,
    profile: str = "motion-cv",
) -> dict[str, JsonValue]:
    """Return separate best-mode categories and an explicit profile decision."""
    if profile not in SUPPORTED_PROFILES:
        raise ValueError(
            f"unknown profile {profile!r}; choose {', '.join(SUPPORTED_PROFILES)}"
        )
    candidates = tuple(
        candidate
        for index, result in enumerate(results)
        if (candidate := _from_result(index, result)) is not None
    )
    return _recommend(candidates, profile)


def recommend_report(
    report: dict[str, Any], *, profile: str = "motion-cv"
) -> dict[str, JsonValue]:
    """Apply the same algorithm to an already serialized report."""
    if profile not in SUPPORTED_PROFILES:
        raise ValueError(
            f"unknown profile {profile!r}; choose {', '.join(SUPPORTED_PROFILES)}"
        )
    raw_benchmarks = report.get("benchmarks", [])
    candidates: list[_Candidate] = []
    if isinstance(raw_benchmarks, list):
        for index, value in enumerate(raw_benchmarks):
            if isinstance(value, dict):
                candidate = _from_dict(index, value)
                if candidate is not None:
                    candidates.append(candidate)
    return _recommend(tuple(candidates), profile)


def _recommend(
    candidates: tuple[_Candidate, ...], profile: str
) -> dict[str, JsonValue]:
    algorithm = {
        "type": "lexicographic",
        "opaque_score": False,
        "eligibility": (
            "completed benchmark with timing and payload metrics; preferred pool has no stalls, "
            "actual/requested FPS >= 0.95, and estimated missing ratio <= 1%"
        ),
    }
    if not candidates:
        return {
            "profile": profile,
            "algorithm": algorithm,
            "status": "UNKNOWN",
            "reason": "no completed benchmark contains both timing and payload metrics",
            "categories": {},
            "recommended_cv_mode": None,
        }

    stable = tuple(
        item
        for item in candidates
        if item.stalls == 0
        and item.fps_ratio >= 0.95
        and item.missing_ratio <= 0.01
    )
    pool = stable or candidates
    detail = max(candidates, key=lambda item: (item.pixels, item.actual_fps))
    temporal = max(candidates, key=lambda item: (item.actual_fps, item.pixels))
    bandwidth = max(
        candidates,
        key=lambda item: (item.bandwidth_efficiency, item.actual_fps),
    )
    stability = min(
        candidates,
        key=lambda item: (
            item.stalls,
            item.missing_ratio,
            item.jitter_seconds,
            -item.actual_fps,
        ),
    )
    storage = min(
        candidates, key=lambda item: (item.bytes_per_second, -item.actual_fps)
    )

    if profile == "motion-cv":
        recommended = max(
            pool,
            key=lambda item: (
                item.actual_fps,
                item.pixels,
                -item.jitter_seconds,
                -item.bytes_per_second,
            ),
        )
        priority = "stability eligibility → actual FPS → detail → jitter → payload rate"
    elif profile == "static-cv":
        recommended = max(
            pool,
            key=lambda item: (
                item.pixels,
                -item.jitter_seconds,
                -item.bytes_per_second,
                item.actual_fps,
            ),
        )
        priority = "stability eligibility → detail → jitter → payload rate → actual FPS"
    elif profile == "low-bandwidth":
        recommended = max(
            pool,
            key=lambda item: (
                item.bandwidth_efficiency,
                -item.bytes_per_second,
                item.actual_fps,
            ),
        )
        priority = "stability eligibility → delivered pixel-rate per payload byte → payload rate"
    else:
        recommended = min(
            pool,
            key=lambda item: (
                item.bytes_per_second,
                item.jitter_seconds,
                -item.actual_fps,
                -item.pixels,
            ),
        )
        priority = "stability eligibility → payload rate → jitter → actual FPS → detail"

    return {
        "profile": profile,
        "algorithm": algorithm,
        "status": "SUPPORTED",
        "stable_candidate_count": len(stable),
        "candidate_count": len(candidates),
        "categories": {
            "best_image_detail": detail.summary(),
            "best_temporal_resolution": temporal.summary(),
            "best_bandwidth_efficiency": {
                **bandwidth.summary(),
                "delivered_pixel_samples_per_payload_byte": bandwidth.bandwidth_efficiency,
            },
            "best_stability": stability.summary(),
            "best_storage_efficiency": storage.summary(),
        },
        "recommended_cv_mode": {
            **recommended.summary(),
            "profile_priority": priority,
            "used_relaxed_pool": not bool(stable),
        },
    }


def _from_result(index: int, result: BenchmarkResult) -> _Candidate | None:
    if (
        result.status is not EvidenceStatus.SUPPORTED
        or result.metadata.get("negotiation") == "mismatched"
        or result.timing is None
        or result.throughput is None
        or result.timing.actual_fps is None
    ):
        return None
    if result.negotiated_mode is not None and (
        result.negotiated_mode.width != result.request.width
        or result.negotiated_mode.height != result.request.height
    ):
        return None
    return _Candidate(
        index=index,
        device=result.request.device,
        width=result.request.width,
        height=result.request.height,
        fps_numerator=result.request.fps.numerator,
        fps_denominator=result.request.fps.denominator,
        pixel_format=result.request.pixel_format,
        actual_fps=result.timing.actual_fps,
        jitter_seconds=result.timing.jitter_seconds or 0.0,
        missing=result.timing.estimated_missing_frames,
        expected=result.timing.expected_frame_count,
        stalls=result.timing.stall_count,
        bytes_per_second=result.throughput.average_bytes_per_second,
    )


def _from_dict(index: int, value: dict[str, Any]) -> _Candidate | None:
    try:
        if value.get("status") != "SUPPORTED":
            return None
        metadata = value.get("metadata")
        if (
            isinstance(metadata, dict)
            and metadata.get("negotiation") == "mismatched"
        ):
            return None
        request = value["request"]
        negotiated = value.get("negotiated_mode")
        if isinstance(negotiated, dict) and (
            negotiated.get("width") != request.get("width")
            or negotiated.get("height") != request.get("height")
        ):
            return None
        timing = value["timing"]
        throughput = value["throughput"]
        fps = request["fps"]
        fps_numerator = int(fps["numerator"])
        fps_denominator = int(fps["denominator"])
        if fps_numerator <= 0 or fps_denominator <= 0:
            return None
        actual_fps = timing["actual_fps"]
        if actual_fps is None:
            return None
        return _Candidate(
            index=index,
            device=str(request["device"]),
            width=int(request["width"]),
            height=int(request["height"]),
            fps_numerator=fps_numerator,
            fps_denominator=fps_denominator,
            pixel_format=str(request["pixel_format"]),
            actual_fps=float(actual_fps),
            jitter_seconds=float(timing.get("interval_stddev_seconds") or 0.0),
            missing=int(timing["estimated_missing_frames"]),
            expected=int(timing["expected_frame_count"]),
            stalls=int(timing["stall_count"]),
            bytes_per_second=float(throughput["average_bytes_per_second"]),
        )
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None


def camera_config_from_recommendation(
    recommendation: dict[str, Any],
) -> dict[str, JsonValue]:
    """Create a future-recorder-neutral JSON camera configuration."""
    selected = recommendation.get("recommended_cv_mode")
    if not isinstance(selected, dict) or not isinstance(
        selected.get("mode"), dict
    ):
        raise ValueError("recommendation does not contain a usable CV mode")
    mode = selected["mode"]
    config = {
        "schema_version": "1.0.0",
        "camera": {"device": selected.get("device")},
        "capture": {
            "width": mode.get("width"),
            "height": mode.get("height"),
            "fps": mode.get("fps"),
            "pixel_format": mode.get("pixel_format"),
        },
        "controls": {},
        "qualification": {
            "profile": recommendation.get("profile"),
            "benchmark_index": selected.get("benchmark_index"),
        },
    }
    converted = to_json_value(config)
    assert isinstance(converted, dict)
    return converted
