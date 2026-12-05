"""Build platform-specific FFmpeg input arguments."""

from __future__ import annotations

import math
import platform
import re
import stat
from collections.abc import Sequence
from pathlib import Path

from camprobe.errors import CaptureError, DeviceError
from camprobe.models import CaptureRequest

_LINUX_FORMATS = {
    "MJPG": "mjpeg",
    "JPEG": "mjpeg",
    "YUYV": "yuyv422",
    "YUY2": "yuyv422",
    "UYVY": "uyvy422",
    "NV12": "nv12",
    "NV21": "nv21",
    "GREY": "gray",
    "Y8": "gray",
    "H264": "h264",
    "HEVC": "hevc",
}


def linux_input_format(pixel_format: str) -> str:
    """Map common V4L2 FOURCC names to FFmpeg input-format names."""
    normalized = pixel_format.strip().upper()
    return _LINUX_FORMATS.get(normalized, pixel_format.strip().lower())


def _validate_linux_device(device: str, *, verify_filesystem: bool) -> None:
    if not (
        re.fullmatch(r"/dev/video\d+", device)
        or device.startswith("/dev/v4l/by-id/")
        or device.startswith("/dev/v4l/by-path/")
    ):
        raise DeviceError(
            "Linux camera selectors must be /dev/videoN or a /dev/v4l/by-id|by-path symlink"
        )
    if not verify_filesystem:
        return

    path = Path(device)
    try:
        resolved = path.resolve(strict=True)
        mode = resolved.stat().st_mode
    except OSError as exc:
        raise DeviceError(
            f"Camera device does not exist or is inaccessible: {device}"
        ) from exc
    if resolved.parent != Path("/dev") or not re.fullmatch(
        r"video\d+", resolved.name
    ):
        raise DeviceError(
            f"Camera selector resolves outside /dev/videoN: {device}"
        )
    if not stat.S_ISCHR(mode):
        raise DeviceError(
            f"Camera selector is not a character device: {device}"
        )


def build_input_args(
    request: CaptureRequest, *, system: str | None = None
) -> tuple[list[str], str, str]:
    """Return FFmpeg input args, backend name, and byte-rate semantics."""
    active_system = system or platform.system()
    fps = str(request.fps)
    size = f"{request.width}x{request.height}"

    if active_system == "Linux":
        _validate_linux_device(
            request.device,
            verify_filesystem=system is None and platform.system() == "Linux",
        )
        return (
            [
                "-f",
                "video4linux2",
                "-input_format",
                linux_input_format(request.pixel_format),
                "-video_size",
                size,
                "-framerate",
                fps,
                "-i",
                request.device,
            ],
            "video4linux2",
            "v4l2_demuxed_packet_payload_excluding_usb_overhead",
        )

    if active_system == "Darwin":
        capture_selector = request.capture_selector or request.device
        if "\x00" in capture_selector or not capture_selector:
            raise DeviceError("Invalid AVFoundation device identifier")
        selector = (
            capture_selector
            if capture_selector.endswith(":none")
            else f"{capture_selector}:none"
        )
        return (
            [
                "-f",
                "avfoundation",
                "-drop_late_frames",
                "0",
                "-pixel_format",
                request.pixel_format.lower(),
                "-video_size",
                size,
                "-framerate",
                fps,
                "-i",
                selector,
            ],
            "avfoundation",
            "avfoundation_delivered_buffer_payload_not_usb_transport",
        )

    raise DeviceError(f"Unsupported operating system: {active_system}")


def build_ffmpeg_capture_command(
    request: CaptureRequest,
    *,
    ffmpeg: str = "ffmpeg",
    system: str | None = None,
    output_path: Path | None = None,
    output_duration_seconds: float | None = None,
) -> tuple[tuple[str, ...], str, str]:
    """Build a no-decode, timestamp-passthrough telemetry command.

    Args:
        request: Explicit input mode and capture duration.
        ffmpeg: FFmpeg executable name or path.
        system: Platform override used by tests.
        output_path: Optional new file for a temporary NUT stream-copy clip.
        output_duration_seconds: Optional duration for a shortened NUT output.
            When set, full-duration packet telemetry is written through a
            second null output from the same input capture.

    Returns:
        Command arguments, backend name, and payload-byte semantics.

    Raises:
        CaptureError: If the temporary output path is unsafe or already exists.
        ValueError: If the shortened-output duration is invalid.
    """
    input_args, backend, semantics = build_input_args(request, system=system)
    output_args = _temporary_output_args(output_path)
    if output_duration_seconds is not None:
        _validate_output_duration(
            output_duration_seconds,
            request_duration_seconds=request.duration_seconds,
            output_path=output_path,
        )
        argv: Sequence[str] = [
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-debug_ts",
            "-loglevel",
            "info",
            *input_args,
            *_mapped_video_output_args(output_duration_seconds),
            *output_args,
            *_mapped_video_output_args(
                request.duration_seconds,
                include_packet_stats=True,
            ),
            "-f",
            "null",
            "-",
        ]
        return tuple(argv), backend, semantics

    argv: Sequence[str] = [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-debug_ts",
        "-loglevel",
        "info",
        *input_args,
        *_mapped_video_output_args(
            request.duration_seconds,
            include_packet_stats=True,
        ),
        *output_args,
    ]
    return tuple(argv), backend, semantics


def _mapped_video_output_args(
    duration_seconds: float,
    *,
    include_packet_stats: bool = False,
) -> list[str]:
    """Return one stream-copy output's common mapping arguments."""
    arguments = [
        "-map",
        "0:v:0",
        "-an",
        "-sn",
        "-dn",
        "-c:v",
        "copy",
        "-fps_mode",
        "passthrough",
        "-t",
        f"{duration_seconds:.6f}",
    ]
    if include_packet_stats:
        arguments.extend(
            [
                "-stats_mux_pre:v:0",
                "pipe:1",
                "-stats_mux_pre_fmt:v:0",
                "{n}|{pts}|{tb}|{size}|{key}",
            ]
        )
    return arguments


def _validate_output_duration(
    duration_seconds: float,
    *,
    request_duration_seconds: float,
    output_path: Path | None,
) -> None:
    """Validate a shortened file output against its full input request."""
    if output_path is None:
        raise ValueError("output_duration_seconds requires an output_path")
    if (
        isinstance(duration_seconds, bool)
        or not isinstance(duration_seconds, (int, float))
        or not math.isfinite(duration_seconds)
        or duration_seconds <= 0
    ):
        raise ValueError("output_duration_seconds must be positive and finite")
    if duration_seconds > request_duration_seconds:
        raise ValueError(
            "output_duration_seconds must not exceed request.duration_seconds"
        )


def _temporary_output_args(output_path: Path | None) -> list[str]:
    """Return null-output or safe temporary stream-copy output arguments."""
    if output_path is None:
        return ["-f", "null", "-"]
    if not isinstance(output_path, Path):
        raise TypeError("output_path must be a pathlib.Path or None")

    destination = output_path.expanduser().resolve()
    if "\x00" in str(destination):
        raise CaptureError("Temporary recording path contains a null byte")
    if not destination.parent.is_dir():
        raise CaptureError(
            f"Temporary recording directory does not exist: "
            f"{destination.parent}"
        )
    if destination.exists():
        raise CaptureError(
            f"Refusing to overwrite temporary recording: {destination}"
        )
    return ["-f", "nut", str(destination)]
