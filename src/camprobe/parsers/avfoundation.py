"""Parse FFmpeg diagnostics emitted by the AVFoundation input backend.

FFmpeg writes AVFoundation discovery and capability hints to stderr rather
than exposing a stable machine-readable API.  This parser therefore keeps its
claims deliberately narrow:

* device indices and names come only from the ``video devices`` section;
* resolution/FPS ranges are retained as ranges;
* pixel formats are retained separately from those ranges.

In particular, the two capability lists are never combined.  FFmpeg's
diagnostic does not establish that every pixel format works with every
resolution and frame-rate range.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction

_ANSI_ESCAPE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_LOG_PREFIX = re.compile(r"^\s*\[[^\]\r\n]*@[^\]\r\n]*\]\s*")
_INDEXED_DEVICE = re.compile(r"^\[(?P<index>\d+)\]\s+(?P<name>.+?)\s*$")
_RATE_TOKEN = r"(?:\d+(?:\.\d+)?|\d+/\d+)"
_MODE_RANGE = re.compile(
    rf"(?P<width>\d{{1,6}})x(?P<height>\d{{1,6}})\s*@\s*"
    rf"\[\s*(?P<minimum>{_RATE_TOKEN})\s+(?P<maximum>{_RATE_TOKEN})\s*\]"
    rf"\s*fps\b",
    re.IGNORECASE,
)
_DISCRETE_MODE = re.compile(
    rf"(?P<width>\d{{1,6}})x(?P<height>\d{{1,6}})\s*@\s*"
    rf"(?P<rate>{_RATE_TOKEN})\s*fps\b",
    re.IGNORECASE,
)
_PIXEL_FORMAT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_REPEATED_LOG_SUMMARY = re.compile(
    r"^last message repeated \d+ times?$",
    re.IGNORECASE,
)

_VIDEO_HEADER = "avfoundation video devices:"
_AUDIO_HEADER = "avfoundation audio devices:"
_MODES_HEADER = "supported modes:"
_PIXEL_FORMATS_HEADER = "supported pixel formats:"

_PERMISSION_MARKERS = (
    "permission denied",
    "not authorized",
    "not authorised",
    "authorization denied",
    "authorisation denied",
    "access denied",
    "camera access was denied",
)


class DeviceListingStatus(StrEnum):
    """Outcome of parsing one AVFoundation device-listing diagnostic."""

    OK = "ok"
    NO_DEVICES = "no_devices"
    PERMISSION_DENIED = "permission_denied"
    EMPTY_OUTPUT = "empty_output"
    UNRECOGNIZED = "unrecognized"


@dataclass(frozen=True, slots=True)
class AVFoundationVideoDevice:
    """One video selector printed by FFmpeg."""

    index: int
    name: str

    def __post_init__(self) -> None:
        if isinstance(self.index, bool) or not isinstance(self.index, int):
            raise TypeError("index must be an integer")
        if self.index < 0:
            raise ValueError("index must be non-negative")
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("name must be a non-empty string")

    @property
    def selector(self) -> str:
        """The FFmpeg video-only selector for this index."""
        return f"{self.index}:none"

    def to_dict(self) -> dict[str, object]:
        """Return this device as a JSON-compatible mapping."""
        return {
            "index": self.index,
            "name": self.name,
            "selector": self.selector,
        }


@dataclass(frozen=True, slots=True)
class AVFoundationDeviceListing:
    """Parsed video-device listing and non-fatal diagnostic state."""

    devices: tuple[AVFoundationVideoDevice, ...]
    status: DeviceListingStatus
    video_section_seen: bool
    permission_denied: bool = False
    assumed_video_section: bool = False

    def to_dict(self) -> dict[str, object]:
        """Return this listing as a JSON-compatible mapping."""
        return {
            "status": self.status.value,
            "devices": [device.to_dict() for device in self.devices],
            "video_section_seen": self.video_section_seen,
            "permission_denied": self.permission_denied,
            "assumed_video_section": self.assumed_video_section,
        }


@dataclass(frozen=True, slots=True)
class AVFoundationModeRange:
    """A resolution and FPS range printed in ``Supported modes``."""

    width: int
    height: int
    minimum_fps: float
    maximum_fps: float

    def __post_init__(self) -> None:
        for name in ("width", "height"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{name} must be an integer")
            if value <= 0:
                raise ValueError(f"{name} must be positive")
        for name in ("minimum_fps", "maximum_fps"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"{name} must be a real number")
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be finite and positive")
        if self.minimum_fps > self.maximum_fps:
            raise ValueError("minimum_fps must not exceed maximum_fps")

    @property
    def is_discrete(self) -> bool:
        """Whether the minimum and maximum frame rates are equal."""
        return self.minimum_fps == self.maximum_fps

    def to_dict(self) -> dict[str, object]:
        """Return this mode range as a JSON-compatible mapping."""
        return {
            "width": self.width,
            "height": self.height,
            "minimum_fps": self.minimum_fps,
            "maximum_fps": self.maximum_fps,
            "is_discrete": self.is_discrete,
        }


@dataclass(frozen=True, slots=True)
class AVFoundationCapabilities:
    """Partial capabilities obtained from an FFmpeg error diagnostic."""

    mode_ranges: tuple[AVFoundationModeRange, ...]
    pixel_formats: tuple[str, ...]
    modes_section_seen: bool
    pixel_formats_section_seen: bool
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Return these capabilities as a JSON-compatible mapping."""
        return {
            "mode_ranges": [mode.to_dict() for mode in self.mode_ranges],
            "supported_pixel_formats": list(self.pixel_formats),
            "modes_section_seen": self.modes_section_seen,
            "pixel_formats_section_seen": self.pixel_formats_section_seen,
            # The diagnostics expose independent lists, not valid combinations.
            "pixel_format_mode_combinations": None,
            "pixel_format_mode_combinations_known": False,
            "warnings": list(self.warnings),
        }


