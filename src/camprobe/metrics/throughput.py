"""Observed packet throughput and theoretical raw-payload calculations."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from fractions import Fraction
from itertools import pairwise

from camprobe.models import Evidence, JsonMixin, PacketSample, Rational

BITS_PER_BYTE = 8
SI_BYTES_PER_MEGABYTE = 1_000_000
SI_BITS_PER_MEGABIT = 1_000_000


@dataclass(frozen=True, slots=True)
class ThroughputBin(JsonMixin):
    """One fixed-origin throughput window."""

    index: int
    start_offset_seconds: float
    duration_seconds: float
    bytes: int
    bytes_per_second: float


@dataclass(frozen=True, slots=True)
class ThroughputMetrics(JsonMixin):
    """Observed video-packet rates.

    These values describe packet payload delivered by the capture backend. They
    do not include USB transaction, protocol, or container overhead.
    """

    packet_count: int
    total_bytes: int
    duration_seconds: float
    average_bytes_per_packet: float | None
    average_bytes_per_second: float
    average_megabits_per_second: float
    window_seconds: float
    bins: tuple[ThroughputBin, ...]
    peak_bytes_per_second: float
    peak_megabits_per_second: float
    p95_bytes_per_second: float
    p95_megabits_per_second: float


@dataclass(frozen=True, slots=True)
class RawPayloadEstimate(JsonMixin):
    """Theoretical payload for a known uncompressed pixel format."""

    pixel_format: str
    width: int
    height: int
    fps: Rational
    bits_per_pixel: Rational
    bytes_per_frame: int
    bytes_per_second: float
    megabytes_per_second: float
    megabits_per_second: float


def calculate_throughput_metrics(
    samples: Iterable[PacketSample],
    duration_seconds: float,
    *,
    window_seconds: float = 1.0,
    start_timestamp_seconds: float | None = None,
) -> ThroughputMetrics:
    """Calculate observed payload rates using fixed-duration windows.

    The overall average is ``sum(packet sizes) / duration_seconds``. Windows
    begin at ``start_timestamp_seconds`` (or at the first packet PTS), include
    empty periods, and default to one second. A final partial window is divided
    by its actual duration so its rate remains comparable to full windows.
    P95 uses linear interpolation between closest ranks (R-7).
    """
    duration = _positive_finite(duration_seconds, "duration_seconds")
    window = _positive_finite(window_seconds, "window_seconds")
    packets = tuple(samples)
    if not all(isinstance(packet, PacketSample) for packet in packets):
        raise TypeError("samples must contain only PacketSample values")
    _validate_packet_order(packets)

    if start_timestamp_seconds is None:
        start = packets[0].pts_seconds if packets else 0.0
    else:
        start = _finite(start_timestamp_seconds, "start_timestamp_seconds")

    bin_count = max(1, math.ceil(duration / window - 1e-12))
    byte_counts = [0] * bin_count
    tolerance = max(1e-12, duration * 1e-12)
    for packet in packets:
        offset = packet.pts_seconds - start
        if offset < -tolerance or offset > duration + tolerance:
            raise ValueError(
                "packet timestamps must fall within the measurement interval"
            )
        normalized_offset = min(max(offset, 0.0), duration)
        bin_index = min(int(normalized_offset // window), bin_count - 1)
        byte_counts[bin_index] += packet.size_bytes

    bins = tuple(
        _make_bin(index, bytes_in_bin, duration, window)
        for index, bytes_in_bin in enumerate(byte_counts)
    )
    rates = tuple(item.bytes_per_second for item in bins)
    total_bytes = sum(packet.size_bytes for packet in packets)
    average_rate = total_bytes / duration
    peak_rate = max(rates)
    p95_rate = _linear_percentile(rates, 0.95)

    return ThroughputMetrics(
        packet_count=len(packets),
        total_bytes=total_bytes,
        duration_seconds=duration,
        average_bytes_per_packet=(
            total_bytes / len(packets) if packets else None
        ),
        average_bytes_per_second=average_rate,
        average_megabits_per_second=average_rate
        * BITS_PER_BYTE
        / SI_BITS_PER_MEGABIT,
        window_seconds=window,
        bins=bins,
        peak_bytes_per_second=peak_rate,
        peak_megabits_per_second=peak_rate
        * BITS_PER_BYTE
        / SI_BITS_PER_MEGABIT,
        p95_bytes_per_second=p95_rate,
        p95_megabits_per_second=p95_rate * BITS_PER_BYTE / SI_BITS_PER_MEGABIT,
    )


calculate_throughput = calculate_throughput_metrics
compute_throughput = calculate_throughput_metrics


def estimate_raw_payload(
    width: int,
    height: int,
    fps: Rational | float | int,
    pixel_format: str,
) -> Evidence[RawPayloadEstimate]:
    """Estimate raw image payload for a format with a known memory layout.

    Compressed formats intentionally return ``UNKNOWN`` because their bitrate
    must be observed. An unfamiliar format also returns ``UNKNOWN`` rather than
    assuming a bit depth.
    """
    _positive_int(width, "width")
    _positive_int(height, "height")
    rate = Rational.from_value(fps)
    if rate.numerator <= 0:
        raise ValueError("fps must be positive")
    if not isinstance(pixel_format, str):
        raise TypeError("pixel_format must be a string")
    normalized = pixel_format.strip().upper()
    if not normalized:
        raise ValueError("pixel_format must not be empty")

    source = "camprobe.pixel-format-table"
    if normalized in _COMPRESSED_FORMATS:
        return Evidence.unknown(
            f"{normalized} is compressed; observe packet sizes instead",
            source=source,
        )

    format_info = _RAW_FORMATS.get(normalized)
    if format_info is None:
        return Evidence.unknown(
            f"unknown raw layout for pixel format {normalized}",
            source=source,
        )

    bits_per_pixel, width_alignment, height_alignment = format_info
    if width % width_alignment or height % height_alignment:
        return Evidence.unknown(
            (
                f"{normalized} requires dimensions aligned to "
                f"{width_alignment}x{height_alignment} for this estimate"
            ),
            source=source,
        )

    bits_per_frame = (
        Fraction(width * height)
        * bits_per_pixel.numerator
        / bits_per_pixel.denominator
    )
    bytes_per_frame_fraction = bits_per_frame / BITS_PER_BYTE
    if bytes_per_frame_fraction.denominator != 1:  # pragma: no cover - guarded
        return Evidence.unknown(
            f"{normalized} does not produce an integral byte estimate",
            source=source,
        )

    bytes_per_frame = bytes_per_frame_fraction.numerator
    bytes_per_second = bytes_per_frame * rate.as_float()
    if not math.isfinite(bytes_per_second):
        raise ValueError("raw payload rate is not finite")
    estimate = RawPayloadEstimate(
        pixel_format=normalized,
        width=width,
        height=height,
        fps=rate,
        bits_per_pixel=bits_per_pixel,
        bytes_per_frame=bytes_per_frame,
        bytes_per_second=bytes_per_second,
        megabytes_per_second=bytes_per_second / SI_BYTES_PER_MEGABYTE,
        megabits_per_second=bytes_per_second
        * BITS_PER_BYTE
        / SI_BITS_PER_MEGABIT,
    )
    return Evidence.supported(estimate, source=source)


theoretical_raw_payload = estimate_raw_payload


def _make_bin(
    index: int, byte_count: int, total_duration: float, window: float
) -> ThroughputBin:
    start = index * window
    bin_duration = min(window, total_duration - start)
    return ThroughputBin(
        index=index,
        start_offset_seconds=start,
        duration_seconds=bin_duration,
        bytes=byte_count,
        bytes_per_second=byte_count / bin_duration,
    )


def _validate_packet_order(packets: Sequence[PacketSample]) -> None:
    for previous, current in pairwise(packets):
        if current.pts_seconds < previous.pts_seconds:
            raise ValueError(
                "packet timestamps must be in non-decreasing order"
            )


def _linear_percentile(values: Sequence[float], quantile: float) -> float:
    if not values:
        raise ValueError("percentile requires at least one value")
    ordered = sorted(values)
    position = (len(ordered) - 1) * quantile
    lower_index = math.floor(position)
    upper_index = math.ceil(position)
    if lower_index == upper_index:
        return ordered[lower_index]
    weight = position - lower_index
    return ordered[lower_index] * (1.0 - weight) + ordered[upper_index] * weight


def _positive_finite(value: float | int, name: str) -> float:
    result = _finite(value, name)
    if result <= 0:
        raise ValueError(f"{name} must be positive")
    return result


def _finite(value: float | int, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a real number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{name} must be finite")
    return result


def _positive_int(value: int, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an integer")
    if value <= 0:
        raise ValueError(f"{name} must be positive")


# Values are (stored bits/pixel, required width alignment, height alignment).
_RAW_FORMATS: dict[str, tuple[Rational, int, int]] = {
    "0RGB": (Rational(32), 1, 1),
    "ABGR": (Rational(32), 1, 1),
    "ARGB": (Rational(32), 1, 1),
    "BAYER_BGGR8": (Rational(8), 1, 1),
    "BAYER_GBRG8": (Rational(8), 1, 1),
    "BAYER_GRBG8": (Rational(8), 1, 1),
    "BAYER_RGGB8": (Rational(8), 1, 1),
    "BGRA": (Rational(32), 1, 1),
    "BGR0": (Rational(32), 1, 1),
    "BGR24": (Rational(24), 1, 1),
    "GRAY": (Rational(8), 1, 1),
    "GRAY8": (Rational(8), 1, 1),
    "GRAY16BE": (Rational(16), 1, 1),
    "GRAY16LE": (Rational(16), 1, 1),
    "GREY": (Rational(8), 1, 1),
    "I420": (Rational(12), 2, 2),
    "IYUV": (Rational(12), 2, 2),
    "NV12": (Rational(12), 2, 2),
    "NV21": (Rational(12), 2, 2),
    "P010": (Rational(24), 2, 2),
    "P010BE": (Rational(24), 2, 2),
    "P010LE": (Rational(24), 2, 2),
    "RGBA": (Rational(32), 1, 1),
    "RGB0": (Rational(32), 1, 1),
    "RGB24": (Rational(24), 1, 1),
    "UYVY": (Rational(16), 2, 1),
    "UYVY422": (Rational(16), 2, 1),
    "Y16": (Rational(16), 1, 1),
    "Y8": (Rational(8), 1, 1),
    "YUV420P": (Rational(12), 2, 2),
    "YUV422P": (Rational(16), 2, 1),
    "YUV444P": (Rational(24), 1, 1),
    "YUY2": (Rational(16), 2, 1),
    "YUYV": (Rational(16), 2, 1),
    "YUYV422": (Rational(16), 2, 1),
    "YV12": (Rational(12), 2, 2),
}

_COMPRESSED_FORMATS = frozenset(
    {
        "AV1",
        "H264",
        "H265",
        "HEVC",
        "JPEG",
        "MJPG",
        "MJPEG",
        "MPEG4",
        "VP8",
        "VP9",
    }
)
