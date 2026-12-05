"""Versioned canonical JSON reports with collision-safe writes."""

from __future__ import annotations

import json
import os
import platform
import sys
import uuid
from collections.abc import Mapping, Sequence
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from camprobe import __version__
from camprobe.dependencies import check_dependencies
from camprobe.errors import ReportError
from camprobe.models import JsonValue, to_json_value
from camprobe.runner import CommandRunner

SCHEMA_VERSION = "1.0.0"


def system_snapshot(
    runner: CommandRunner | None = None,
) -> dict[str, JsonValue]:
    """Collect reproducibility metadata without probing camera state."""
    dependencies = {
        item.name: to_json_value(item)
        for item in check_dependencies(runner=runner)
    }
    return {
        "platform": platform.system(),
        "platform_release": platform.release(),
        "platform_version": platform.version(),
        "architecture": platform.machine(),
        "python": platform.python_version(),
        "python_executable": sys.executable,
        "dependencies": dependencies,
    }


def build_report(
    *,
    command: str,
    devices: Sequence[Any] = (),
    capability_probes: Sequence[Any] = (),
    benchmarks: Sequence[Any] = (),
    multi_camera: Any = None,
    qualification: Any = None,
    recommendations: Mapping[str, Any] | None = None,
    warnings: Sequence[str] = (),
    errors: Sequence[Mapping[str, Any] | str] = (),
    runner: CommandRunner | None = None,
) -> dict[str, JsonValue]:
    """Build the canonical top-level report envelope."""
    if not command.strip():
        raise ValueError("command must not be empty")
    now = datetime.now(UTC)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "report_id": str(uuid.uuid4()),
        "tool": {
            "name": "camprobe",
            "version": __version__,
            "command": command,
            "created_at": now,
        },
        "system": system_snapshot(runner=runner),
        "devices": list(devices),
        "capability_probes": list(capability_probes),
        "benchmarks": list(benchmarks),
        "multi_camera": multi_camera,
        "qualification": qualification,
        "recommendations": dict(recommendations or {}),
        "artifacts": [],
        "warnings": list(warnings),
        "errors": list(errors),
    }
    converted = to_json_value(report)
    if not isinstance(
        converted, dict
    ):  # pragma: no cover - construction guarantee
        raise TypeError("report envelope did not serialize to an object")
    return converted


def default_report_path(
    report: Mapping[str, JsonValue], base_directory: Path | str = "results"
) -> Path:
    """Create a private, unique result directory and return its report path."""
    base = Path(base_directory).expanduser().resolve()
    base.mkdir(parents=True, exist_ok=True)
    tool = report.get("tool")
    command = (
        tool.get("command", "report") if isinstance(tool, Mapping) else "report"
    )
    report_id = str(report.get("report_id", uuid.uuid4()))[:8]
    timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    directory = base / f"{timestamp}_{_slug(str(command))}_{report_id}"
    try:
        directory.mkdir(mode=0o700)
    except FileExistsError as exc:  # UUID makes this an exceptional collision
        raise ReportError(
            f"Result directory already exists: {directory}"
        ) from exc
    return directory / "report.json"


def write_report(
    report: Mapping[str, Any],
    path: Path | str | None = None,
    *,
    base_directory: Path | str = "results",
) -> Path:
    """Write strict JSON exactly once; existing files are never overwritten."""
    converted = to_json_value(report)
    if not isinstance(converted, dict):
        raise ReportError("A report must be a JSON object")
    _validate_report_structure(converted)
    payload = (
        json.dumps(
            converted,
            ensure_ascii=False,
            allow_nan=False,
            indent=2,
            sort_keys=True,
        )
        + "\n"
    )

    destination = (
        Path(path).expanduser().resolve()
        if path is not None
        else default_report_path(converted, base_directory)
    )
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        descriptor = os.open(
            destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
    except FileExistsError as exc:
        raise ReportError(
            f"Refusing to overwrite existing report: {destination}"
        ) from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        with suppress(OSError):
            destination.unlink(missing_ok=True)
        raise ReportError(
            f"Could not write report {destination}: {exc}"
        ) from exc
    return destination


def load_report(path: Path | str) -> dict[str, JsonValue]:
    """Load one supported report with strict structural checks."""
    source = Path(path).expanduser().resolve()
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReportError(
            f"Could not read JSON report {source}: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise ReportError(f"Report root must be an object: {source}")
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise ReportError(
            f"Unsupported schema_version {raw.get('schema_version')!r} in {source}"
        )
    try:
        converted = to_json_value(raw)
    except (TypeError, ValueError) as exc:
        raise ReportError(
            f"Report contains invalid JSON values: {source}: {exc}"
        ) from exc
    assert isinstance(converted, dict)
    _validate_report_structure(converted)
    return converted


def _slug(value: str) -> str:
    slug = "".join(
        character.lower() if character.isalnum() else "-" for character in value
    )
    return "-".join(part for part in slug.split("-") if part)[:40] or "report"


def _validate_report_structure(report: Mapping[str, JsonValue]) -> None:
    if report.get("schema_version") != SCHEMA_VERSION:
        raise ReportError(
            f"Unsupported schema_version: {report.get('schema_version')!r}; "
            f"expected {SCHEMA_VERSION}"
        )
    required = {
        "report_id",
        "tool",
        "system",
        "devices",
        "capability_probes",
        "benchmarks",
        "warnings",
        "errors",
    }
    missing = sorted(required - report.keys())
    if missing:
        raise ReportError(
            f"Report is missing required fields: {', '.join(missing)}"
        )
    tool = report.get("tool")
    if not isinstance(tool, Mapping) or not all(
        isinstance(tool.get(key), str) and tool.get(key)
        for key in ("name", "version", "command", "created_at")
    ):
        raise ReportError("Report tool metadata is incomplete")
    for field in (
        "devices",
        "capability_probes",
        "benchmarks",
        "warnings",
        "errors",
    ):
        if not isinstance(report.get(field), list):
            raise ReportError(f"Report field {field!r} must be an array")
    qualification = report.get("qualification")
    if qualification is not None and not isinstance(qualification, Mapping):
        raise ReportError(
            "Report field 'qualification' must be an object or null"
        )
    benchmarks = report.get("benchmarks")
    assert isinstance(benchmarks, list)
    for index, benchmark in enumerate(benchmarks):
        if not isinstance(benchmark, Mapping):
            raise ReportError(f"Benchmark {index} must be an object")
        benchmark_required = {
            "request",
            "status",
            "packets",
            "timestamp_source",
            "metadata",
        }
        missing_benchmark = benchmark_required - benchmark.keys()
        if missing_benchmark:
            raise ReportError(
                f"Benchmark {index} is missing: {', '.join(sorted(missing_benchmark))}"
            )
        request = benchmark.get("request")
        if not isinstance(request, Mapping):
            raise ReportError(f"Benchmark {index} request must be an object")
        request_required = {
            "device",
            "width",
            "height",
            "fps",
            "pixel_format",
            "duration_seconds",
        }
        missing_request = request_required - request.keys()
        if missing_request:
            raise ReportError(
                f"Benchmark {index} request is missing: {', '.join(sorted(missing_request))}"
            )
        fps = request.get("fps")
        if (
            not isinstance(fps, Mapping)
            or not isinstance(fps.get("numerator"), int)
            or not isinstance(fps.get("denominator"), int)
            or fps.get("denominator") == 0
        ):
            raise ReportError(f"Benchmark {index} has an invalid rational FPS")
