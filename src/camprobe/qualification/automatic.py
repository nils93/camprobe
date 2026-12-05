"""Automatic single- and dual-camera qualification orchestration."""

from __future__ import annotations

import math
import time
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TypeAlias

from camprobe.benchmarking.multi import MultiCameraResult, run_multi_camera
from camprobe.benchmarking.single import (
    CaptureProvider,
    run_benchmark,
)
from camprobe.capture.ffmpeg import FFmpegCapture
from camprobe.capture.recording import inspect_temporary_recording
from camprobe.devices.base import ProbeResult
from camprobe.errors import CamprobeError, CaptureError
from camprobe.models import (
    BenchmarkResult,
    CaptureRequest,
    EvidenceStatus,
    JsonValue,
    TimestampSource,
    to_json_value,
)
from camprobe.qualification.models import (
    AutomaticQualificationOutcome,
    CameraModePlan,
    ModeCandidate,
    QualificationPolicy,
    QualificationSummary,
    TemporaryClipEvidence,
)
from camprobe.qualification.planning import (
    candidate_role_score,
    compatible_mode_pair,
    plan_camera_modes,
)
from camprobe.recommend import recommend_results

CaptureFactory: TypeAlias = Callable[[], CaptureProvider]
RecordingInspector: TypeAlias = Callable[[Path], Mapping[str, JsonValue]]
ProgressCallback: TypeAlias = Callable[[str], None]


def run_automatic_qualification(
    probes: Sequence[ProbeResult],
    *,
    policy: QualificationPolicy,
    temp_parent: Path | None = None,
    capture_factory: CaptureFactory = FFmpegCapture,
    recording_inspector: RecordingInspector = inspect_temporary_recording,
    progress: ProgressCallback | None = None,
    scene_note: str | None = None,
) -> AutomaticQualificationOutcome:
    """Qualify selected modes and delete every temporary recording.

    Args:
        probes: One or two already selected and probed cameras.
        policy: Bounded selection, duration, concurrency, and size settings.
        temp_parent: Optional parent for a private temporary workspace.
        capture_factory: Isolated capture provider factory.
        recording_inspector: Structural temporary-file validation boundary.
        progress: Optional user-facing progress callback.
        scene_note: Optional lighting and motion conditions for the report.

    Returns:
        Flat benchmarks, multi-camera evidence, recommendations, and a
        report-facing qualification summary.

    Raises:
        ValueError: If the camera selection or policy is inconsistent.
        CaptureError: If a temporary recording cannot be deleted.
    """
    probe_tuple = tuple(probes)
    _validate_probes(probe_tuple, policy)
    plans = tuple(plan_camera_modes(probe, policy) for probe in probe_tuple)
    warnings = [warning for plan in plans for warning in plan.warnings]
    individual_results: list[BenchmarkResult] = []
    multi_runs: list[MultiCameraResult] = []
    clip_evidence: list[TemporaryClipEvidence] = []
    individual_trials: list[Mapping[str, JsonValue]] = []
    concurrent_trials: list[Mapping[str, JsonValue]] = []
    successful: dict[
        str,
        list[tuple[ModeCandidate, BenchmarkResult]],
    ] = defaultdict(list)

    workspace_parent = _validated_temp_parent(temp_parent)
    with TemporaryDirectory(
        prefix="camprobe-qualification-",
        dir=workspace_parent,
    ) as workspace_text:
        workspace = Path(workspace_text)
        benchmark_index = 0
        for camera_index, (probe, plan) in enumerate(
            zip(probe_tuple, plans, strict=True),
            start=1,
        ):
            for mode_index, candidate in enumerate(plan.selected, start=1):
                trial_id = f"single-{camera_index}-{mode_index:02d}"
                _notify(
                    progress,
                    _progress_message(
                        trial_id,
                        probe.device.name,
                        candidate,
                        policy,
                    ),
                )
                output_path = workspace / f"{trial_id}.nut"
                result, evidence = _run_individual_trial(
                    trial_id=trial_id,
                    probe=probe,
                    candidate=candidate,
                    policy=policy,
                    output_path=output_path,
                    workspace=workspace,
                    capture_factory=capture_factory,
                    recording_inspector=recording_inspector,
                    scene_note=scene_note,
                )
                individual_results.append(result)
                clip_evidence.append(evidence)
                individual_trials.append(
                    {
                        "trial_id": trial_id,
                        "benchmark_index": benchmark_index,
                        "device": probe.device.identifier,
                        "mode": to_json_value(candidate.mode),
                        "candidate_origin": candidate.origin.value,
                        "selection_reason": candidate.selection_reason,
                    }
                )
                benchmark_index += 1
                if (
                    result.status is EvidenceStatus.SUPPORTED
                    and evidence.status is EvidenceStatus.SUPPORTED
                ):
                    successful[probe.device.identifier].append(
                        (candidate, result)
                    )

        if len(probe_tuple) == 2:
            pairs = _plan_concurrent_pairs(
                probe_tuple,
                successful,
                policy,
            )
            for round_index, (strategy, candidates) in enumerate(
                pairs,
                start=1,
            ):
                trial_id = f"concurrent-{round_index:02d}"
                _notify(
                    progress,
                    _pair_progress_message(
                        trial_id,
                        strategy,
                        candidates,
                        policy,
                    ),
                )
                run, evidence_items = _run_concurrent_trial(
                    trial_id=trial_id,
                    strategy=strategy,
                    probes=probe_tuple,
                    candidates=candidates,
                    policy=policy,
                    workspace=workspace,
                    capture_factory=capture_factory,
                    recording_inspector=recording_inspector,
                    scene_note=scene_note,
                )
                multi_runs.append(run)
                clip_evidence.extend(evidence_items)
                indices = list(
                    range(
                        benchmark_index,
                        benchmark_index + len(run.concurrent),
                    )
                )
                benchmark_index += len(run.concurrent)
                concurrent_trials.append(
                    {
                        "trial_id": trial_id,
                        "strategy": strategy,
                        "benchmark_indices": indices,
                        "result": run.result,
                        "requested_modes": [
                            to_json_value(candidate.mode)
                            for candidate in candidates
                        ],
                    }
                )

    concurrent_results = tuple(
        result for run in multi_runs for result in run.concurrent
    )
    all_results = (*individual_results, *concurrent_results)
    recommendations = _build_recommendations(
        probe_tuple,
        tuple(individual_results),
        tuple(multi_runs),
    )
    summary = QualificationSummary(
        status=_qualification_status(
            all_results,
            clip_evidence,
            plans,
            multi_runs,
        ),
        policy=policy,
        camera_plans=plans,
        individual_trials=tuple(individual_trials),
        concurrent_trials=tuple(concurrent_trials),
        temporary_clips=tuple(clip_evidence),
        counts=_qualification_counts(all_results, clip_evidence, plans),
        warnings=tuple(dict.fromkeys(warnings)),
    )
    return AutomaticQualificationOutcome(
        summary=summary,
        benchmarks=tuple(all_results),
        multi_camera_runs=tuple(multi_runs),
        recommendations=recommendations,
    )


