"""Pure capability extraction and bounded automatic mode selection."""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
from typing import Any

from camprobe.devices.base import ProbeResult
from camprobe.metrics.throughput import estimate_raw_payload
from camprobe.models import CaptureMode, EvidenceStatus, JsonValue, Rational
from camprobe.qualification.models import (
    CameraModePlan,
    CandidateOrigin,
    ModeCandidate,
    QualificationPolicy,
)

_RESOLUTION_ANCHORS = (
    (640, 480),
    (1280, 720),
    (1920, 1080),
    (2560, 1440),
    (3840, 2160),
)
_FPS_ANCHORS = (
    Rational(15),
    Rational(24),
    Rational(25),
    Rational(30_000, 1_001),
    Rational(30),
    Rational(50),
    Rational(60_000, 1_001),
    Rational(60),
    Rational(120),
)
_FORMAT_ORDER = {
    "MJPEG": 0,
    "H264": 1,
    "HEVC": 2,
    "NV12": 3,
    "YUYV422": 4,
    "UYVY422": 5,
    "BGRA": 6,
    "BGR0": 7,
    "0RGB": 8,
}
_CLIP_STORAGE_MARGIN = 1.10
# FFmpeg sizes AVFoundation packets from the Core Video allocation rather than
# only the active image bytes. This is a conservative planning envelope, not a
# hard bound; the capture watchdog still enforces the configured byte limit.
_AVFOUNDATION_RAW_STORAGE_BYTES_PER_PIXEL = 4
_MOTION_TARGET_RESOLUTIONS = frozenset({(1280, 720), (1920, 1080)})


def select_candidate_modes(
    probe: ProbeResult,
    *,
    max_modes: int = 8,
    clip_duration_seconds: float = 10.0,
    validation_clip_seconds: float = 1.0,
    max_temp_bytes_per_clip: int = 2_000_000_000,
    target_resolutions: tuple[tuple[int, int], ...] | None = None,
) -> tuple[ModeCandidate, ...]:
    """Extract and select a bounded, diverse set of empirical modes.

    Args:
        probe: Read-only capability evidence for one camera.
        max_modes: Maximum number of returned candidates.
        clip_duration_seconds: Total benchmark duration.
        validation_clip_seconds: Prefix duration written to a temporary file.
        max_temp_bytes_per_clip: Temporary-output planning and hard size limit.
        target_resolutions: Optional exact resolution profile. ``None`` keeps
            all advertised dimensions eligible.

    Returns:
        Deterministically ordered candidates with selection reasons.
    """
    policy = QualificationPolicy(
        camera_count=1,
        clip_duration_seconds=clip_duration_seconds,
        validation_clip_seconds=validation_clip_seconds,
        max_modes_per_camera=max_modes,
        max_temp_bytes_per_clip=max_temp_bytes_per_clip,
        target_resolutions=target_resolutions,
    )
    return plan_camera_modes(probe, policy).selected


