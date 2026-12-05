"""Typed models for bounded automatic camera qualification."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from camprobe.benchmarking.multi import MultiCameraResult
from camprobe.models import (
    BenchmarkResult,
    CaptureMode,
    EvidenceStatus,
    JsonMixin,
    JsonValue,
)


class CandidateOrigin(StrEnum):
    """How an automatic mode candidate was derived."""

    ADVERTISED_DISCRETE = "advertised_discrete"
    ADVERTISED_RANGE = "advertised_range"
    EMPIRICAL_COMBINATION = "empirical_combination"


@dataclass(frozen=True, slots=True)
class QualificationPolicy(JsonMixin):
    """Limits and priorities applied to one automatic qualification."""

    camera_count: int
    clip_duration_seconds: float = 10.0
    warmup_seconds: float = 1.0
    validation_clip_seconds: float = 1.0
    max_modes_per_camera: int = 8
    max_concurrent_trials: int = 3
    max_temp_bytes_per_clip: int = 2_000_000_000
    target_resolutions: tuple[tuple[int, int], ...] | None = None
    policy_version: str = "2"

    def __post_init__(self) -> None:
        """Validate bounded automatic-run settings."""
        if self.camera_count not in {1, 2}:
            raise ValueError("camera_count must be 1 or 2")
        if not 10.0 <= self.clip_duration_seconds <= 30.0:
            raise ValueError("clip_duration_seconds must be between 10 and 30")
        if not 0 <= self.warmup_seconds < self.clip_duration_seconds:
            raise ValueError(
                "warmup_seconds must be non-negative and shorter than the clip"
            )
        if not 1.0 <= self.validation_clip_seconds <= 5.0:
            raise ValueError("validation_clip_seconds must be between 1 and 5")
        if self.validation_clip_seconds > self.clip_duration_seconds:
            raise ValueError(
                "validation_clip_seconds must not exceed clip_duration_seconds"
            )
        if not 1 <= self.max_modes_per_camera <= 20:
            raise ValueError("max_modes_per_camera must be between 1 and 20")
        if not 1 <= self.max_concurrent_trials <= 6:
            raise ValueError("max_concurrent_trials must be between 1 and 6")
        if self.max_temp_bytes_per_clip <= 0:
            raise ValueError("max_temp_bytes_per_clip must be positive")
        if self.target_resolutions is not None:
            if not self.target_resolutions:
                raise ValueError("target_resolutions must not be empty")
            seen: set[tuple[int, int]] = set()
            for resolution in self.target_resolutions:
                if (
                    not isinstance(resolution, tuple)
                    or len(resolution) != 2
                    or any(
                        isinstance(value, bool)
                        or not isinstance(value, int)
                        or value <= 0
                        for value in resolution
                    )
                ):
                    raise ValueError(
                        "target_resolutions must contain positive (width, height) tuples"
                    )
                if resolution in seen:
                    raise ValueError(
                        "target_resolutions must not contain duplicates"
                    )
                seen.add(resolution)

    @property
    def measurement_seconds(self) -> float:
        """The PTS measurement window after excluding warm-up."""
        return self.clip_duration_seconds - self.warmup_seconds


@dataclass(frozen=True, slots=True)
class ModeCandidate(JsonMixin):
    """One bounded empirical mode candidate with provenance."""

    mode: CaptureMode
    origin: CandidateOrigin
    combination_status: EvidenceStatus
    format_family: str
    compressed: bool | None
    selection_reason: str = "unselected"
    theoretical_clip_bytes: int | None = None
    temporary_clip_budget_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class CameraModePlan(JsonMixin):
    """Selected automatic candidates for one device."""

    device: str
    discovered_candidate_count: int
    selected: tuple[ModeCandidate, ...]
    skipped_summary: Mapping[str, JsonValue]
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class TemporaryClipEvidence(JsonMixin):
    """Persisted evidence about one deleted temporary recording."""

    recording_id: str
    phase: str
    device: str
    mode: CaptureMode
    configured_total_seconds: float
    stream_copy: bool
    container: str
    status: EvidenceStatus
    bytes_written: int
    ffprobe: Mapping[str, JsonValue]
    retained: bool
    cleanup_status: EvidenceStatus
    path_persisted: bool = False


@dataclass(frozen=True, slots=True)
class QualificationSummary(JsonMixin):
    """Report-facing plan, trial, cleanup, and count summary."""

    status: str
    policy: QualificationPolicy
    camera_plans: tuple[CameraModePlan, ...]
    individual_trials: tuple[Mapping[str, JsonValue], ...]
    concurrent_trials: tuple[Mapping[str, JsonValue], ...]
    temporary_clips: tuple[TemporaryClipEvidence, ...]
    counts: Mapping[str, JsonValue]
    warnings: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AutomaticQualificationOutcome:
    """In-memory automatic results used to construct the final report."""

    summary: QualificationSummary
    benchmarks: tuple[BenchmarkResult, ...]
    multi_camera_runs: tuple[MultiCameraResult, ...]
    recommendations: Mapping[str, JsonValue]