def _run_individual_trial(
    *,
    trial_id: str,
    probe: ProbeResult,
    candidate: ModeCandidate,
    policy: QualificationPolicy,
    output_path: Path,
    workspace: Path,
    capture_factory: CaptureFactory,
    recording_inspector: RecordingInspector,
    scene_note: str | None,
) -> tuple[BenchmarkResult, TemporaryClipEvidence]:
    request = _capture_request(
        probe,
        candidate,
        policy,
    )
    try:
        result = run_benchmark(
            request,
            capture=capture_factory(),
            warmup_seconds=policy.warmup_seconds,
            retain_packets=False,
            temporary_output_path=output_path,
            temporary_output_max_bytes=policy.max_temp_bytes_per_clip,
            temporary_output_duration_seconds=(policy.validation_clip_seconds),
        )
    except (CamprobeError, OSError) as exc:
        result = _failed_result(
            request,
            "AUTOMATIC_CAPTURE_ERROR",
            _safe_error(exc, workspace),
        )
    evidence = _inspect_and_delete(
        recording_id=trial_id,
        phase="individual",
        device=probe.device.identifier,
        candidate=candidate,
        policy=policy,
        output_path=output_path,
        recording_inspector=recording_inspector,
    )
    return (
        _with_automatic_metadata(
            result,
            trial_id=trial_id,
            phase="individual",
            candidate=candidate,
            evidence=evidence,
            workspace=workspace,
            scene_note=scene_note,
        ),
        evidence,
    )