def plan_camera_modes(
    probe: ProbeResult,
    policy: QualificationPolicy,
) -> CameraModePlan:
    """Build one reportable device plan from capability evidence.

    Args:
        probe: Camera capability probe.
        policy: Automatic qualification limits.

    Returns:
        Selected candidates plus aggregate skip evidence.
    """
    candidates = extract_mode_candidates(
        probe,
        clip_duration_seconds=policy.clip_duration_seconds,
        temporary_clip_duration_seconds=policy.validation_clip_seconds,
    )
    resolution_eligible = _resolution_candidates(
        candidates,
        policy.target_resolutions,
    )
    rate_eligible = (
        tuple(
            candidate
            for candidate in resolution_eligible
            if _is_standard_target_mode(candidate)
        )
        if policy.target_resolutions is not None
        else resolution_eligible
    )
    budget_eligible = tuple(
        candidate
        for candidate in rate_eligible
        if candidate.temporary_clip_budget_bytes is None
        or candidate.temporary_clip_budget_bytes
        <= policy.max_temp_bytes_per_clip
    )
    budget_skipped = len(rate_eligible) - len(budget_eligible)
    selected = (
        _select_target_matrix(
            budget_eligible,
            policy.max_modes_per_camera,
            policy.target_resolutions,
        )
        if policy.target_resolutions is not None
        else _select_diverse(
            budget_eligible,
            policy.max_modes_per_camera,
        )
    )
    coverage = _target_coverage(
        candidates=candidates,
        rate_eligible=rate_eligible,
        budget_eligible=budget_eligible,
        selected=selected,
        targets=policy.target_resolutions,
    )
    warnings: list[str] = []
    if probe.capabilities.status is not EvidenceStatus.SUPPORTED:
        warnings.append(
            "Automatic qualification requires supported capability evidence; "
            f"probe status was {probe.capabilities.status.value}."
        )
    if not candidates:
        warnings.append("No safe automatic mode candidates were available.")
    elif policy.target_resolutions is not None and not rate_eligible:
        warnings.append(
            "None of the requested standard resolution/FPS targets was "
            "advertised; no legacy resolution was selected automatically."
        )
    elif not budget_eligible:
        warnings.append(
            "All automatic mode candidates exceeded the temporary clip "
            f"budget of {policy.max_temp_bytes_per_clip} bytes; "
            f"{budget_skipped} candidate(s) were skipped."
        )
    elif budget_skipped:
        warnings.append(
            f"{budget_skipped} automatic mode candidate(s) were skipped "
            "before capture because the conservative temporary-output "
            f"estimate exceeded {policy.max_temp_bytes_per_clip} bytes; "
            "budget skips are not camera failures."
        )
    if coverage is not None and coverage["status"] != "SUPPORTED":
        missing = _resolution_list_text(coverage["missing"])
        unavailable = _resolution_list_text(coverage["unavailable_at_30_fps"])
        budget_limited = _resolution_list_text(coverage["budget_limited"])
        limit_limited = _resolution_list_text(coverage["selection_limited"])
        mode_budget_limited = _mode_list_text(coverage["budget_limited_modes"])
        mode_limit_limited = _mode_list_text(
            coverage["selection_limited_modes"]
        )
        details = [
            text
            for text in (
                f"not advertised: {missing}" if missing else "",
                (
                    "without advertised 30 FPS: " + unavailable
                    if unavailable
                    else ""
                ),
                f"temporary-budget limited: {budget_limited}"
                if budget_limited
                else "",
                f"--max-modes limited: {limit_limited}"
                if limit_limited
                else "",
                f"temporary-budget limited modes: {mode_budget_limited}"
                if mode_budget_limited
                else "",
                f"--max-modes limited modes: {mode_limit_limited}"
                if mode_limit_limited
                else "",
            )
            if text
        ]
        warnings.append(
            "The requested standard-resolution coverage is incomplete"
            + (f" ({'; '.join(details)})." if details else ".")
        )
    return CameraModePlan(
        device=probe.device.identifier,
        discovered_candidate_count=len(candidates),
        selected=selected,
        skipped_summary={
            "resolution_filter": len(candidates) - len(resolution_eligible),
            "frame_rate_filter": len(resolution_eligible) - len(rate_eligible),
            "temporary_clip_budget": budget_skipped,
            "selection_limit": max(0, len(budget_eligible) - len(selected)),
            "target_resolution_coverage": coverage,
        },
        warnings=tuple(warnings),
    )


def extract_mode_candidates(
    probe: ProbeResult,
    *,
    clip_duration_seconds: float,
    temporary_clip_duration_seconds: float | None = None,
) -> tuple[ModeCandidate, ...]:
    """Extract Linux or macOS candidates without inventing support.

    Args:
        probe: Platform probe with capability evidence.
        clip_duration_seconds: Total benchmark duration for payload estimates.
        temporary_clip_duration_seconds: Prefix duration written for
            structural validation. Defaults to the benchmark duration for
            callers that do not opt into split output.

    Returns:
        Deduplicated candidates. macOS format combinations retain `UNKNOWN`
        validity until empirical capture succeeds.
    """
    values = probe.capabilities.value
    if (
        probe.capabilities.status is not EvidenceStatus.SUPPORTED
        or values is None
    ):
        return ()
    if any("fourcc" in item for item in values):
        candidates = _extract_v4l2(
            values,
            clip_duration_seconds,
            temporary_clip_duration_seconds or clip_duration_seconds,
        )
    else:
        candidates = _extract_avfoundation(
            values,
            clip_duration_seconds,
            temporary_clip_duration_seconds or clip_duration_seconds,
        )
    return _deduplicate(candidates)


