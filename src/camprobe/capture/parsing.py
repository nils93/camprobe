"""Parsers for FFmpeg packet telemetry and negotiated stream diagnostics."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from camprobe.models import PacketSample

_STATS_LINE = re.compile(
    r"^(?P<index>\d+)\|(?P<pts>-?\d+)\|(?P<num>\d+)/(?P<den>\d+)\|"
    r"(?P<size>\d+)\|(?P<key>[KN])$"
)
_DEBUG_TS_MUXER_PREFIX = re.compile(
    r"^\[vost#(?P<output>\d+):(?P<stream>\d+)"
    r"(?:/[^\] ]+)?(?:\s+@\s+[^]]+)?\]\s+muxer\s+<-\s+(?P<body>.+)$"
)
_DEBUG_TS_PTS_TIME = re.compile(r"(?:^|\s)pts_time:(?P<value>\S+)")
_DEBUG_TS_SIZE = re.compile(r"(?:^|\s)size:(?P<value>\d+)(?:\s|$)")
_VIDEO_STREAM = re.compile(
    r"Stream #\d+:\d+(?:\[[^]]+])?(?:\([^)]*\))?: Video: (?P<body>.+)"
)
_DIMENSIONS = re.compile(r"(?<!\d)(?P<width>\d{2,5})x(?P<height>\d{2,5})(?!\d)")
_FPS = re.compile(r"(?<![\w.])(?P<fps>\d+(?:\.\d+)?)\s+fps(?:[,\s]|$)")
_TBR = re.compile(r"(?<![\w.])(?P<tbr>\d+(?:\.\d+)?)\s+tbr(?:[,\s]|$)")


@dataclass(frozen=True, slots=True)
class NegotiatedVideo:
    """Video-stream properties parsed from FFmpeg input diagnostics."""

    codec: str | None
    pixel_format: str | None
    width: int | None
    height: int | None
    reported_fps: float | None
    raw_line: str
    rate_hint_fps: float | None = None
    rate_hint_source: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Return negotiated properties with their diagnostic provenance."""
        return {
            "codec": self.codec,
            "decoded_pixel_format": self.pixel_format,
            "width": self.width,
            "height": self.height,
            "reported_fps": self.reported_fps,
            "rate_hint_fps": self.rate_hint_fps,
            "rate_hint_source": self.rate_hint_source,
            "source": "ffmpeg_input_stream_diagnostic",
        }


def parse_stats_line(
    line: str, host_observed_ns: int | None = None
) -> PacketSample | None:
    """Parse one explicitly formatted ``stats_mux_pre`` line."""
    match = _STATS_LINE.fullmatch(line.strip())
    if not match:
        return None
    denominator = int(match.group("den"))
    if denominator == 0:
        return None
    pts_seconds = float(
        int(match.group("pts")) * Fraction(int(match.group("num")), denominator)
    )
    return PacketSample(
        pts_seconds=pts_seconds,
        size_bytes=int(match.group("size")),
        keyframe=match.group("key") == "K",
        host_observed_ns=host_observed_ns,
    )


def parse_debug_ts_muxer_line(
    line: str,
    *,
    output_index: int,
    host_observed_ns: int | None = None,
) -> PacketSample | None:
    """Parse one FFmpeg ``-debug_ts`` video-muxer packet line.

    Only the first video stream of the requested output is accepted. This
    prevents packets from a shortened validation output from contaminating
    telemetry for the full-duration output.

    Args:
        line: One FFmpeg diagnostic line.
        output_index: FFmpeg output index that covers the full request.
        host_observed_ns: Optional host time when the line was consumed.

    Returns:
        A packet sample, or ``None`` when the line is not matching telemetry.
    """
    if isinstance(output_index, bool) or not isinstance(output_index, int):
        raise TypeError("output_index must be an integer")
    if output_index < 0:
        raise ValueError("output_index must be non-negative")

    match = _DEBUG_TS_MUXER_PREFIX.fullmatch(line.strip())
    if (
        match is None
        or int(match.group("output")) != output_index
        or int(match.group("stream")) != 0
    ):
        return None

    body = match.group("body")
    pts_match = _DEBUG_TS_PTS_TIME.search(body)
    size_match = _DEBUG_TS_SIZE.search(body)
    if pts_match is None or size_match is None:
        return None
    pts_seconds = _optional_finite_float(pts_match.group("value"))
    size_bytes = _optional_non_negative_int(size_match.group("value"))
    if pts_seconds is None or size_bytes is None:
        return None
    return PacketSample(
        pts_seconds=pts_seconds,
        size_bytes=size_bytes,
        keyframe=None,
        host_observed_ns=host_observed_ns,
    )