def _run_concurrent_trial(
    *,
    trial_id: str,
    strategy: str,
    probes: tuple[ProbeResult, ProbeResult],
    candidates: tuple[ModeCandidate, ModeCandidate],
    policy: QualificationPolicy,
    workspace: Path,
    capture_factory: CaptureFactory,
    recording_inspector: RecordingInspector,
    scene_note: str | None,
) -> tuple[MultiCameraResult, tuple[TemporaryClipEvidence, ...]]:
    requests = tuple(
        _capture_request(probe, candidate, policy)
        for probe, candidate in zip(probes, candidates, strict=True)
    )
    output_paths = {
        request.device: workspace / f"{trial_id}-{index}.nut"
        for index, request in enumerate(requests, start=1)
    }
    try:
        run = run_multi_camera(
            requests,
            warmup_seconds=policy.warmup_seconds,
            run_baseline=False,
            capture_factory=capture_factory,
            output_paths=output_paths,
            output_max_bytes=policy.max_temp_bytes_per_clip,
            output_duration_seconds=policy.validation_clip_seconds,
        )
    except (CamprobeError, OSError) as exc:
        safe_error = _safe_error(exc, workspace)
        failed_results = tuple(
            _failed_result(
                request,
                "AUTOMATIC_CONCURRENT_CAPTURE_ERROR",
                safe_error,
            )
            for request in requests
        )
        run = _failed_multi_result(failed_results, safe_error)

    evidence_items = tuple(
        _inspect_and_delete(
            recording_id=f"{trial_id}-{index}",
            phase="concurrent",
            device=probe.device.identifier,
            candidate=candidate,
            policy=policy,
            output_path=output_paths[probe.device.identifier],
            recording_inspector=recording_inspector,
        )
        for index, (probe, candidate) in enumerate(
            zip(probes, candidates, strict=True),
            start=1,
        )
    )
    updated_results = tuple(
        _with_automatic_metadata(
            result,
            trial_id=trial_id,
            phase="concurrent",
            candidate=candidate,
            evidence=evidence,
            workspace=workspace,
            scene_note=scene_note,
            strategy=strategy,
        )
        for result, candidate, evidence in zip(
            run.concurrent,
            candidates,
            evidence_items,
            strict=True,
        )
    )
    return replace(run, concurrent=updated_results), evidence_items


def _inspect_and_delete(
    *,
    recording_id: str,
    phase: str,
    device: str,
    candidate: ModeCandidate,
    policy: QualificationPolicy,
    output_path: Path,
    recording_inspector: RecordingInspector,
) -> TemporaryClipEvidence:
    try:
        inspection = dict(recording_inspector(output_path))
    except (CamprobeError, OSError, TypeError, ValueError) as exc:
        inspection = {
            "status": "FAILED",
            "reason": (
                "temporary recording inspection failed: "
                f"{_safe_error(exc, output_path.parent)}"
            ),
            "size_bytes": _file_size(output_path),
        }
    inspection = _validate_clip_duration(
        inspection,
        candidate=candidate,
        policy=policy,
    )
    bytes_written = _file_size(output_path)
    recording_status = (
        EvidenceStatus.SUPPORTED
        if inspection.get("status") == "SUPPORTED" and bytes_written > 0
        else EvidenceStatus.FAILED
    )
    try:
        output_path.unlink(missing_ok=True)
    except OSError as exc:
        raise CaptureError(
            f"Could not delete temporary recording {output_path}: {exc}"
        ) from exc
    cleanup_status = (
        EvidenceStatus.SUPPORTED
        if not output_path.exists()
        else EvidenceStatus.FAILED
    )
    return TemporaryClipEvidence(
        recording_id=recording_id,
        phase=phase,
        device=device,
        mode=candidate.mode,
        configured_total_seconds=policy.validation_clip_seconds,
        stream_copy=True,
        container="nut",
        status=recording_status,
        bytes_written=bytes_written,
        ffprobe=inspection,
        retained=False,
        cleanup_status=cleanup_status,
    )


def _with_automatic_metadata(
    result: BenchmarkResult,
    *,
    trial_id: str,
    phase: str,
    candidate: ModeCandidate,
    evidence: TemporaryClipEvidence,
    workspace: Path,
    scene_note: str | None,
    strategy: str | None = None,
) -> BenchmarkResult:
    automatic: dict[str, JsonValue] = {
        "trial_id": trial_id,
        "phase": phase,
        "candidate_origin": candidate.origin.value,
        "combination_status_before_capture": (
            candidate.combination_status.value
        ),
        "selection_reason": candidate.selection_reason,
        "temporary_clip": to_json_value(evidence),
    }
    if strategy is not None:
        automatic["pair_strategy"] = strategy
    metadata = {
        **_sanitized_metadata(result.metadata, workspace),
        "automatic": automatic,
    }
    if scene_note:
        metadata["scene_note"] = scene_note
    return replace(result, metadata=metadata)