def parse_avfoundation_devices(output: str) -> AVFoundationDeviceListing:
    """Parse video devices while ignoring AVFoundation's audio section.

    Empty, permission-denied, and unrecognized diagnostics return an explicit
    status rather than raising.  Duplicate names are intentionally preserved:
    the numeric index, not the display name, is FFmpeg's unambiguous selector.
    """
    if not isinstance(output, str):
        raise TypeError("output must be a string")

    bodies = [_message_body(line) for line in output.splitlines()]
    lowered_output = output.casefold()
    permission_denied = any(
        marker in lowered_output for marker in _PERMISSION_MARKERS
    )
    video_section_seen = any(
        body.casefold() == _VIDEO_HEADER for body in bodies
    )
    any_media_header = any(
        body.casefold() in {_VIDEO_HEADER, _AUDIO_HEADER} for body in bodies
    )

    section: str | None = None
    devices: list[AVFoundationVideoDevice] = []
    assumed_video_section = False

    for body in bodies:
        folded = body.casefold()
        if folded == _VIDEO_HEADER:
            section = "video"
            continue
        if folded == _AUDIO_HEADER:
            section = "audio"
            continue

        match = _INDEXED_DEVICE.fullmatch(body)
        if match is None:
            continue
        if section == "video":
            devices.append(
                AVFoundationVideoDevice(
                    index=int(match.group("index")),
                    name=match.group("name"),
                )
            )
        elif section is None and not any_media_header:
            # This supports fixtures/logging systems that retain the numbered
            # entries but strip the explanatory FFmpeg header.  Never use the
            # fallback when an audio header makes the media type ambiguous.
            assumed_video_section = True
            devices.append(
                AVFoundationVideoDevice(
                    index=int(match.group("index")),
                    name=match.group("name"),
                )
            )

    if devices:
        status = DeviceListingStatus.OK
    elif permission_denied:
        status = DeviceListingStatus.PERMISSION_DENIED
    elif not output.strip():
        status = DeviceListingStatus.EMPTY_OUTPUT
    elif video_section_seen:
        status = DeviceListingStatus.NO_DEVICES
    else:
        status = DeviceListingStatus.UNRECOGNIZED

    return AVFoundationDeviceListing(
        devices=tuple(devices),
        status=status,
        video_section_seen=video_section_seen,
        permission_denied=permission_denied,
        assumed_video_section=assumed_video_section,
    )


