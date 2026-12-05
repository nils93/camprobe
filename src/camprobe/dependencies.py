"""External dependency diagnostics."""

from __future__ import annotations

import platform
import re
from dataclasses import dataclass

from camprobe.runner import CommandRunner, SubprocessRunner, find_executable


@dataclass(frozen=True, slots=True)
class DependencyCheck:
    """Availability and capability details for one external dependency."""

    name: str
    required: bool
    available: bool
    path: str | None
    version: str | None
    reason: str | None = None
    capabilities: tuple[str, ...] = ()


def _version_line(
    name: str, runner: CommandRunner
) -> tuple[str | None, str | None]:
    result = runner.run([name, "-version"], timeout=5.0)
    text = result.stdout or result.stderr
    first_line = text.splitlines()[0].strip() if text.splitlines() else None
    return first_line, None if result.ok else f"exit code {result.returncode}"


def check_dependencies(
    runner: CommandRunner | None = None,
    *,
    require_v4l2: bool = True,
) -> list[DependencyCheck]:
    """Return dependency availability without raising.

    Args:
        runner: Optional command boundary for tests.
        require_v4l2: Whether Linux V4L2 discovery is required. Automatic
            qualification needs it; explicit manual capture does not.

    Returns:
        Availability, version, and capability details for active-platform
        dependencies.
    """
    active_runner = runner or SubprocessRunner()
    checks: list[DependencyCheck] = []
    for name, required in (("ffmpeg", True), ("ffprobe", True)):
        path = find_executable(name)
        if path is None:
            checks.append(
                DependencyCheck(
                    name, required, False, None, None, "not on PATH"
                )
            )
            continue
        version, reason = _version_line(name, active_runner)
        capabilities: tuple[str, ...] = ()
        if name == "ffmpeg" and reason is None:
            help_result = active_runner.run(
                [name, "-hide_banner", "-h", "full"], timeout=10.0
            )
            if "stats_mux_pre" in help_result.stdout + help_result.stderr:
                capabilities = ("packet_stats_mux_pre",)
            else:
                reason = "FFmpeg lacks -stats_mux_pre (FFmpeg 6+ is required)"
        checks.append(
            DependencyCheck(
                name,
                required,
                reason is None,
                str(path),
                version,
                reason,
                capabilities,
            )
        )

    if platform.system() == "Linux":
        path = find_executable("v4l2-ctl")
        if path is None:
            checks.append(
                DependencyCheck(
                    "v4l2-ctl",
                    require_v4l2,
                    False,
                    None,
                    None,
                    "install v4l-utils for capability and control introspection",
                )
            )
        else:
            result = active_runner.run(["v4l2-ctl", "--version"], timeout=5.0)
            match = re.search(
                r"v4l2-ctl\s+(\S+)", result.stdout + result.stderr
            )
            checks.append(
                DependencyCheck(
                    "v4l2-ctl",
                    require_v4l2,
                    result.ok,
                    str(path),
                    match.group(1) if match else None,
                    None if result.ok else f"exit code {result.returncode}",
                )
            )
    return checks
