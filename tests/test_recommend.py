from __future__ import annotations

from dataclasses import replace

from camprobe.metrics.throughput import calculate_throughput_metrics
from camprobe.metrics.timing import calculate_timing_metrics
from camprobe.models import (
    BenchmarkResult,
    CaptureMode,
    CaptureRequest,
    EvidenceStatus,
    PacketSample,
    Rational,
)
from camprobe.recommend import recommend_report, recommend_results


def benchmark(
    device: str,
    *,
    status: EvidenceStatus = EvidenceStatus.SUPPORTED,
    negotiation: str = "matched",
) -> BenchmarkResult:
    request = CaptureRequest(
        device=device,
        width=1280,
        height=720,
        fps=Rational(30),
        pixel_format="MJPG",
        duration_seconds=1,
    )
    packets = tuple(PacketSample(index / 30, 1000) for index in range(31))
    timing = calculate_timing_metrics(packets, request.fps)
    throughput = calculate_throughput_metrics(packets, 1.0)
    error = "CAPTURE_FAILED" if status is EvidenceStatus.FAILED else None
    return BenchmarkResult(
        request=request,
        status=status,
        packets=packets,
        negotiated_mode=request.mode,
        timing=timing,
        throughput=throughput,
        error=error,
        metadata={"negotiation": negotiation},
    )


def test_failed_benchmark_is_excluded_from_all_recommendation_categories() -> (
    None
):
    failed = benchmark("failed", status=EvidenceStatus.FAILED)
    good = benchmark("good")

    recommendation = recommend_results((failed, good))

    assert recommendation["status"] == "SUPPORTED"
    assert recommendation["candidate_count"] == 1
    assert recommendation["recommended_cv_mode"]["device"] == "good"
    categories = recommendation["categories"]
    assert all(category["device"] == "good" for category in categories.values())


def test_explicit_negotiation_mismatch_is_excluded_even_if_status_is_supported() -> (
    None
):
    mismatch = benchmark("mismatch", negotiation="mismatched")
    mismatch = replace(
        mismatch,
        negotiated_mode=CaptureMode(640, 480, Rational(15), "YUYV"),
    )
    good = benchmark("good")

    recommendation = recommend_results((mismatch, good))

    assert recommendation["candidate_count"] == 1
    assert recommendation["recommended_cv_mode"]["device"] == "good"


def test_serialized_report_excludes_failed_and_mismatched_rows() -> None:
    failed = benchmark("failed", status=EvidenceStatus.FAILED).to_dict()
    mismatch = benchmark("mismatch", negotiation="mismatched").to_dict()
    good = benchmark("good").to_dict()

    recommendation = recommend_report(
        {"benchmarks": [failed, mismatch, good]},
        profile="motion-cv",
    )

    assert recommendation["candidate_count"] == 1
    assert recommendation["recommended_cv_mode"]["device"] == "good"
    assert recommendation["recommended_cv_mode"]["benchmark_index"] == 2


def test_no_eligible_results_returns_auditable_unknown() -> None:
    recommendation = recommend_results(
        (benchmark("failed", status=EvidenceStatus.FAILED),)
    )

    assert recommendation["status"] == "UNKNOWN"
    assert recommendation["recommended_cv_mode"] is None
    assert recommendation["categories"] == {}
    assert recommendation["algorithm"]["opaque_score"] is False