def parse_avfoundation_capabilities(output: str) -> AVFoundationCapabilities:
    """Parse independent mode-range and pixel-format sections."""
    if not isinstance(output, str):
        raise TypeError("output must be a string")

    mode_ranges: list[AVFoundationModeRange] = []
    pixel_formats: list[str] = []
    warnings: list[str] = []
    modes_section_seen = False
    pixel_formats_section_seen = False
    active_section: str | None = None

    for raw_line in output.splitlines():
        body = _message_body(raw_line)
        folded = body.casefold()
        if folded == _MODES_HEADER:
            modes_section_seen = True
            active_section = "modes"
            continue
        if folded == _PIXEL_FORMATS_HEADER:
            pixel_formats_section_seen = True
            active_section = "pixel_formats"
            continue
        if active_section is not None and _REPEATED_LOG_SUMMARY.fullmatch(body):
            continue

        if active_section == "modes":
            mode = _parse_mode_range(body)
            if mode is not None:
                if mode not in mode_ranges:
                    mode_ranges.append(mode)
                continue
            if _looks_like_mode(body):
                warnings.append(
                    f"ignored malformed supported-mode line: {body!r}"
                )
                continue
            if body:
                active_section = None

        elif active_section == "pixel_formats":
            formats = _parse_pixel_format_line(body)
            if formats:
                for pixel_format in formats:
                    if pixel_format not in pixel_formats:
                        pixel_formats.append(pixel_format)
                continue
            if body:
                active_section = None

    if modes_section_seen and not mode_ranges:
        warnings.append(
            "supported modes section contained no parseable mode ranges"
        )
    if pixel_formats_section_seen and not pixel_formats:
        warnings.append(
            "supported pixel formats section contained no parseable formats"
        )

    return AVFoundationCapabilities(
        mode_ranges=tuple(mode_ranges),
        pixel_formats=tuple(pixel_formats),
        modes_section_seen=modes_section_seen,
        pixel_formats_section_seen=pixel_formats_section_seen,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def parse_supported_modes(output: str) -> tuple[AVFoundationModeRange, ...]:
    """Return only the independent resolution/FPS ranges."""
    return parse_avfoundation_capabilities(output).mode_ranges


def parse_supported_pixel_formats(output: str) -> tuple[str, ...]:
    """Return only the advertised AVFoundation delivered pixel formats."""
    return parse_avfoundation_capabilities(output).pixel_formats


def _message_body(line: str) -> str:
    line = _ANSI_ESCAPE.sub("", line.rstrip("\r\n"))
    # Some builds prepend more than one FFmpeg log component.  Remove only
    # bracketed components containing an ``@`` so a genuine ``[0] Device``
    # entry remains intact.
    while _LOG_PREFIX.match(line):
        line = _LOG_PREFIX.sub("", line, count=1)
    return line.strip()


def _parse_mode_range(body: str) -> AVFoundationModeRange | None:
    match = _MODE_RANGE.search(body)
    if match is not None:
        minimum = _parse_rate(match.group("minimum"))
        maximum = _parse_rate(match.group("maximum"))
    else:
        match = _DISCRETE_MODE.search(body)
        if match is None:
            return None
        minimum = maximum = _parse_rate(match.group("rate"))

    if minimum is None or maximum is None or minimum > maximum:
        return None
    try:
        return AVFoundationModeRange(
            width=int(match.group("width")),
            height=int(match.group("height")),
            minimum_fps=minimum,
            maximum_fps=maximum,
        )
    except (TypeError, ValueError):
        return None


def _parse_rate(value: str) -> float | None:
    try:
        rate = float(Fraction(value))
    except (ValueError, ZeroDivisionError):
        return None
    return rate if math.isfinite(rate) and rate > 0 else None


def _looks_like_mode(body: str) -> bool:
    return "x" in body.casefold() and ("@" in body or "fps" in body.casefold())


def _parse_pixel_format_line(body: str) -> tuple[str, ...]:
    candidate = body.strip()
    if not candidate:
        return ()
    parts = tuple(part.strip() for part in candidate.split(","))
    if all(_PIXEL_FORMAT.fullmatch(part) for part in parts):
        return parts
    return ()


# Short aliases read naturally in platform discovery call sites.
parse_device_listing = parse_avfoundation_devices
parse_capabilities = parse_avfoundation_capabilities


__all__ = [
    "AVFoundationCapabilities",
    "AVFoundationDeviceListing",
    "AVFoundationModeRange",
    "AVFoundationVideoDevice",
    "DeviceListingStatus",
    "parse_avfoundation_capabilities",
    "parse_avfoundation_devices",
    "parse_capabilities",
    "parse_device_listing",
    "parse_supported_modes",
    "parse_supported_pixel_formats",
]