def _capture_request(
    probe: ProbeResult,
    candidate: ModeCandidate,
    policy: QualificationPolicy,
) -> CaptureRequest:
    mode = candidate.mode
    selector = probe.device.metadata.get("capture_selector")
    return CaptureRequest(
        device=probe.device.identifier,
        width=mode.width,
        height=mode.height,
        fps=mode.fps,
        pixel_format=mode.pixel_format,
        duration_seconds=policy.measurement_seconds,
        capture_selector=selector if isinstance(selector, str) else None,
    )


def _failed_result(
    request: CaptureRequest,
    error_code: str,
    detail: str,
) -> BenchmarkResult:
    return BenchmarkResult(
        request=request,
        status=EvidenceStatus.FAILED,
        timestamp_source=TimestampSource.UNKNOWN,
        started_at_utc=datetime.now(UTC),
        elapsed_seconds=0.0,
        error=error_code,
        metadata={
            "result": "failed",
            "negotiation": "unknown",
            "automatic_error_detail": detail,
        },
    )


def _failed_multi_result(
    results: tuple[BenchmarkResult, ...],
    detail: str,
) -> MultiCameraResult:
    return MultiCameraResult(
        result="failed",
        coordinator_epoch_monotonic_ns=time.monotonic_ns(),
        concurrent=results,
        baseline=(),
        total_observed_payload_bytes_per_second=None,
        first_observed_offsets_ms=tuple(
            {
                "device": result.request.device,
                "offset_ms": None,
                "status": "UNKNOWN",
            }
            for result in results
        ),
        baseline_comparison=(),
        synchronization={
            "status": "UNKNOWN",
            "claim": "none",
            "timestamp_clock_commonality": "not established",
            "relative_drift": None,
        },
        warnings=(
            f"Concurrent trial could not start or complete: {detail}",
            "Independent cameras are not synchronized.",
        ),
    )


def _plan_concurrent_pairs(
    probes: tuple[ProbeResult, ProbeResult],
    successful: Mapping[
        str,
        Sequence[tuple[ModeCandidate, BenchmarkResult]],
    ],
    policy: QualificationPolicy,
) -> tuple[
    tuple[str, tuple[ModeCandidate, ModeCandidate]],
    ...,
]:
    first = tuple(successful.get(probes[0].device.identifier, ()))
    second = tuple(successful.get(probes[1].device.identifier, ()))
    if not first or not second:
        return ()

    compatible = [
        (first_candidate, second_candidate)
        for first_candidate, _ in first
        for second_candidate, _ in second
        if compatible_mode_pair(first_candidate, second_candidate)
    ]
    planned: list[tuple[str, tuple[ModeCandidate, ModeCandidate]]] = []
    seen: set[tuple[tuple[object, ...], tuple[object, ...]]] = set()
    for role in ("balanced", "detail", "motion"):
        if compatible:
            pair = min(
                compatible,
                key=lambda items: (
                    candidate_role_score(items[0], role),
                    candidate_role_score(items[1], role),
                ),
            )
            strategy = f"{role}_compatible"
        else:
            pair = (
                min(
                    (candidate for candidate, _ in first),
                    key=lambda item: candidate_role_score(item, role),
                ),
                min(
                    (candidate for candidate, _ in second),
                    key=lambda item: candidate_role_score(item, role),
                ),
            )
            strategy = f"{role}_heterogeneous"
        key = (_candidate_key(pair[0]), _candidate_key(pair[1]))
        if key in seen:
            continue
        seen.add(key)
        planned.append((strategy, pair))
        if len(planned) >= policy.max_concurrent_trials:
            break
    return tuple(planned)