def parse_ffprobe_packets(stdout: str) -> tuple[PacketSample, ...] | None:
    """Parse packet telemetry from an ffprobe JSON document.

    ``None`` denotes malformed output. An empty tuple denotes a valid document
    that contains no video packets.
    """
    try:
        document = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(document, Mapping):
        return None
    raw_packets = document.get("packets")
    if not isinstance(raw_packets, list):
        return None

    packets: list[PacketSample] = []
    for raw_packet in raw_packets:
        if not isinstance(raw_packet, Mapping):
            return None
        pts_seconds = _optional_finite_float(raw_packet.get("pts_time"))
        size_bytes = _optional_non_negative_int(raw_packet.get("size"))
        if pts_seconds is None or size_bytes is None:
            return None
        flags = raw_packet.get("flags")
        keyframe = "K" in flags if isinstance(flags, str) else None
        packets.append(
            PacketSample(
                pts_seconds=pts_seconds,
                size_bytes=size_bytes,
                keyframe=keyframe,
                host_observed_ns=None,
            )
        )
    return tuple(packets)


def parse_negotiated_video(stderr: str) -> NegotiatedVideo | None:
    """Parse the first input video stream line, never the later output line."""
    for line in stderr.splitlines():
        match = _VIDEO_STREAM.search(line)
        if not match:
            continue
        body = match.group("body")
        dimensions = _DIMENSIONS.search(body)
        fps_match = _FPS.search(body)
        tbr_match = _TBR.search(body) if fps_match is None else None
        prefix = body[: dimensions.start()] if dimensions else body
        fields = [field.strip() for field in prefix.split(",") if field.strip()]
        codec = fields[0].split()[0] if fields else None
        pixel_format = (
            fields[1].split("(", 1)[0].strip() if len(fields) > 1 else None
        )
        return NegotiatedVideo(
            codec=codec,
            pixel_format=pixel_format,
            width=int(dimensions.group("width")) if dimensions else None,
            height=int(dimensions.group("height")) if dimensions else None,
            reported_fps=float(fps_match.group("fps")) if fps_match else None,
            raw_line=line.strip(),
            rate_hint_fps=(
                float(tbr_match.group("tbr")) if tbr_match else None
            ),
            rate_hint_source="ffmpeg_tbr" if tbr_match else None,
        )
    return None


def _optional_finite_float(value: Any) -> float | None:
    """Return a finite number represented by a JSON number or string."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        converted = float(value)
    except ValueError:
        return None
    return converted if math.isfinite(converted) else None


def _optional_non_negative_int(value: Any) -> int | None:
    """Return a non-negative integer represented by a JSON integer or string."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if not isinstance(value, str) or not value.isdigit():
        return None
    return int(value)


def classify_capture_error(stderr: str) -> str | None:
    """Return a stable error code for common backend diagnostics."""
    lowered = stderr.lower()
    patterns = (
        (
            "DEVICE_PERMISSION_DENIED",
            ("permission denied", "not authorized", "access denied"),
        ),
        (
            "DEVICE_BUSY",
            ("device or resource busy", "device is busy", "already in use"),
        ),
        (
            "UNSUPPORTED_MODE",
            (
                "not supported by the device",
                "invalid argument",
                "cannot set format",
                "unsupported frame rate",
            ),
        ),
        (
            "DEVICE_DISCONNECTED",
            ("no such device", "device disconnected", "input/output error"),
        ),
    )
    for code, needles in patterns:
        if any(needle in lowered for needle in needles):
            return code
    return "CAPTURE_FAILED" if stderr.strip() else None