def compatible_mode_pair(
    first: ModeCandidate,
    second: ModeCandidate,
) -> bool:
    """Whether two candidates form a comparable concurrent mode pair."""
    if (
        first.mode.width != second.mode.width
        or first.mode.height != second.mode.height
    ):
        return False
    if _normalized_format(first.mode.pixel_format) != _normalized_format(
        second.mode.pixel_format
    ):
        return False
    first_fps = first.mode.fps.as_float()
    second_fps = second.mode.fps.as_float()
    tolerance = max(first_fps, second_fps) * 0.01
    return abs(first_fps - second_fps) <= max(0.01, tolerance)


def candidate_role_score(
    candidate: ModeCandidate,
    role: str,
) -> tuple[float, ...]:
    """Return a deterministic ascending score for one planning role."""
    mode = candidate.mode
    pixels = mode.width * mode.height
    fps = mode.fps.as_float()
    format_rank = float(
        _FORMAT_ORDER.get(_normalized_format(mode.pixel_format), 50)
    )
    if role == "detail":
        fps_penalty = 0.0 if fps >= 25 else 1.0
        return fps_penalty, -float(pixels), -fps, format_rank
    if role == "motion":
        size_penalty = 0.0 if pixels >= 640 * 480 else 1.0
        return size_penalty, -fps, -float(pixels), format_rank
    if role == "compatibility":
        return (
            abs(pixels - 640 * 480) / (640 * 480),
            abs(fps - 30.0) / 30.0,
            format_rank,
        )
    return (
        abs(pixels - 1280 * 720) / (1280 * 720),
        abs(fps - 30.0) / 30.0,
        format_rank,
    )


def _extract_v4l2(
    capabilities: Sequence[Mapping[str, Any]],
    clip_duration_seconds: float,
    temporary_clip_duration_seconds: float,
) -> tuple[ModeCandidate, ...]:
    candidates: list[ModeCandidate] = []
    for pixel_format in capabilities:
        fourcc = pixel_format.get("fourcc")
        sizes = pixel_format.get("sizes")
        if not isinstance(fourcc, str) or not isinstance(sizes, list):
            continue
        compressed_value = pixel_format.get("compressed")
        compressed = (
            compressed_value if isinstance(compressed_value, bool) else None
        )
        for size in sizes:
            if not isinstance(size, Mapping):
                continue
            dimensions = _v4l2_dimensions(size)
            intervals = size.get("intervals")
            if not isinstance(intervals, list):
                continue
            frame_rates = _v4l2_frame_rates(intervals)
            for width, height, ranged_size in dimensions:
                for fps, ranged_interval in frame_rates:
                    origin = (
                        CandidateOrigin.ADVERTISED_RANGE
                        if ranged_size or ranged_interval
                        else CandidateOrigin.ADVERTISED_DISCRETE
                    )
                    candidates.append(
                        _candidate(
                            CaptureMode(
                                width=width,
                                height=height,
                                fps=fps,
                                pixel_format=fourcc,
                            ),
                            origin=origin,
                            combination_status=EvidenceStatus.SUPPORTED,
                            compressed=compressed,
                            clip_duration_seconds=clip_duration_seconds,
                            temporary_clip_duration_seconds=(
                                temporary_clip_duration_seconds
                            ),
                        )
                    )
    return tuple(candidates)


