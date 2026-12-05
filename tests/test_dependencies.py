"""Tests for platform-aware dependency requirements."""

from __future__ import annotations

from pathlib import Path

from camprobe import dependencies
from camprobe.dependencies import check_dependencies
from camprobe.runner import CommandResult
from tests.test_devices import FakeCommandRunner, command_result


def test_v4l2_requirement_depends_on_capture_workflow(
    monkeypatch,
) -> None:
    def handle(argv: tuple[str, ...]) -> CommandResult:
        if argv == ("ffmpeg", "-version"):
            return command_result(argv, stdout="ffmpeg version fixture")
        if argv == ("ffprobe", "-version"):
            return command_result(argv, stdout="ffprobe version fixture")
        if argv == ("ffmpeg", "-hide_banner", "-h", "full"):
            return command_result(argv, stdout="-stats_mux_pre")
        if argv == ("v4l2-ctl", "--version"):
            return command_result(argv, stdout="v4l2-ctl 1.30.0")
        raise AssertionError(f"unexpected command: {argv!r}")

    runner = FakeCommandRunner(handle)
    monkeypatch.setattr(dependencies.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        dependencies,
        "find_executable",
        lambda name: Path("/fixture") / name,
    )

    automatic = check_dependencies(runner, require_v4l2=True)
    manual = check_dependencies(runner, require_v4l2=False)

    automatic_v4l2 = next(item for item in automatic if item.name == "v4l2-ctl")
    manual_v4l2 = next(item for item in manual if item.name == "v4l2-ctl")
    assert automatic_v4l2.required is True
    assert manual_v4l2.required is False
