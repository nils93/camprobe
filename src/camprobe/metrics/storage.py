"""Storage-rate projections with explicit SI and IEC units."""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass

from camprobe.models import JsonMixin

SI_BYTES_PER_MEGABYTE = 1_000_000
SI_BYTES_PER_GIGABYTE = 1_000_000_000
IEC_BYTES_PER_MEBIBYTE = 1_048_576
IEC_BYTES_PER_GIBIBYTE = 1_073_741_824
DEFAULT_SESSION_DURATIONS_SECONDS = (300.0, 600.0, 1800.0, 3600.0)


@dataclass(frozen=True, slots=True)
class StorageProjection(JsonMixin):
    """Projected payload size for one session duration."""

    duration_seconds: float
    total_bytes: float
    si_megabytes: float
    si_gigabytes: float
    iec_mebibytes: float
    iec_gibibytes: float


@dataclass(frozen=True, slots=True)
class StorageMetrics(JsonMixin):
    """Storage rate and common session-size projections."""

    bytes_per_second: float
    si_megabytes_per_second: float
    iec_mebibytes_per_second: float
    si_megabytes_per_minute: float
    iec_mebibytes_per_minute: float
    si_gigabytes_per_hour: float
    iec_gibibytes_per_hour: float
    projections: tuple[StorageProjection, ...]


def calculate_storage_metrics(
    bytes_per_second: float | int,
    durations_seconds: Iterable[
        float | int
    ] = DEFAULT_SESSION_DURATIONS_SECONDS,
) -> StorageMetrics:
    """Calculate storage using decimal SI and binary IEC units side by side."""
    rate = _positive_finite(bytes_per_second, "bytes_per_second")
    durations = tuple(
        _positive_finite(duration, "duration_seconds")
        for duration in durations_seconds
    )
    if not durations:
        raise ValueError("durations_seconds must contain at least one duration")

    projections = tuple(_projection(rate, duration) for duration in durations)
    bytes_per_minute = rate * 60.0
    bytes_per_hour = rate * 3600.0
    return StorageMetrics(
        bytes_per_second=rate,
        si_megabytes_per_second=rate / SI_BYTES_PER_MEGABYTE,
        iec_mebibytes_per_second=rate / IEC_BYTES_PER_MEBIBYTE,
        si_megabytes_per_minute=bytes_per_minute / SI_BYTES_PER_MEGABYTE,
        iec_mebibytes_per_minute=bytes_per_minute / IEC_BYTES_PER_MEBIBYTE,
        si_gigabytes_per_hour=bytes_per_hour / SI_BYTES_PER_GIGABYTE,
        iec_gibibytes_per_hour=bytes_per_hour / IEC_BYTES_PER_GIBIBYTE,
        projections=projections,
    )


calculate_storage = calculate_storage_metrics
estimate_storage = calculate_storage_metrics


def calculate_storage_from_bitrate(
    bits_per_second: float | int,
    durations_seconds: Iterable[
        float | int
    ] = DEFAULT_SESSION_DURATIONS_SECONDS,
) -> StorageMetrics:
    """Calculate storage from a bit rate, using exactly eight bits per byte."""
    bitrate = _positive_finite(bits_per_second, "bits_per_second")
    return calculate_storage_metrics(bitrate / 8.0, durations_seconds)


def _projection(rate: float, duration: float) -> StorageProjection:
    total_bytes = rate * duration
    if not math.isfinite(total_bytes):
        raise ValueError("projected storage size is not finite")
    return StorageProjection(
        duration_seconds=duration,
        total_bytes=total_bytes,
        si_megabytes=total_bytes / SI_BYTES_PER_MEGABYTE,
        si_gigabytes=total_bytes / SI_BYTES_PER_GIGABYTE,
        iec_mebibytes=total_bytes / IEC_BYTES_PER_MEBIBYTE,
        iec_gibibytes=total_bytes / IEC_BYTES_PER_GIBIBYTE,
    )


def _positive_finite(value: float | int, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    if result <= 0:
        raise ValueError(f"{name} must be positive")
    return result