def _extract_avfoundation(
    capabilities: Sequence[Mapping[str, Any]],
    clip_duration_seconds: float,
    temporary_clip_duration_seconds: float,
) -> tuple[ModeCandidate, ...]:
    candidates: list[ModeCandidate] = []
    for capability in capabilities:
        width = capability.get("width")
        height = capability.get("height")
        rate = capability.get("frame_rate")
        delivered = capability.get("delivered_pixel_formats")
        if (
            not isinstance(width, int)
            or not isinstance(height, int)
            or not isinstance(rate, Mapping)
            or not isinstance(delivered, Mapping)
            or delivered.get("status") != "SUPPORTED"
        ):
            continue
        formats = delivered.get("value")
        if not isinstance(formats, list):
            continue
        frame_rates = _avfoundation_frame_rates(rate)
        for pixel_format in formats:
            if not isinstance(pixel_format, str):
                continue
            compression = _known_compression(pixel_format)
            for fps in frame_rates:
                candidates.append(
                    _candidate(
                        CaptureMode(
                            width=width,
                            height=height,
                            fps=fps,
                            pixel_format=pixel_format,
                        ),
                        origin=CandidateOrigin.EMPIRICAL_COMBINATION,
                        combination_status=EvidenceStatus.UNKNOWN,
                        compressed=compression,
                        clip_duration_seconds=clip_duration_seconds,
                        temporary_clip_duration_seconds=(
                            temporary_clip_duration_seconds
                        ),
                        storage_envelope_bytes_per_pixel=(
                            _AVFOUNDATION_RAW_STORAGE_BYTES_PER_PIXEL
                            if compression is not True
                            else None
                        ),
                    )
                )
    return tuple(candidates)


def _v4l2_dimensions(
    size: Mapping[str, Any],
) -> tuple[tuple[int, int, bool], ...]:
    width = size.get("width")
    height = size.get("height")
    if isinstance(width, int) and isinstance(height, int):
        return ((width, height, False),)

    minimum_width = size.get("minimum_width")
    maximum_width = size.get("maximum_width")
    minimum_height = size.get("minimum_height")
    maximum_height = size.get("maximum_height")
    if not all(
        isinstance(value, int)
        for value in (
            minimum_width,
            maximum_width,
            minimum_height,
            maximum_height,
        )
    ):
        return ()
    assert isinstance(minimum_width, int)
    assert isinstance(maximum_width, int)
    assert isinstance(minimum_height, int)
    assert isinstance(maximum_height, int)
    step_width = size.get("step_width")
    step_height = size.get("step_height")
    width_step = step_width if isinstance(step_width, int) else 1
    height_step = step_height if isinstance(step_height, int) else 1
    result = [
        (anchor_width, anchor_height, True)
        for anchor_width, anchor_height in _RESOLUTION_ANCHORS
        if minimum_width <= anchor_width <= maximum_width
        and minimum_height <= anchor_height <= maximum_height
        and (anchor_width - minimum_width) % max(1, width_step) == 0
        and (anchor_height - minimum_height) % max(1, height_step) == 0
    ]
    if not result:
        result.append((minimum_width, minimum_height, True))
    return tuple(result)


def _v4l2_frame_rates(
    intervals: Sequence[Any],
) -> tuple[tuple[Rational, bool], ...]:
    values: list[tuple[Rational, bool]] = []
    for interval_value in intervals:
        if not isinstance(interval_value, Mapping):
            continue
        fps = _mapping_rational(interval_value.get("fps"))
        if fps is not None:
            values.append((fps, False))
            continue
        minimum = _mapping_fraction(interval_value.get("minimum_seconds"))
        maximum = _mapping_fraction(interval_value.get("maximum_seconds"))
        if minimum is None or maximum is None or minimum <= 0:
            continue
        step = _mapping_fraction(interval_value.get("step_seconds"))
        ranged_values: list[Rational] = []
        for anchor in _FPS_ANCHORS:
            seconds = Fraction(anchor.denominator, anchor.numerator)
            if not minimum <= seconds <= maximum:
                continue
            if step is not None and step > 0:
                offset = (seconds - minimum) / step
                if offset.denominator != 1:
                    continue
            ranged_values.append(anchor)
        if not ranged_values:
            ranged_values.append(
                Rational(minimum.denominator, minimum.numerator)
            )
        values.extend((value, True) for value in ranged_values)
    return tuple(values)


