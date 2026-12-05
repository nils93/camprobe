"""Validation for short-lived qualification recordings."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from camprobe.models import JsonValue
from camprobe.runner import CommandRunner, SubprocessRunner


def inspect_temporary_recording(
    path: Path,
    *,
    runner: CommandRunner | None = None,
) -> dict[str, JsonValue]:
    """Inspect a temporary stream-copy clip without retaining its path.

    Args:
        path: Existing temporary NUT recording.
        runner: Optional command boundary for tests.

    Returns:
        Strictly JSON-compatible validation evidence. The mapping deliberately
        excludes the temporary filesystem path.
    """
    if not isinstance(path, Path):
        raise TypeError("path must be a pathlib.Path")
    try:
        stat_result = path.stat()
    except OSError:
        return {
            "status": "FAILED",
            "reason": "temporary recording was not created",
            "size_bytes": 0,
        }
    if not path.is_file() or stat_result.st_size <= 0:
        return {
            "status": "FAILED",
            "reason": "temporary recording is empty or not a regular file",
            "size_bytes": max(0, stat_result.st_size),
        }

    command_runner = runner or SubprocessRunner()
    result = command_runner.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            (
                "format=duration,format_name:"
                "stream=codec_name,pix_fmt,width,height,avg_frame_rate"
            ),
            "-of",
            "json",
            str(path),
        ],
        timeout=20.0,
    )
    if not result.ok:
        return {
            "status": "FAILED",
            "reason": (
                "ffprobe could not validate the temporary recording "
                f"(exit {result.returncode})"
            ),
            "size_bytes": stat_result.st_size,
        }

    try:
        document = json.loads(result.stdout)
    except json.JSONDecodeError:
        return {
            "status": "FAILED",
            "reason": "ffprobe returned malformed JSON",
            "size_bytes": stat_result.st_size,
        }
    if not isinstance(document, Mapping):
        return {
            "status": "FAILED",
            "reason": "ffprobe JSON root is not an object",
            "size_bytes": stat_result.st_size,
        }

    streams = document.get("streams")
    stream = (
        streams[0]
        if isinstance(streams, list)
        and streams
        and isinstance(streams[0], Mapping)
        else None
    )
    if stream is None:
        return {
            "status": "FAILED",
            "reason": "temporary recording contains no video stream",
            "size_bytes": stat_result.st_size,
        }

    format_value = document.get("format")
    format_info = format_value if isinstance(format_value, Mapping) else {}
    return {
        "status": "SUPPORTED",
        "reason": None,
        "size_bytes": stat_result.st_size,
        "container": _optional_string(format_info.get("format_name")),
        "duration_seconds": _optional_float(format_info.get("duration")),
        "video_stream": {
            "codec": _optional_string(stream.get("codec_name")),
            "pixel_format": _optional_string(stream.get("pix_fmt")),
            "width": _optional_int(stream.get("width")),
            "height": _optional_int(stream.get("height")),
            "average_frame_rate": _optional_string(
                stream.get("avg_frame_rate")
            ),
        },
    }


def _optional_string(value: Any) -> str | None:
    """Return a non-empty string or ``None``."""
    return value if isinstance(value, str) and value.strip() else None


def _optional_int(value: Any) -> int | None:
    """Return a positive integer or ``None``."""
    return value if isinstance(value, int) and value > 0 else None


def _optional_float(value: Any) -> float | None:
    """Return a non-negative finite float or ``None``."""
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        converted = float(value)
    except ValueError:
        return None
    if not math.isfinite(converted) or converted < 0:
        return None
    return converted
