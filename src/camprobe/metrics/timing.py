"""Auditable frame-timing metrics derived from packet presentation timestamps."""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from itertools import pairwise

from camprobe.models import JsonMixin, PacketSample, Rational


@dataclass(frozen=True, slots=True)
class TimingMetrics(JsonMixin):
    """Summary of an ordered timestamp series.

    Interval standard deviation is the population standard deviation of every
    observed inter-frame interval. It is also the frame-interval jitter
    definition used by camprobe.
    """

    frame_count: int
    interval_count: int
    requested_fps: Rational
    target_interval_seconds: float
    duration_seconds: float
    actual_fps: float | None
    interval_mean_seconds: float | None
    interval_median_seconds: float | None
    interval_stddev_seconds: float | None
    interval_min_seconds: float | None
    interval_max_seconds: float | None
    interval_p95_seconds: float | None
    interval_p99_seconds: float | None
    late_frame_threshold_seconds: float
    late_frame_count: int
    stall_threshold_seconds: float
    stall_count: int
    estimated_missing_frames: int
    expected_frame_count: int

    @property
    def jitter_seconds(self) -> float | None:
        """Population standard deviation of frame intervals."""
        return self.interval_stddev_seconds


def calculate_timing_metrics(
    samples: Iterable[PacketSample | float | int],
    requested_fps: Rational | float | int,
) -> TimingMetrics:
    """Calculate timing statistics from capture-order packet PTS values.

    ``actual_fps`` is exactly ``(n - 1) / (last_pts - first_pts)``. P95 and
    P99 use linear interpolation between closest ranks (the R-7 method).
    A late interval is strictly greater than 1.5 target periods. A stall is at
    least ``max(3 * target_period, 0.5 seconds)``.

    Estimated missing frames map packet PTS to cumulative requested-frame
    slots relative to the first packet and sum positive gaps between slots.
    This is an estimate, not a camera-side dropped-frame counter.
    """
    fps = _coerce_positive_fps(requested_fps)
    target_interval = fps.denominator / fps.numerator
    timestamps = tuple(_sample_timestamp(sample) for sample in samples)
    _validate_timestamps(timestamps)

    frame_count = len(timestamps)
    interval_count = max(0, frame_count - 1)
    duration = timestamps[-1] - timestamps[0] if frame_count >= 2 else 0.0
    late_threshold = 1.5 * target_interval
    stall_threshold = max(3.0 * target_interval, 0.5)

    if not interval_count:
        return TimingMetrics(
            frame_count=frame_count,
            interval_count=0,
            requested_fps=fps,
            target_interval_seconds=target_interval,
            duration_seconds=duration,
            actual_fps=None,
            interval_mean_seconds=None,
            interval_median_seconds=None,
            interval_stddev_seconds=None,
            interval_min_seconds=None,
            interval_max_seconds=None,
            interval_p95_seconds=None,
            interval_p99_seconds=None,
            late_frame_threshold_seconds=late_threshold,
            late_frame_count=0,
            stall_threshold_seconds=stall_threshold,
            stall_count=0,
            estimated_missing_frames=0,
            expected_frame_count=frame_count,
        )

    intervals = tuple(
        current - previous for previous, current in pairwise(timestamps)
    )
    estimated_missing = _estimated_missing_frames(
        timestamps,
        target_interval,
    )

    return TimingMetrics(
        frame_count=frame_count,
        interval_count=interval_count,
        requested_fps=fps,
        target_interval_seconds=target_interval,
        duration_seconds=duration,
        actual_fps=interval_count / duration,
        interval_mean_seconds=statistics.fmean(intervals),
        interval_median_seconds=statistics.median(intervals),
        interval_stddev_seconds=statistics.pstdev(intervals),
        interval_min_seconds=min(intervals),
        interval_max_seconds=max(intervals),
        interval_p95_seconds=_linear_percentile(intervals, 0.95),
        interval_p99_seconds=_linear_percentile(intervals, 0.99),
        late_frame_threshold_seconds=late_threshold,
        late_frame_count=sum(
            interval > late_threshold for interval in intervals
        ),
        stall_threshold_seconds=stall_threshold,
        stall_count=sum(interval >= stall_threshold for interval in intervals),
        estimated_missing_frames=estimated_missing,
        expected_frame_count=frame_count + estimated_missing,
    )


# Concise public aliases for callers and backwards-compatible experimentation.
calculate_timing = calculate_timing_metrics
compute_timing = calculate_timing_metrics


def _coerce_positive_fps(value: Rational | float | int) -> Rational:
    fps = Rational.from_value(value)
    if fps.numerator <= 0:
        raise ValueError("requested_fps must be positive")
    return fps


def _sample_timestamp(sample: PacketSample | float | int) -> float:
    value = sample.pts_seconds if isinstance(sample, PacketSample) else sample
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(
            "timestamps must be real numbers or PacketSample values"
        )
    timestamp = float(value)
    if not math.isfinite(timestamp):
        raise ValueError("timestamps must be finite")
    return timestamp


def _validate_timestamps(timestamps: Sequence[float]) -> None:
    for previous, current in pairwise(timestamps):
        if current <= previous:
            raise ValueError(
                "timestamps must be strictly increasing in capture order"
            )


def _nearest_integer(value: float) -> int:
    # Ratios are positive. This avoids Python's ties-to-even behavior.
    return math.floor(value + 0.5)


def _estimated_missing_frames(
    timestamps: Sequence[float],
    target_interval: float,
) -> int:
    """Estimate gaps after mapping PTS onto cumulative requested slots."""
    origin = timestamps[0]
    slots = tuple(
        _nearest_integer((timestamp - origin) / target_interval)
        for timestamp in timestamps
    )
    return sum(
        max(0, current - previous - 1) for previous, current in pairwise(slots)
    )


def _linear_percentile(values: Sequence[float], quantile: float) -> float:
    if not values:
        raise ValueError("percentile requires at least one value")
    if not 0.0 <= quantile <= 1.0:
        raise ValueError("quantile must be between zero and one")

    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    if lower_index == upper_index:
        return ordered[lower_index]
    weight = position - lower_index
    return ordered[lower_index] * (1.0 - weight) + ordered[upper_index] * weight