def _avfoundation_frame_rates(
    rate: Mapping[str, Any],
) -> tuple[Rational, ...]:
    minimum = rate.get("minimum_fps")
    maximum = rate.get("maximum_fps")
    if (
        isinstance(minimum, bool)
        or isinstance(maximum, bool)
        or not isinstance(minimum, (int, float))
        or not isinstance(maximum, (int, float))
        or minimum <= 0
        or maximum < minimum
    ):
        return ()
    # FFmpeg's AVFoundation input selects a native range by matching the
    # requested rate to that range's maxFrameRate. Interior values printed in
    # the diagnostic are therefore evidence, but not requestable candidates.
    fraction = Fraction(str(maximum)).limit_denominator(1001)
    return (Rational(fraction.numerator, fraction.denominator),)


def _candidate(
    mode: CaptureMode,
    *,
    origin: CandidateOrigin,
    combination_status: EvidenceStatus,
    compressed: bool | None,
    clip_duration_seconds: float,
    temporary_clip_duration_seconds: float,
    storage_envelope_bytes_per_pixel: int | None = None,
) -> ModeCandidate:
    estimate = estimate_raw_payload(
        mode.width,
        mode.height,
        mode.fps,
        mode.pixel_format,
    )
    theoretical_bytes = None
    if (
        estimate.status is EvidenceStatus.SUPPORTED
        and estimate.value is not None
    ):
        theoretical_bytes = math.ceil(
            estimate.value.bytes_per_second
            * clip_duration_seconds
            * _CLIP_STORAGE_MARGIN
        )
    budget_bytes = None
    if (
        estimate.status is EvidenceStatus.SUPPORTED
        and estimate.value is not None
    ):
        budget_bytes = math.ceil(
            estimate.value.bytes_per_second
            * temporary_clip_duration_seconds
            * _CLIP_STORAGE_MARGIN
        )
    if storage_envelope_bytes_per_pixel is not None:
        storage_envelope = math.ceil(
            mode.width
            * mode.height
            * mode.fps.as_float()
            * temporary_clip_duration_seconds
            * storage_envelope_bytes_per_pixel
            * _CLIP_STORAGE_MARGIN
        )
        budget_bytes = max(budget_bytes or 0, storage_envelope)
    return ModeCandidate(
        mode=mode,
        origin=origin,
        combination_status=combination_status,
        format_family=_format_family(mode.pixel_format),
        compressed=(
            compressed
            if compressed is not None
            else _known_compression(mode.pixel_format)
        ),
        theoretical_clip_bytes=theoretical_bytes,
        temporary_clip_budget_bytes=budget_bytes,
    )


def _resolution_candidates(
    candidates: Sequence[ModeCandidate],
    targets: tuple[tuple[int, int], ...] | None,
) -> tuple[ModeCandidate, ...]:
    """Keep only exact requested dimensions when a target profile is active."""
    if targets is None:
        return tuple(candidates)
    target_set = set(targets)
    return tuple(
        candidate
        for candidate in candidates
        if (candidate.mode.width, candidate.mode.height) in target_set
    )


def _is_standard_target_mode(candidate: ModeCandidate) -> bool:
    """Whether an advertised mode belongs to the default 30/60 FPS matrix."""
    resolution = _candidate_resolution(candidate)
    fps = candidate.mode.fps.as_float()
    return _matches_nominal_fps(fps, 30.0) or (
        resolution in _MOTION_TARGET_RESOLUTIONS
        and _matches_nominal_fps(fps, 60.0)
    )


