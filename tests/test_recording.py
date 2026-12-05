"""Tests for structural validation of temporary qualification clips."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from camprobe.capture.recording import inspect_temporary_recording
from camprobe.runner import CommandResult


class FakeRunner:
    """Return a configured ffprobe response and retain its argv."""

    def __init__(self, result: CommandResult) -> None:
        self.result = result
        self.calls: list[tuple[str, ...]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float = 15.0,
        check: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        del timeout, check, env
        self.calls.append(tuple(argv))
        return self.result


def test_inspection_reports_stream_metadata_without_temporary_path(
    tmp_path: Path,
) -> None:
    clip = tmp_path / "secret-workspace" / "clip.nut"
    clip.parent.mkdir()
    clip.write_bytes(b"temporary camera bytes")
    stdout = json.dumps(
        {
            "streams": [
                {
                    "codec_name": "mjpeg",
                    "pix_fmt": "yuvj422p",
                    "width": 1280,
                    "height": 720,
                    "avg_frame_rate": "30/1",
                }
            ],
            "format": {
                "duration": "10.034",
                "format_name": "nut",
            },
        }
    )
    command = ("ffprobe", "<fake>")
    runner = FakeRunner(
        CommandResult(
            argv=command,
            returncode=0,
            stdout=stdout,
            stderr="",
        )
    )

    evidence = inspect_temporary_recording(clip, runner=runner)

    assert evidence["status"] == "SUPPORTED"
    assert evidence["size_bytes"] == len(b"temporary camera bytes")
    assert evidence["duration_seconds"] == 10.034
    assert evidence["video_stream"]["width"] == 1280
    assert runner.calls[0][-1] == str(clip)
    assert str(tmp_path) not in json.dumps(evidence)


def test_inspection_fails_cleanly_for_missing_or_empty_clip(
    tmp_path: Path,
) -> None:
    missing = inspect_temporary_recording(tmp_path / "missing.nut")
    empty_path = tmp_path / "empty.nut"
    empty_path.touch()
    empty = inspect_temporary_recording(empty_path)

    assert missing["status"] == "FAILED"
    assert missing["size_bytes"] == 0
    assert empty["status"] == "FAILED"
    assert empty["size_bytes"] == 0