def _build_recommendations(
    probes: tuple[ProbeResult, ...],
    individual: tuple[BenchmarkResult, ...],
    multi_runs: tuple[MultiCameraResult, ...],
) -> Mapping[str, JsonValue]:
    per_device = {
        probe.device.identifier: recommend_results(
            tuple(
                result
                for result in individual
                if result.request.device == probe.device.identifier
                and _qualified_result_eligible(result)
            ),
            profile="motion-cv",
        )
        for probe in probes
    }
    if len(probes) == 1:
        base = dict(per_device[probes[0].device.identifier])
        base["per_device"] = to_json_value(per_device)
        converted = to_json_value(base)
        assert isinstance(converted, dict)
        return converted

    concurrent = tuple(
        result
        for run in multi_runs
        for result in run.concurrent
        if _qualified_result_eligible(result)
    )
    base = recommend_results(
        concurrent,
        profile="multi-camera",
    )
    base["per_device"] = to_json_value(per_device)
    base["recommended_pair"] = _recommend_pair(multi_runs)
    converted = to_json_value(base)
    assert isinstance(converted, dict)
    return converted


def _recommend_pair(
    runs: Sequence[MultiCameraResult],
) -> dict[str, JsonValue]:
    candidates: list[
        tuple[
            tuple[float, ...],
            MultiCameraResult,
            dict[str, JsonValue],
        ]
    ] = []
    for run in runs:
        if len(run.concurrent) != 2:
            continue
        if not all(
            _qualified_result_eligible(result) for result in run.concurrent
        ):
            continue
        timing = [result.timing for result in run.concurrent]
        throughput = [result.throughput for result in run.concurrent]
        if any(item is None for item in timing + throughput):
            continue
        actual_fps = [
            item.actual_fps
            for item in timing
            if item is not None and item.actual_fps is not None
        ]
        if len(actual_fps) != 2:
            continue
        jitter = [
            item.interval_stddev_seconds or 0.0
            for item in timing
            if item is not None
        ]
        missing_ratios = [
            (
                item.estimated_missing_frames / item.expected_frame_count
                if item.expected_frame_count
                else 1.0
            )
            for item in timing
            if item is not None
        ]
        stalls = sum(item.stall_count for item in timing if item is not None)
        total_payload = sum(
            item.average_bytes_per_second
            for item in throughput
            if item is not None
        )
        minimum_pixels = min(
            result.request.width * result.request.height
            for result in run.concurrent
        )
        stable = (
            stalls == 0
            and max(missing_ratios) <= 0.01
            and all(
                actual / result.request.fps.as_float() >= 0.95
                for actual, result in zip(
                    actual_fps,
                    run.concurrent,
                    strict=True,
                )
            )
        )
        summary: dict[str, JsonValue] = {
            "trial_id": _trial_id(run.concurrent[0]),
            "stable": stable,
            "mode_by_device": [
                {
                    "device": result.request.device,
                    "mode": to_json_value(result.request.mode),
                    "actual_fps": result.timing.actual_fps
                    if result.timing
                    else None,
                }
                for result in run.concurrent
            ],
            "worst_actual_fps": min(actual_fps),
            "worst_jitter_seconds": max(jitter),
            "worst_missing_ratio": max(missing_ratios),
            "total_stalls": stalls,
            "minimum_pixels": minimum_pixels,
            "total_payload_bytes_per_second": total_payload,
        }
        score = (
            0.0 if stable else 1.0,
            total_payload,
            max(jitter),
            -min(actual_fps),
            -float(minimum_pixels),
        )
        candidates.append((score, run, summary))

    if not candidates:
        return {
            "status": "UNKNOWN",
            "reason": (
                "no concurrent trial has two supported, negotiated, "
                "structurally validated temporary clips"
            ),
            "algorithm": {
                "type": "pairwise_lexicographic",
                "opaque_score": False,
            },
            "selection": None,
        }
    _, _, summary = min(candidates, key=lambda item: item[0])
    return {
        "status": "SUPPORTED",
        "algorithm": {
            "type": "pairwise_lexicographic",
            "opaque_score": False,
            "priority": (
                "both-camera stability eligibility → combined payload → "
                "worst jitter → worst actual FPS → minimum detail"
            ),
        },
        "candidate_count": len(candidates),
        "selection": summary,
    }


def _qualified_result_eligible(result: BenchmarkResult) -> bool:
    """Whether metrics and deleted clip evidence support a recommendation."""
    automatic = result.metadata.get("automatic")
    if not isinstance(automatic, Mapping):
        return False
    temporary = automatic.get("temporary_clip")
    return (
        result.status is EvidenceStatus.SUPPORTED
        and result.metadata.get("negotiation") != "mismatched"
        and isinstance(temporary, Mapping)
        and temporary.get("status") == "SUPPORTED"
        and temporary.get("cleanup_status") == "SUPPORTED"
    )