def _select_target_matrix(
    candidates: Sequence[ModeCandidate],
    limit: int,
    targets: tuple[tuple[int, int], ...],
) -> tuple[ModeCandidate, ...]:
    """Select resolution coverage before alternate delivered formats."""
    if not candidates:
        return ()
    selected: list[ModeCandidate] = []
    selected_keys: set[tuple[Any, ...]] = set()
    preferred_format = _preferred_matrix_format(candidates)

    def add(candidate: ModeCandidate | None, reason: str) -> None:
        if candidate is None:
            return
        key = _mode_key(candidate.mode)
        if len(selected) >= limit or key in selected_keys:
            return
        selected.append(replace(candidate, selection_reason=reason))
        selected_keys.add(key)

    available_targets = tuple(
        target
        for target in targets
        if any(
            _candidate_resolution(candidate) == target
            for candidate in candidates
        )
    )
    coverage_targets = _bounded_target_coverage(available_targets, limit)
    for target in coverage_targets:
        add(
            _matrix_candidate(
                candidates,
                target=target,
                desired_fps=30.0,
                preferred_format=preferred_format,
            ),
            "target_resolution",
        )

    for target in targets:
        if target not in _MOTION_TARGET_RESOLUTIONS:
            continue
        add(
            _matrix_candidate(
                candidates,
                target=target,
                desired_fps=60.0,
                preferred_format=preferred_format,
                require_rate_match=True,
            ),
            "target_motion",
        )

    formats = sorted(
        {
            _normalized_format(candidate.mode.pixel_format)
            for candidate in candidates
        },
        key=lambda value: (_FORMAT_ORDER.get(value, 50), value),
    )
    for pixel_format in formats:
        if pixel_format == preferred_format:
            continue
        for target in targets:
            add(
                _matrix_candidate(
                    candidates,
                    target=target,
                    desired_fps=30.0,
                    preferred_format=pixel_format,
                    require_format_match=True,
                ),
                "format_comparison",
            )

    for target in targets:
        for desired_fps in (30.0, 60.0):
            add(
                _matrix_candidate(
                    candidates,
                    target=target,
                    desired_fps=desired_fps,
                    preferred_format=preferred_format,
                    require_rate_match=True,
                ),
                "target_priority_fill",
            )
    return tuple(selected)


def _preferred_matrix_format(candidates: Sequence[ModeCandidate]) -> str:
    coverage: dict[str, set[tuple[int, int, int, int]]] = defaultdict(set)
    for candidate in candidates:
        mode = candidate.mode
        coverage[_normalized_format(mode.pixel_format)].add(
            (mode.width, mode.height, mode.fps.numerator, mode.fps.denominator)
        )
    return min(
        coverage,
        key=lambda value: (
            -len(coverage[value]),
            _FORMAT_ORDER.get(value, 50),
            value,
        ),
    )


def _matrix_candidate(
    candidates: Sequence[ModeCandidate],
    *,
    target: tuple[int, int],
    desired_fps: float,
    preferred_format: str,
    require_rate_match: bool = False,
    require_format_match: bool = False,
) -> ModeCandidate | None:
    matches = [
        candidate
        for candidate in candidates
        if _candidate_resolution(candidate) == target
        and (
            not require_format_match
            or _normalized_format(candidate.mode.pixel_format)
            == preferred_format
        )
    ]
    if require_rate_match:
        matches = [
            candidate
            for candidate in matches
            if abs(candidate.mode.fps.as_float() - desired_fps) <= 0.1
        ]
    if not matches:
        return None
    return min(
        matches,
        key=lambda candidate: (
            abs(candidate.mode.fps.as_float() - desired_fps),
            0
            if _normalized_format(candidate.mode.pixel_format)
            == preferred_format
            else 1,
            _FORMAT_ORDER.get(
                _normalized_format(candidate.mode.pixel_format),
                50,
            ),
            _mode_key(candidate.mode),
        ),
    )


