"""Safe and mockable subprocess execution."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from camprobe.errors import DependencyError


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Captured result of a non-interactive command."""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        """Whether the command exited successfully."""
        return self.returncode == 0


class CommandRunner(Protocol):
    """Boundary used by platform backends and parsers in tests."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float = 15.0,
        check: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Execute a command and return its captured result."""
        ...


class SubprocessRunner:
    """Execute argv lists without a shell and with deterministic locale."""

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout: float = 15.0,
        check: bool = False,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Execute a command without a shell using a deterministic locale."""
        if not argv or not all(
            isinstance(arg, str) and "\x00" not in arg for arg in argv
        ):
            raise ValueError("argv must contain non-empty, NUL-free strings")

        process_env = os.environ.copy()
        process_env.update({"LC_ALL": "C", "LANG": "C"})
        if env:
            process_env.update(env)

        try:
            completed = subprocess.run(
                list(argv),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                check=False,
                env=process_env,
            )
        except FileNotFoundError as exc:
            raise DependencyError(
                f"Required executable not found: {argv[0]}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise DependencyError(
                f"Command timed out after {timeout:g}s: {argv[0]}"
            ) from exc

        result = CommandResult(
            tuple(argv),
            completed.returncode,
            completed.stdout,
            completed.stderr,
        )
        if check and not result.ok:
            detail = result.stderr.strip().splitlines()[-1:] or [
                "no diagnostic output"
            ]
            raise DependencyError(
                f"Command failed with exit code {result.returncode}: {argv[0]}: {detail[0]}"
            )
        return result


def find_executable(name: str) -> Path | None:
    """Resolve an executable through PATH without executing it."""
    resolved = shutil.which(name)
    return Path(resolved).resolve() if resolved else None