def _qualification_status(
    results: Sequence[BenchmarkResult],
    clips: Sequence[TemporaryClipEvidence],
    plans: Sequence[CameraModePlan],
    multi_runs: Sequence[MultiCameraResult],
) -> str:
    supported = sum(
        result.status is EvidenceStatus.SUPPORTED for result in results
    )
    valid_clips = sum(
        clip.status is EvidenceStatus.SUPPORTED
        and clip.cleanup_status is EvidenceStatus.SUPPORTED
        for clip in clips
    )
    plan_coverage = bool(plans) and all(plan.selected for plan in plans)
    concurrent_coverage = len(plans) == 1 or bool(multi_runs)
    target_coverage = all(
        _plan_target_coverage_complete(plan) for plan in plans
    )
    clip_coverage = len(clips) == len(results)
    if (
        results
        and plan_coverage
        and concurrent_coverage
        and target_coverage
        and clip_coverage
        and supported == len(results)
        and valid_clips == len(clips)
    ):
        return "completed"
    empirical_unknown = clip_coverage and any(
        result.status is EvidenceStatus.UNKNOWN
        and result.timing is not None
        and result.throughput is not None
        and clip.status is EvidenceStatus.SUPPORTED
        and clip.cleanup_status is EvidenceStatus.SUPPORTED
        for result, clip in zip(results, clips, strict=True)
    )
    if supported or empirical_unknown:
        return "partial"
    return "failed"


def _qualification_counts(
    results: Sequence[BenchmarkResult],
    clips: Sequence[TemporaryClipEvidence],
    plans: Sequence[CameraModePlan],
) -> Mapping[str, JsonValue]:
    return {
        "attempted_benchmarks": len(results),
        "supported_benchmarks": sum(
            result.status is EvidenceStatus.SUPPORTED for result in results
        ),
        "unknown_benchmarks": sum(
            result.status is EvidenceStatus.UNKNOWN for result in results
        ),
        "failed_benchmarks": sum(
            result.status is EvidenceStatus.FAILED for result in results
        ),
        "validated_temporary_clips": sum(
            clip.status is EvidenceStatus.SUPPORTED for clip in clips
        ),
        "failed_temporary_clips": sum(
            clip.status is EvidenceStatus.FAILED for clip in clips
        ),
        "retained_temporary_clips": sum(clip.retained for clip in clips),
        "budget_skipped_candidates": sum(
            int(plan.skipped_summary.get("temporary_clip_budget", 0))
            for plan in plans
        ),
        "requested_target_resolutions": sum(
            _plan_target_resolution_count(plan, "requested") for plan in plans
        ),
        "selected_target_resolutions": sum(
            _plan_target_resolution_count(plan, "selected") for plan in plans
        ),
    }


def _plan_target_coverage_complete(plan: CameraModePlan) -> bool:
    """Whether an optional standard-resolution profile was fully covered."""
    coverage = plan.skipped_summary.get("target_resolution_coverage")
    return not isinstance(coverage, Mapping) or coverage.get("status") == (
        "SUPPORTED"
    )


def _plan_target_resolution_count(
    plan: CameraModePlan,
    key: str,
) -> int:
    """Count one target-coverage list without trusting report-shaped data."""
    coverage = plan.skipped_summary.get("target_resolution_coverage")
    if not isinstance(coverage, Mapping):
        return 0
    value = coverage.get(key)
    return len(value) if isinstance(value, list) else 0


def _validate_probes(
    probes: tuple[ProbeResult, ...],
    policy: QualificationPolicy,
) -> None:
    if len(probes) != policy.camera_count:
        raise ValueError("number of probes must equal policy.camera_count")
    identifiers = [probe.device.identifier for probe in probes]
    if len(set(identifiers)) != len(identifiers):
        raise ValueError("each camera selector must be unique")
    nodes = [set(probe.device.nodes) for probe in probes]
    if len(nodes) == 2 and nodes[0] & nodes[1]:
        raise ValueError(
            "two-camera qualification requires distinct physical devices"
        )
    physical_ids = [
        probe.device.physical_id.value
        for probe in probes
        if probe.device.physical_id.status is EvidenceStatus.SUPPORTED
    ]
    if len(physical_ids) != len(set(physical_ids)):
        raise ValueError("two selectors resolve to the same physical camera")