def _bounded_target_coverage(
    targets: tuple[tuple[int, int], ...],
    limit: int,
) -> tuple[tuple[int, int], ...]:
    if limit >= len(targets):
        return targets
    if limit == 1:
        return targets[:1]
    last = len(targets) - 1
    indices = tuple(index * last // (limit - 1) for index in range(limit))
    return tuple(targets[index] for index in dict.fromkeys(indices))


def _target_coverage(
    *,
    candidates: Sequence[ModeCandidate],
    rate_eligible: Sequence[ModeCandidate],
    budget_eligible: Sequence[ModeCandidate],
    selected: Sequence[ModeCandidate],
    targets: tuple[tuple[int, int], ...] | None,
) -> dict[str, JsonValue] | None:
    if targets is None:
        return None
    advertised = {_candidate_resolution(candidate) for candidate in candidates}
    selected_resolutions = {
        _candidate_resolution(candidate) for candidate in selected
    }
    missing = [target for target in targets if target not in advertised]
    unavailable = [
        target
        for target in targets
        if target in advertised
        and not _mode_point_available(candidates, target, 30.0)
    ]
    budget_limited = [
        target
        for target in targets
        if _mode_point_available(rate_eligible, target, 30.0)
        and not _mode_point_available(budget_eligible, target, 30.0)
    ]
    selection_limited = [
        target
        for target in targets
        if _mode_point_available(budget_eligible, target, 30.0)
        and not _mode_point_available(selected, target, 30.0)
    ]
    required_modes = [
        (target, fps)
        for target in targets
        for fps in (30.0, 60.0)
        if fps == 30.0
        or (
            target in _MOTION_TARGET_RESOLUTIONS
            and _mode_point_available(candidates, target, fps)
        )
    ]
    budget_limited_modes = [
        (target, fps)
        for target, fps in required_modes
        if _mode_point_available(rate_eligible, target, fps)
        and not _mode_point_available(budget_eligible, target, fps)
    ]
    selection_limited_modes = [
        (target, fps)
        for target, fps in required_modes
        if _mode_point_available(budget_eligible, target, fps)
        and not _mode_point_available(selected, target, fps)
    ]
    complete = not (
        missing
        or unavailable
        or budget_limited_modes
        or selection_limited_modes
    )
    return {
        "status": "SUPPORTED" if complete else "UNKNOWN",
        "requested": [list(target) for target in targets],
        "selected": [
            list(target) for target in targets if target in selected_resolutions
        ],
        "missing": [list(target) for target in missing],
        "unavailable_at_30_fps": [list(target) for target in unavailable],
        "budget_limited": [list(target) for target in budget_limited],
        "selection_limited": [list(target) for target in selection_limited],
        "required_modes": [
            [target[0], target[1], round(fps)] for target, fps in required_modes
        ],
        "budget_limited_modes": [
            [target[0], target[1], round(fps)]
            for target, fps in budget_limited_modes
        ],
        "selection_limited_modes": [
            [target[0], target[1], round(fps)]
            for target, fps in selection_limited_modes
        ],
    }


def _candidate_resolution(candidate: ModeCandidate) -> tuple[int, int]:
    return candidate.mode.width, candidate.mode.height


def _matches_nominal_fps(fps: float, nominal_fps: float) -> bool:
    return abs(fps - nominal_fps) <= 0.1


def _mode_point_available(
    candidates: Sequence[ModeCandidate],
    resolution: tuple[int, int],
    nominal_fps: float,
) -> bool:
    return any(
        _candidate_resolution(candidate) == resolution
        and _matches_nominal_fps(candidate.mode.fps.as_float(), nominal_fps)
        for candidate in candidates
    )


def _resolution_list_text(value: JsonValue) -> str:
    if not isinstance(value, list):
        return ""
    labels = [
        f"{item[0]}x{item[1]}"
        for item in value
        if isinstance(item, list)
        and len(item) == 2
        and all(isinstance(part, int) for part in item)
    ]
    return ", ".join(labels)


def _mode_list_text(value: JsonValue) -> str:
    if not isinstance(value, list):
        return ""
    labels = [
        f"{item[0]}x{item[1]}@{item[2]}"
        for item in value
        if isinstance(item, list)
        and len(item) == 3
        and all(isinstance(part, int) for part in item)
    ]
    return ", ".join(labels)


def _select_diverse(
    candidates: Sequence[ModeCandidate],
    limit: int,
) -> tuple[ModeCandidate, ...]:
    if not candidates:
        return ()
    selected: list[ModeCandidate] = []
    selected_keys: set[tuple[Any, ...]] = set()

    def add(candidate: ModeCandidate, reason: str) -> None:
        key = _mode_key(candidate.mode)
        if len(selected) >= limit or key in selected_keys:
            return
        selected.append(replace(candidate, selection_reason=reason))
        selected_keys.add(key)

    for role in ("balanced", "detail", "motion"):
        add(
            min(candidates, key=lambda item: candidate_role_score(item, role)),
            role,
        )

    grouped: dict[str, list[ModeCandidate]] = defaultdict(list)
    for candidate in candidates:
        grouped[_normalized_format(candidate.mode.pixel_format)].append(
            candidate
        )
    for pixel_format in sorted(
        grouped,
        key=lambda value: (_FORMAT_ORDER.get(value, 50), value),
    ):
        add(
            min(
                grouped[pixel_format],
                key=lambda item: candidate_role_score(item, "balanced"),
            ),
            "format_diversity",
        )

    add(
        min(
            candidates,
            key=lambda item: candidate_role_score(item, "compatibility"),
        ),
        "compatibility",
    )
    ordered = sorted(
        candidates,
        key=lambda item: (
            candidate_role_score(item, "balanced"),
            _mode_key(item.mode),
        ),
    )
    for candidate in ordered:
        add(candidate, "priority_fill")
    return tuple(selected)


def _deduplicate(
    candidates: Sequence[ModeCandidate],
) -> tuple[ModeCandidate, ...]:
    result: list[ModeCandidate] = []
    seen: set[tuple[Any, ...]] = set()
    for candidate in candidates:
        key = _mode_key(candidate.mode)
        if key in seen:
            continue
        seen.add(key)
        result.append(candidate)
    return tuple(result)


def _mode_key(mode: CaptureMode) -> tuple[Any, ...]:
    return (
        _normalized_format(mode.pixel_format),
        mode.width,
        mode.height,
        mode.fps.numerator,
        mode.fps.denominator,
    )


def _normalized_format(value: str) -> str:
    normalized = value.strip().upper()
    aliases = {
        "JPEG": "MJPEG",
        "MJPG": "MJPEG",
        "YUY2": "YUYV422",
        "YUYV": "YUYV422",
        "UYVY": "UYVY422",
        "H265": "HEVC",
    }
    return aliases.get(normalized, normalized)


def _format_family(value: str) -> str:
    normalized = _normalized_format(value)
    if normalized == "MJPEG":
        return "mjpeg"
    if normalized in {"H264", "HEVC", "AV1", "VP8", "VP9"}:
        return "interframe"
    if _known_compression(value) is False:
        return "raw"
    return "unknown"


def _known_compression(value: str) -> bool | None:
    normalized = _normalized_format(value)
    if normalized in {
        "MJPEG",
        "H264",
        "HEVC",
        "AV1",
        "VP8",
        "VP9",
    }:
        return True
    raw_names = {
        "NV12",
        "NV21",
        "YUYV422",
        "UYVY422",
        "0RGB",
        "BGRA",
        "BGR0",
        "RGBA",
        "RGB0",
        "RGB24",
        "GRAY",
        "GREY",
        "YUV420P",
    }
    return False if normalized in raw_names else None


def _mapping_rational(value: Any) -> Rational | None:
    fraction = _mapping_fraction(value)
    if fraction is None:
        return None
    return Rational(fraction.numerator, fraction.denominator)


def _mapping_fraction(value: Any) -> Fraction | None:
    if not isinstance(value, Mapping):
        return None
    numerator = value.get("numerator")
    denominator = value.get("denominator")
    if (
        isinstance(numerator, bool)
        or isinstance(denominator, bool)
        or not isinstance(numerator, int)
        or not isinstance(denominator, int)
        or denominator == 0
    ):
        return None
    return Fraction(numerator, denominator)
