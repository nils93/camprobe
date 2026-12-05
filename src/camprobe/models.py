"""Core immutable domain models and canonical JSON serialization.

The models in this module deliberately contain no platform or subprocess
knowledge.  They are safe to use from discovery, capture, metrics, reporting,
and tests without creating dependency cycles.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, fields, is_dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from enum import Enum, StrEnum
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Generic, TypeAlias, TypeVar

if TYPE_CHECKING:
    from camprobe.metrics.throughput import ThroughputMetrics
    from camprobe.metrics.timing import TimingMetrics


JsonScalar: TypeAlias = bool | int | float | str | None
JsonValue: TypeAlias = JsonScalar | list["JsonValue"] | dict[str, "JsonValue"]

_T = TypeVar("_T")


class EvidenceStatus(StrEnum):
    """Whether a fact could be established.

    ``SUPPORTED`` means a value was positively established. ``UNSUPPORTED``
    means the backend or platform definitively cannot provide the fact.
    ``UNKNOWN`` means the fact could not be determined. ``FAILED`` means an
    attempted operation failed.
    """

    SUPPORTED = "SUPPORTED"
    UNSUPPORTED = "UNSUPPORTED"
    UNKNOWN = "UNKNOWN"
    FAILED = "FAILED"


# The alias reads naturally at call sites dealing with feature support.
SupportStatus = EvidenceStatus


class TimestampSource(StrEnum):
    """The clock or subsystem that produced a frame timestamp."""

    CAMERA = "camera"
    DRIVER = "driver"
    HOST_ARRIVAL = "host_arrival"
    FFMPEG_PACKET_PTS = "ffmpeg_packet_pts"
    UNKNOWN = "unknown"


class JsonMixin:
    """Provide deterministic JSON-friendly conversion for domain dataclasses."""

    def to_dict(self) -> dict[str, JsonValue]:
        """Return this model as a JSON-compatible object."""
        converted = to_json_value(self)
        if not isinstance(converted, dict):  # pragma: no cover - defensive
            raise TypeError("domain model did not serialize to a JSON object")
        return converted

    def to_json(self) -> str:
        """Return this model serialized as deterministic strict JSON."""
        return canonical_json(self)


@dataclass(frozen=True, slots=True)
class Rational(JsonMixin):
    """A normalized exact rational number."""

    numerator: int
    denominator: int = 1

    def __post_init__(self) -> None:
        if isinstance(self.numerator, bool) or not isinstance(
            self.numerator, int
        ):
            raise TypeError("numerator must be an integer")
        if isinstance(self.denominator, bool) or not isinstance(
            self.denominator, int
        ):
            raise TypeError("denominator must be an integer")
        if self.denominator == 0:
            raise ValueError("denominator must not be zero")

        normalized = Fraction(self.numerator, self.denominator)
        object.__setattr__(self, "numerator", normalized.numerator)
        object.__setattr__(self, "denominator", normalized.denominator)

    @classmethod
    def from_value(
        cls, value: Rational | Fraction | int | float | str
    ) -> Rational:
        """Create a rational without retaining binary-float representation noise."""
        if isinstance(value, cls):
            return value
        if isinstance(value, bool):
            raise TypeError("boolean is not a rational value")
        if isinstance(value, Fraction):
            return cls(value.numerator, value.denominator)
        if isinstance(value, int):
            return cls(value)
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError("rational value must be finite")
            fraction = Fraction(str(value))
            return cls(fraction.numerator, fraction.denominator)
        if isinstance(value, str):
            try:
                fraction = Fraction(value)
            except (ValueError, ZeroDivisionError) as exc:
                raise ValueError(f"invalid rational value: {value!r}") from exc
            return cls(fraction.numerator, fraction.denominator)
        raise TypeError(f"unsupported rational value: {type(value).__name__}")

    def as_fraction(self) -> Fraction:
        """Return this value as an exact standard-library fraction."""
        return Fraction(self.numerator, self.denominator)

    def as_float(self) -> float:
        """Return this value as a binary floating-point number."""
        return self.numerator / self.denominator

    def __float__(self) -> float:
        return self.as_float()

    def __str__(self) -> str:
        if self.denominator == 1:
            return str(self.numerator)
        return f"{self.numerator}/{self.denominator}"


@dataclass(frozen=True, slots=True)
class Evidence(JsonMixin, Generic[_T]):
    """A value together with explicit support/failure semantics."""

    status: EvidenceStatus
    value: _T | None = None
    source: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.status, EvidenceStatus):
            raise TypeError("status must be an EvidenceStatus")
        if self.status is EvidenceStatus.SUPPORTED and self.value is None:
            raise ValueError("SUPPORTED evidence must contain a value")
        if (
            self.status is not EvidenceStatus.SUPPORTED
            and self.value is not None
        ):
            raise ValueError(
                f"{self.status.value} evidence must not contain a value"
            )
        for field_name in ("source", "reason"):
            field_value = getattr(self, field_name)
            if field_value is not None and (
                not isinstance(field_value, str) or not field_value.strip()
            ):
                raise ValueError(
                    f"{field_name} must be a non-empty string when set"
                )

    @classmethod
    def supported(cls, value: _T, *, source: str | None = None) -> Evidence[_T]:
        """Create evidence containing an established value."""
        return cls(EvidenceStatus.SUPPORTED, value=value, source=source)

    @classmethod
    def unsupported(
        cls, reason: str, *, source: str | None = None
    ) -> Evidence[_T]:
        """Create evidence for a definitively unavailable capability."""
        return cls(EvidenceStatus.UNSUPPORTED, source=source, reason=reason)

    @classmethod
    def unknown(cls, reason: str, *, source: str | None = None) -> Evidence[_T]:
        """Create evidence for a fact that could not be established."""
        return cls(EvidenceStatus.UNKNOWN, source=source, reason=reason)

    @classmethod
    def failed(cls, reason: str, *, source: str | None = None) -> Evidence[_T]:
        """Create evidence for an attempted operation that failed."""
        return cls(EvidenceStatus.FAILED, source=source, reason=reason)


@dataclass(frozen=True, slots=True)
class CaptureMode(JsonMixin):
    """One explicit pixel-format, resolution, and frame-rate combination."""

    width: int
    height: int
    fps: Rational
    pixel_format: str

    def __post_init__(self) -> None:
        _validate_positive_int(self.width, "width")
        _validate_positive_int(self.height, "height")
        if not isinstance(self.fps, Rational):
            raise TypeError("fps must be a Rational")
        if self.fps.numerator <= 0:
            raise ValueError("fps must be positive")
        _validate_non_empty_string(self.pixel_format, "pixel_format")


@dataclass(frozen=True, slots=True)
class CaptureRequest(JsonMixin):
    """A requested camera mode and empirical capture duration."""

    device: str
    width: int
    height: int
    fps: Rational
    pixel_format: str
    duration_seconds: float
    capture_selector: str | None = None

    def __post_init__(self) -> None:
        _validate_non_empty_string(self.device, "device")
        _validate_positive_int(self.width, "width")
        _validate_positive_int(self.height, "height")
        if not isinstance(self.fps, Rational):
            raise TypeError("fps must be a Rational")
        if self.fps.numerator <= 0:
            raise ValueError("fps must be positive")
        _validate_non_empty_string(self.pixel_format, "pixel_format")
        duration = _finite_float(self.duration_seconds, "duration_seconds")
        if duration <= 0:
            raise ValueError("duration_seconds must be positive")
        object.__setattr__(self, "duration_seconds", duration)
        if self.capture_selector is not None:
            _validate_non_empty_string(
                self.capture_selector,
                "capture_selector",
            )

    @property
    def mode(self) -> CaptureMode:
        """The explicit capture mode described by this request."""
        return CaptureMode(
            width=self.width,
            height=self.height,
            fps=self.fps,
            pixel_format=self.pixel_format,
        )


@dataclass(frozen=True, slots=True)
class PacketSample(JsonMixin):
    """One encoded or raw video packet observed during a capture."""

    pts_seconds: float
    size_bytes: int
    keyframe: bool | None = None
    host_observed_ns: int | None = None

    def __post_init__(self) -> None:
        pts = _finite_float(self.pts_seconds, "pts_seconds")
        object.__setattr__(self, "pts_seconds", pts)
        _validate_non_negative_int(self.size_bytes, "size_bytes")
        if self.keyframe is not None and not isinstance(self.keyframe, bool):
            raise TypeError("keyframe must be bool or None")
        if self.host_observed_ns is not None:
            _validate_non_negative_int(
                self.host_observed_ns, "host_observed_ns"
            )


@dataclass(frozen=True, slots=True)
class BenchmarkResult(JsonMixin):
    """Serializable result envelope shared by capture and reporting code."""

    request: CaptureRequest
    status: EvidenceStatus
    packets: tuple[PacketSample, ...] = ()
    negotiated_mode: CaptureMode | None = None
    timing: TimingMetrics | None = None
    throughput: ThroughputMetrics | None = None
    timestamp_source: TimestampSource = TimestampSource.UNKNOWN
    started_at_utc: datetime | None = None
    elapsed_seconds: float | None = None
    error: str | None = None
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.request, CaptureRequest):
            raise TypeError("request must be a CaptureRequest")
        if not isinstance(self.status, EvidenceStatus):
            raise TypeError("status must be an EvidenceStatus")
        packet_tuple = tuple(self.packets)
        if not all(isinstance(packet, PacketSample) for packet in packet_tuple):
            raise TypeError("packets must contain only PacketSample values")
        object.__setattr__(self, "packets", packet_tuple)
        if self.negotiated_mode is not None and not isinstance(
            self.negotiated_mode, CaptureMode
        ):
            raise TypeError("negotiated_mode must be CaptureMode or None")
        if not isinstance(self.timestamp_source, TimestampSource):
            raise TypeError("timestamp_source must be a TimestampSource")
        if (
            self.started_at_utc is not None
            and self.started_at_utc.tzinfo is None
        ):
            raise ValueError("started_at_utc must be timezone-aware")
        if self.elapsed_seconds is not None:
            elapsed = _finite_float(self.elapsed_seconds, "elapsed_seconds")
            if elapsed < 0:
                raise ValueError("elapsed_seconds must be non-negative")
            object.__setattr__(self, "elapsed_seconds", elapsed)
        if self.error is not None:
            _validate_non_empty_string(self.error, "error")
        if self.status is EvidenceStatus.FAILED and self.error is None:
            raise ValueError("FAILED benchmark results must include an error")
        if not isinstance(self.metadata, Mapping):
            raise TypeError("metadata must be a mapping")
        metadata = dict(self.metadata)
        for key, value in metadata.items():
            if not isinstance(key, str):
                raise TypeError("metadata keys must be strings")
            # Validate serializability eagerly so report writing cannot fail late.
            to_json_value(value)
        object.__setattr__(self, "metadata", MappingProxyType(metadata))


def to_json_value(value: Any) -> JsonValue:
    """Recursively convert a supported value to a JSON-compatible value.

    Floats must be finite, mappings must have string keys, dataclass field order
    is preserved, and mapping keys are sorted for deterministic output.
    """
    if isinstance(value, Enum):
        return to_json_value(value.value)
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite floats are not valid report values")
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("non-finite decimals are not valid report values")
        return str(value)
    if isinstance(value, Fraction):
        return {
            "denominator": value.denominator,
            "numerator": value.numerator,
        }
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError("datetimes must be timezone-aware")
        utc_value = value.astimezone(UTC)
        return utc_value.isoformat(timespec="microseconds").replace(
            "+00:00", "Z"
        )
    if isinstance(value, (date, time)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if is_dataclass(value) and not isinstance(value, type):
        return {
            dataclass_field.name: to_json_value(
                getattr(value, dataclass_field.name)
            )
            for dataclass_field in fields(value)
        }
    if isinstance(value, Mapping):
        converted: dict[str, JsonValue] = {}
        if not all(isinstance(key, str) for key in value):
            raise TypeError("JSON mapping keys must be strings")
        for key in sorted(value):
            converted[key] = to_json_value(value[key])
        return converted
    if isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray, memoryview)
    ):
        return [to_json_value(item) for item in value]
    raise TypeError(f"unsupported report value: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Serialize a value deterministically using strict JSON."""
    return json.dumps(
        to_json_value(value),
        ensure_ascii=False,
        allow_nan=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _finite_float(value: float | int, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _validate_positive_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be positive")


def _validate_non_negative_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value < 0:
        raise ValueError(f"{name} must be non-negative")


def _validate_non_empty_string(value: str, name: str) -> None:
    if not isinstance(value, str):
        raise TypeError(f"{name} must be a string")
    if not value.strip():
        raise ValueError(f"{name} must not be empty")