def _validated_temp_parent(path: Path | None) -> str | None:
    if path is None:
        return None
    parent = path.expanduser().resolve()
    if not parent.is_dir():
        raise ValueError(f"temporary parent is not a directory: {parent}")
    return str(parent)


def _safe_error(error: BaseException, workspace: Path) -> str:
    return str(error).replace(str(workspace), "<temporary-workspace>")


def _validate_clip_duration(
    inspection: Mapping[str, JsonValue],
    *,
    candidate: ModeCandidate,
    policy: QualificationPolicy,
) -> dict[str, JsonValue]:
    """Require ffprobe duration evidence close to the configured clip length."""
    result = dict(inspection)
    if result.get("status") != "SUPPORTED":
        return result
    duration = result.get("duration_seconds")
    expected = policy.validation_clip_seconds
    frame_seconds = 1.0 / candidate.mode.fps.as_float()
    tolerance = max(0.15, 2.0 * frame_seconds)
    duration_validation: dict[str, JsonValue] = {
        "status": "FAILED",
        "expected_seconds": expected,
        "tolerance_seconds": tolerance,
    }
    result["duration_validation"] = duration_validation
    if (
        isinstance(duration, bool)
        or not isinstance(duration, (int, float))
        or not math.isfinite(duration)
    ):
        result["duration_seconds"] = None
        duration_validation["observed_seconds"] = None
        result["status"] = "FAILED"
        result["reason"] = (
            "ffprobe did not report a finite temporary clip duration"
        )
        return result
    duration_validation["observed_seconds"] = duration
    if abs(float(duration) - expected) > tolerance:
        result["status"] = "FAILED"
        result["reason"] = (
            "temporary clip duration did not match the configured total "
            f"within {tolerance:.3f} seconds"
        )
        return result
    duration_validation["status"] = "SUPPORTED"
    return result


def _sanitized_metadata(
    metadata: Mapping[str, JsonValue],
    workspace: Path,
) -> dict[str, JsonValue]:
    """Remove the private workspace path from nested result metadata."""
    return {
        key: _sanitize_json_value(value, workspace)
        for key, value in metadata.items()
    }


def _sanitize_json_value(value: JsonValue, workspace: Path) -> JsonValue:
    """Replace private workspace paths recursively in one JSON value."""
    if isinstance(value, str):
        return value.replace(str(workspace), "<temporary-workspace>")
    if isinstance(value, list):
        return [_sanitize_json_value(item, workspace) for item in value]
    if isinstance(value, Mapping):
        return {
            str(key): _sanitize_json_value(item, workspace)
            for key, item in value.items()
        }
    return value


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _candidate_key(candidate: ModeCandidate) -> tuple[object, ...]:
    mode = candidate.mode
    return (
        mode.pixel_format.casefold(),
        mode.width,
        mode.height,
        mode.fps.numerator,
        mode.fps.denominator,
    )


def _trial_id(result: BenchmarkResult) -> str | None:
    automatic = result.metadata.get("automatic")
    value = (
        automatic.get("trial_id") if isinstance(automatic, Mapping) else None
    )
    return value if isinstance(value, str) else None


def _notify(
    callback: ProgressCallback | None,
    message: str,
) -> None:
    if callback is not None:
        callback(message)


def _progress_message(
    trial_id: str,
    camera_name: str,
    candidate: ModeCandidate,
    policy: QualificationPolicy,
) -> str:
    mode = candidate.mode
    return (
        f"{trial_id}: {camera_name} — {mode.pixel_format} "
        f"{mode.width}x{mode.height} @ {mode.fps}, "
        f"{policy.clip_duration_seconds:g}s benchmark + "
        f"{policy.validation_clip_seconds:g}s temporary validation clip"
    )


def _pair_progress_message(
    trial_id: str,
    strategy: str,
    candidates: tuple[ModeCandidate, ModeCandidate],
    policy: QualificationPolicy,
) -> str:
    mode_text = " + ".join(
        f"{candidate.mode.pixel_format} "
        f"{candidate.mode.width}x{candidate.mode.height}"
        f"@{candidate.mode.fps}"
        for candidate in candidates
    )
    return (
        f"{trial_id}: {strategy} — {mode_text}, "
        f"{policy.clip_duration_seconds:g}s concurrent benchmark + "
        f"{policy.validation_clip_seconds:g}s temporary validation clips"
    )
