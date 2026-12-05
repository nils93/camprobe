"""camprobe command-line interface."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from camprobe import __version__
from camprobe.benchmarking import run_benchmark, run_multi_camera
from camprobe.dependencies import check_dependencies
from camprobe.devices import ProbeResult, get_backend
from camprobe.errors import CamprobeError, DependencyError, ReportError
from camprobe.models import (
    CaptureRequest,
    EvidenceStatus,
    JsonValue,
    Rational,
    to_json_value,
)
from camprobe.qualification import (
    QualificationPolicy,
    run_automatic_qualification,
)
from camprobe.recommend import (
    SUPPORTED_PROFILES,
    camera_config_from_recommendation,
    recommend_report,
    recommend_results,
)
from camprobe.reporting import build_report, load_report, write_report

EXIT_OK = 0
EXIT_DEPENDENCY = 3
EXIT_DEVICE = 4
EXIT_BENCHMARK_FAILED = 5
EXIT_PARTIAL = 6
EXIT_INTERRUPTED = 130

_STANDARD_AUTO_RESOLUTIONS = (
    (1280, 720),
    (1920, 1080),
    (2560, 1440),
    (3840, 2160),
)
_RESOLUTION_ALIASES = {
    "720p": (1280, 720),
    "hd": (1280, 720),
    "1080p": (1920, 1080),
    "fhd": (1920, 1080),
    "fullhd": (1920, 1080),
    "1440p": (2560, 1440),
    "qhd": (2560, 1440),
    "2k": (2560, 1440),
    "2160p": (3840, 2160),
    "uhd": (3840, 2160),
    "4k": (3840, 2160),
}


def build_parser() -> argparse.ArgumentParser:
    """Build the complete camprobe command-line parser."""
    parser = argparse.ArgumentParser(
        prog="camprobe",
        description="Benchmark and qualify cameras for computer vision and multi-camera capture.",
    )
    parser.add_argument(
        "--version", action="version", version=f"camprobe {__version__}"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    doctor = subparsers.add_parser(
        "doctor", help="check platform and external dependencies"
    )
    doctor.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )

    list_parser = subparsers.add_parser("list", help="list capture devices")
    list_parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON"
    )
    list_parser.add_argument(
        "--interactive",
        action="store_true",
        help="prompt for a device and print its selector (TTY only)",
    )

    automatic = subparsers.add_parser(
        "auto",
        aliases=["qualify"],
        help=(
            "automatically qualify sensible modes for one or two cameras "
            "using temporary clips"
        ),
    )
    automatic.add_argument(
        "devices",
        nargs="*",
        metavar="DEVICE",
        help=(
            "explicit selectors; omit only when exactly the requested number "
            "of cameras is connected"
        ),
    )
    automatic.add_argument(
        "--cameras",
        type=int,
        choices=(1, 2),
        default=1,
        help="number of cameras to qualify (default: 1)",
    )
    automatic.add_argument(
        "--clip-duration",
        "--duration",
        dest="clip_duration",
        type=_clip_duration,
        default=10.0,
        help="benchmark duration per mode, 10-30 seconds (default: 10)",
    )
    automatic.add_argument(
        "--warmup",
        type=_non_negative_duration,
        default=1.0,
        help="seconds at the start of each benchmark excluded from metrics",
    )
    automatic.add_argument(
        "--validation-duration",
        type=_validation_duration,
        default=1.0,
        help=(
            "prefix written to a temporary validation clip, 1-5 seconds "
            "(default: 1)"
        ),
    )
    automatic.add_argument(
        "--resolutions",
        type=_resolution_targets,
        default=_STANDARD_AUTO_RESOLUTIONS,
        metavar="TARGETS",
        help=(
            "exact automatic targets (default: 720p,1080p,1440p,2160p); "
            "use comma-separated aliases, WIDTHxHEIGHT, or all"
        ),
    )
    automatic.add_argument(
        "--max-modes",
        type=_mode_count,
        default=8,
        help="maximum selected modes per camera (default: 8)",
    )
    automatic.add_argument(
        "--temp-dir",
        type=Path,
        help="parent for a private temporary workspace",
    )
    automatic.add_argument("--output", type=Path)
    automatic.add_argument("--json", action="store_true")
    automatic.add_argument(
        "--note",
        help="record scene, lighting, and motion conditions in the report",
    )

    probe = subparsers.add_parser(
        "probe",
        aliases=["info"],
        help="inspect capabilities and controls without changing them",
    )
    probe.add_argument(
        "device", help="/dev/videoN on Linux or AVFoundation index on macOS"
    )
    probe.add_argument(
        "--output", type=Path, help="write a versioned JSON report"
    )
    probe.add_argument(
        "--json", action="store_true", help="emit JSON to stdout"
    )

    benchmark = subparsers.add_parser(
        "benchmark", help="empirically test one explicit mode"
    )
    _add_mode_arguments(benchmark)
    benchmark.add_argument("device")
    benchmark.add_argument("--duration", type=_duration, default=10.0)
    benchmark.add_argument("--warmup", type=_non_negative_duration, default=1.0)
    benchmark.add_argument("--output", type=Path)
    benchmark.add_argument("--json", action="store_true")
    benchmark.add_argument(
        "--note", help="record a scene/lighting note in the report"
    )

    stress = subparsers.add_parser(
        "stress",
        help="run two or more cameras concurrently with a shared host coordinator",
    )
    _add_mode_arguments(stress)
    stress.add_argument("devices", nargs="+")
    stress.add_argument("--duration", type=_duration, default=300.0)
    stress.add_argument("--warmup", type=_non_negative_duration, default=2.0)
    stress.add_argument(
        "--baseline",
        action="store_true",
        help="also run each camera alone and report concurrent deltas",
    )
    stress.add_argument("--output", type=Path)
    stress.add_argument("--json", action="store_true")

    show = subparsers.add_parser("show", help="render an existing JSON report")
    show.add_argument("report", type=Path)
    show.add_argument("--json", action="store_true")

    compare = subparsers.add_parser(
        "compare", help="compare benchmark rows across reports"
    )
    compare.add_argument("reports", type=Path, nargs="+")
    compare.add_argument("--json", action="store_true")

    recommend = subparsers.add_parser(
        "recommend",
        help="derive transparent category/profile recommendations from a report",
    )
    recommend.add_argument("report", type=Path)
    recommend.add_argument(
        "--profile", choices=SUPPORTED_PROFILES, default="motion-cv"
    )
    recommend.add_argument(
        "--config",
        type=Path,
        help="save the selected mode as future-recorder-neutral JSON configuration",
    )
    recommend.add_argument("--json", action="store_true")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the CLI and translate actionable failures to stable exit codes."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(args)
    except KeyboardInterrupt:
        print(
            "camprobe: interrupted; capture processes were terminated",
            file=sys.stderr,
        )
        return EXIT_INTERRUPTED
    except DependencyError as exc:
        print(f"camprobe: dependency error: {exc}", file=sys.stderr)
        return EXIT_DEPENDENCY
    except CamprobeError as exc:
        print(f"camprobe: {exc}", file=sys.stderr)
        return EXIT_DEVICE
    except (ValueError, TypeError) as exc:
        print(f"camprobe: invalid value: {exc}", file=sys.stderr)
        return EXIT_DEVICE


def _dispatch(args: argparse.Namespace) -> int:
    aliases = {"info": "probe", "qualify": "auto"}
    command = aliases.get(args.command, args.command)
    if command == "doctor":
        return _doctor(args)
    if command == "list":
        return _list_devices(args)
    if command == "auto":
        return _automatic(args)
    if command == "probe":
        return _probe(args)
    if command == "benchmark":
        return _benchmark(args)
    if command == "stress":
        return _stress(args)
    if command == "show":
        return _show(args)
    if command == "compare":
        return _compare(args)
    if command == "recommend":
        return _recommend(args)
    raise AssertionError(f"unhandled command: {command}")


def _doctor(args: argparse.Namespace) -> int:
    dependencies = check_dependencies()
    backend = get_backend()
    payload = {
        "camprobe_version": __version__,
        "platform_backend": backend.name,
        "dependencies": [to_json_value(item) for item in dependencies],
        "ready": all(item.available for item in dependencies if item.required),
    }
    if args.json:
        _print_json(payload)
    else:
        print(f"camprobe {__version__} — backend: {backend.name}")
        for item in dependencies:
            state = (
                "OK"
                if item.available
                else ("MISSING" if item.required else "OPTIONAL")
            )
            detail = item.version or item.reason or ""
            print(f"{item.name:<10} {state:<8} {detail}")
    return EXIT_OK if payload["ready"] else EXIT_DEPENDENCY


def _list_devices(args: argparse.Namespace) -> int:
    devices = get_backend().list_devices()
    if args.json:
        _print_json([to_json_value(device) for device in devices])
    else:
        _print_devices(devices)
    if args.interactive:
        if not sys.stdin.isatty():
            raise ValueError("--interactive requires a TTY")
        if not devices:
            raise ValueError("no camera is available for selection")
        print("Select a device number: ", end="", file=sys.stderr, flush=True)
        selection = int(sys.stdin.readline().strip())
        if selection < 0 or selection >= len(devices):
            raise ValueError("selection is outside the listed device range")
        print(devices[selection].identifier)
    return EXIT_OK


def _automatic(args: argparse.Namespace) -> int:
    """Run the primary bounded one- or two-camera qualification workflow."""
    if args.devices and len(args.devices) != args.cameras:
        raise ValueError(
            f"--cameras {args.cameras} requires exactly "
            f"{args.cameras} explicit device selector(s)"
        )
    if len(set(args.devices)) != len(args.devices):
        raise ValueError("automatic device selectors must be unique")
    if args.warmup >= args.clip_duration:
        raise ValueError("automatic warmup must be shorter than clip duration")

    _ensure_capture_dependencies(require_v4l2=True)
    backend = get_backend()
    listed_devices = backend.list_devices()
    selectors = _automatic_selectors(
        listed_devices,
        explicit=args.devices,
        camera_count=args.cameras,
    )
    selectors = _stable_probe_selectors(listed_devices, selectors)
    probes = tuple(backend.probe(selector) for selector in selectors)
    policy = QualificationPolicy(
        camera_count=args.cameras,
        clip_duration_seconds=args.clip_duration,
        warmup_seconds=args.warmup,
        validation_clip_seconds=args.validation_duration,
        max_modes_per_camera=args.max_modes,
        target_resolutions=args.resolutions,
    )
    outcome = run_automatic_qualification(
        probes,
        policy=policy,
        temp_parent=args.temp_dir,
        progress=lambda message: print(
            f"camprobe auto: {message}",
            file=sys.stderr,
            flush=True,
        ),
        scene_note=args.note,
    )
    errors = [
        {
            "device": result.request.device,
            "mode": to_json_value(result.request.mode),
            "code": result.error,
        }
        for result in outcome.benchmarks
        if result.error
    ]
    multi_camera: Mapping[str, Any] | None = (
        {
            "runs": [to_json_value(run) for run in outcome.multi_camera_runs],
            "synchronization_claim": "none",
        }
        if outcome.multi_camera_runs
        else None
    )
    report = build_report(
        command="auto",
        devices=[probe.device for probe in probes],
        capability_probes=probes,
        benchmarks=outcome.benchmarks,
        multi_camera=multi_camera,
        qualification=outcome.summary,
        recommendations=outcome.recommendations,
        warnings=(
            *outcome.summary.warnings,
            *(warning for probe in probes for warning in probe.warnings),
        ),
        errors=errors,
    )
    report_path = write_report(report, args.output)
    if args.json:
        _print_json(report)
        print(f"report: {report_path}", file=sys.stderr)
    else:
        print(
            "Automatic qualification: "
            f"{outcome.summary.status} "
            f"({args.cameras} camera(s))"
        )
        for warning in outcome.summary.warnings:
            print(f"WARNING: {warning}")
        _print_benchmark_rows(
            [result.to_dict() for result in outcome.benchmarks]
        )
        issue_counts = Counter(
            result.error for result in outcome.benchmarks if result.error
        )
        if issue_counts:
            issue_text = ", ".join(
                f"{code} ({count})"
                for code, count in sorted(issue_counts.items())
            )
            print(f"Benchmark issues: {issue_text}")
        counts = outcome.summary.counts
        print(
            "Temporary clips: "
            f"{counts.get('validated_temporary_clips', 0)} validated, "
            f"{counts.get('failed_temporary_clips', 0)} failed, "
            "0 retained"
        )
        if issue_counts and counts.get("validated_temporary_clips", 0):
            print(
                "Note: clip validation confirms a readable temporary "
                "recording, not requested-mode compliance."
            )
        print(f"Report: {report_path}")
    if outcome.summary.status == "completed":
        return EXIT_OK
    if outcome.summary.status == "partial":
        return EXIT_PARTIAL
    return EXIT_BENCHMARK_FAILED


def _probe(args: argparse.Namespace) -> int:
    probe = get_backend().probe(args.device)
    report = build_report(
        command="probe",
        devices=[probe.device],
        capability_probes=[probe],
        warnings=probe.warnings,
    )
    report_path = write_report(report, args.output) if args.output else None
    if args.json:
        _print_json(report)
        if report_path:
            print(f"report: {report_path}", file=sys.stderr)
    else:
        _print_probe(probe.to_dict())
        if report_path:
            print(f"Report: {report_path}")
    return EXIT_OK


def _benchmark(args: argparse.Namespace) -> int:
    _ensure_capture_dependencies()
    probe, probe_warning = _best_effort_probe(args.device)
    request = _request_with_probe_selector(
        _request(args.device, args),
        probe,
    )
    result = run_benchmark(request, warmup_seconds=args.warmup)
    if args.note:
        result = replace(
            result, metadata={**result.metadata, "scene_note": args.note}
        )
    recommendations = recommend_results((result,), profile="motion-cv")
    report = build_report(
        command="benchmark",
        devices=([probe.device] if probe else []),
        capability_probes=([probe] if probe else []),
        benchmarks=[result],
        recommendations=recommendations,
        warnings=([probe_warning] if probe_warning else []),
        errors=([{"code": result.error}] if result.error else []),
    )
    report_path = write_report(report, args.output)
    if args.json:
        _print_json(report)
        print(f"report: {report_path}", file=sys.stderr)
    else:
        _print_benchmark_rows([result.to_dict()])
        print(f"Report: {report_path}")
    return _benchmark_exit(result.status)


def _stress(args: argparse.Namespace) -> int:
    if len(args.devices) < 2:
        raise ValueError("stress requires at least two device selectors")
    _ensure_capture_dependencies()
    probes_and_warnings = [
        _best_effort_probe(device) for device in args.devices
    ]
    requests = tuple(
        _request_with_probe_selector(
            _request(device, args),
            probe,
        )
        for device, (probe, _) in zip(
            args.devices,
            probes_and_warnings,
            strict=True,
        )
    )
    probes = [probe for probe, _ in probes_and_warnings if probe is not None]
    probe_warnings = [warning for _, warning in probes_and_warnings if warning]
    multi = run_multi_camera(
        requests,
        warmup_seconds=args.warmup,
        run_baseline=args.baseline,
    )
    recommendations = recommend_results(
        multi.concurrent, profile="multi-camera"
    )
    errors = [
        {"device": result.request.device, "code": result.error}
        for result in multi.concurrent
        if result.error
    ]
    report = build_report(
        command="stress",
        devices=[probe.device for probe in probes],
        capability_probes=probes,
        benchmarks=multi.concurrent,
        multi_camera=multi,
        recommendations=recommendations,
        warnings=(*multi.warnings, *probe_warnings),
        errors=errors,
    )
    report_path = write_report(report, args.output)
    if args.json:
        _print_json(report)
        print(f"report: {report_path}", file=sys.stderr)
    else:
        _print_benchmark_rows([result.to_dict() for result in multi.concurrent])
        if multi.total_observed_payload_bytes_per_second is not None:
            total_mbps = (
                multi.total_observed_payload_bytes_per_second * 8 / 1_000_000
            )
            print(f"Combined observed payload: {total_mbps:.3f} Mbit/s")
        print(
            "Synchronization: not claimed (independent cameras, host observations only)"
        )
        print(f"Report: {report_path}")
    if multi.result == "completed":
        return EXIT_OK
    return EXIT_PARTIAL if multi.result == "partial" else EXIT_BENCHMARK_FAILED


def _show(args: argparse.Namespace) -> int:
    report = load_report(args.report)
    if args.json:
        _print_json(report)
    else:
        tool = report.get("tool", {})
        print(
            f"camprobe report {report.get('report_id')} — "
            f"{tool.get('command', 'unknown') if isinstance(tool, Mapping) else 'unknown'}"
        )
        benchmarks = report.get("benchmarks", [])
        _print_benchmark_rows(
            benchmarks if isinstance(benchmarks, list) else []
        )
        for warning in report.get("warnings", []):
            print(f"WARNING: {warning}")
    return EXIT_OK


def _compare(args: argparse.Namespace) -> int:
    rows: list[dict[str, Any]] = []
    for path in args.reports:
        report = load_report(path)
        values = report.get("benchmarks", [])
        if isinstance(values, list):
            for value in values:
                if isinstance(value, dict):
                    rows.append({**value, "_report": str(path)})
    if args.json:
        _print_json(rows)
    else:
        _print_benchmark_rows(rows)
    return EXIT_OK


def _recommend(args: argparse.Namespace) -> int:
    report = load_report(args.report)
    recommendation = recommend_report(report, profile=args.profile)
    config_path: Path | None = None
    if args.config:
        config = camera_config_from_recommendation(recommendation)
        config_path = _write_exclusive_json(config, args.config)
    if args.json:
        _print_json(recommendation)
        if config_path:
            print(f"config: {config_path}", file=sys.stderr)
    else:
        selected = recommendation.get("recommended_cv_mode")
        if isinstance(selected, Mapping):
            mode = selected.get("mode", {})
            print(
                f"Recommended ({args.profile}): {selected.get('device')} — "
                f"{mode.get('width')}x{mode.get('height')} @ "
                f"{_rational_text(mode.get('fps'))} "
                f"{mode.get('pixel_format')}"
            )
            print(f"Priority: {selected.get('profile_priority')}")
        else:
            print(
                f"No recommendation: {recommendation.get('reason', 'insufficient data')}"
            )
        if config_path:
            print(f"Config: {config_path}")
    return (
        EXIT_OK if recommendation.get("status") == "SUPPORTED" else EXIT_PARTIAL
    )


def _add_mode_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--width", type=_positive_int, required=True)
    parser.add_argument("--height", type=_positive_int, required=True)
    parser.add_argument(
        "--fps", type=_rational, required=True, help="e.g. 30 or 30000/1001"
    )
    parser.add_argument(
        "--pixel-format",
        required=True,
        help="V4L2 FOURCC on Linux or AVFoundation delivered pixel format on macOS",
    )


def _request(device: str, args: argparse.Namespace) -> CaptureRequest:
    return CaptureRequest(
        device=device,
        width=args.width,
        height=args.height,
        fps=args.fps,
        pixel_format=args.pixel_format,
        duration_seconds=args.duration,
    )


def _ensure_capture_dependencies(*, require_v4l2: bool = False) -> None:
    """Raise when dependencies for the requested capture path are unavailable."""
    failures = [
        item
        for item in check_dependencies(require_v4l2=require_v4l2)
        if item.required and not item.available
    ]
    if failures:
        details = "; ".join(f"{item.name}: {item.reason}" for item in failures)
        raise DependencyError(details)


def _best_effort_probe(device: str) -> tuple[ProbeResult | None, str | None]:
    try:
        return get_backend().probe(device), None
    except CamprobeError as exc:
        return None, f"Pre-benchmark device introspection failed: {exc}"


def _request_with_probe_selector(
    request: CaptureRequest,
    probe: ProbeResult | None,
) -> CaptureRequest:
    """Apply a stable backend selector without changing the report device ID."""
    if probe is None:
        return request
    selector = probe.device.metadata.get("capture_selector")
    if not isinstance(selector, str):
        return request
    return replace(request, capture_selector=selector)


def _automatic_selectors(
    devices: Sequence[Any],
    *,
    explicit: Sequence[str],
    camera_count: int,
) -> tuple[str, ...]:
    """Resolve explicit or unambiguous automatically discovered selectors."""
    if explicit:
        return tuple(explicit)
    if len(devices) < camera_count:
        raise ValueError(
            f"automatic qualification requested {camera_count} camera(s), "
            f"but only {len(devices)} were discovered"
        )
    if len(devices) > camera_count:
        choices = ", ".join(
            f"{device.identifier} ({device.name})" for device in devices
        )
        raise ValueError(
            f"{len(devices)} cameras were discovered; pass exactly "
            f"{camera_count} selector(s) explicitly. Available: {choices}"
        )
    return tuple(device.identifier for device in devices)


def _stable_probe_selectors(
    devices: Sequence[Any],
    selectors: Sequence[str],
) -> tuple[str, ...]:
    """Prefer a resolved stable selector when device metadata provides one."""
    resolved: list[str] = []
    for selector in selectors:
        matches = [
            device
            for device in devices
            if selector in {device.identifier, device.name}
        ]
        if len(matches) != 1:
            resolved.append(selector)
            continue
        metadata = matches[0].metadata
        capture_selector = metadata.get("capture_selector")
        selector_kind = metadata.get("capture_selector_kind")
        resolved.append(
            capture_selector
            if selector_kind == "name" and isinstance(capture_selector, str)
            else selector
        )
    return tuple(resolved)


def _benchmark_exit(status: EvidenceStatus) -> int:
    if status is EvidenceStatus.SUPPORTED:
        return EXIT_OK
    if status is EvidenceStatus.UNKNOWN:
        return EXIT_PARTIAL
    return EXIT_BENCHMARK_FAILED


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return parsed


def _rational(value: str) -> Rational:
    try:
        parsed = Rational.from_value(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    if parsed.numerator <= 0:
        raise argparse.ArgumentTypeError("FPS must be positive")
    return parsed


def _duration(value: str) -> float:
    units = {"s": 1.0, "m": 60.0, "h": 3600.0}
    normalized = value.strip().lower()
    multiplier = units.get(normalized[-1:], 1.0)
    number = normalized[:-1] if normalized[-1:] in units else normalized
    try:
        parsed = float(number) * multiplier
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "duration must look like 10, 10s, 5m, or 1h"
        ) from exc
    if not 1.0 <= parsed <= 86_400:
        raise argparse.ArgumentTypeError(
            "duration must be between 1 second and 24 hours"
        )
    return parsed


def _non_negative_duration(value: str) -> float:
    try:
        parsed = float(value.removesuffix("s"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            "warmup must be seconds, e.g. 1 or 1.5s"
        ) from exc
    if not 0 <= parsed <= 300:
        raise argparse.ArgumentTypeError(
            "warmup must be between 0 and 300 seconds"
        )
    return parsed


def _clip_duration(value: str) -> float:
    """Parse an automatic qualification clip duration."""
    parsed = _duration(value)
    if not 10.0 <= parsed <= 30.0:
        raise argparse.ArgumentTypeError(
            "automatic clip duration must be between 10 and 30 seconds"
        )
    return parsed


def _mode_count(value: str) -> int:
    """Parse a bounded automatic mode count."""
    parsed = int(value)
    if not 1 <= parsed <= 20:
        raise argparse.ArgumentTypeError("max-modes must be between 1 and 20")
    return parsed


def _validation_duration(value: str) -> float:
    """Parse the short temporary structural-validation prefix duration."""
    parsed = _duration(value)
    if not 1.0 <= parsed <= 5.0:
        raise argparse.ArgumentTypeError(
            "validation duration must be between 1 and 5 seconds"
        )
    return parsed


def _resolution_targets(
    value: str,
) -> tuple[tuple[int, int], ...] | None:
    """Parse exact automatic resolution targets or the legacy ``all`` mode."""
    parts = [part.strip().lower() for part in value.split(",")]
    if not parts or any(not part for part in parts):
        raise argparse.ArgumentTypeError(
            "resolutions must be comma-separated names or WIDTHxHEIGHT"
        )
    if "all" in parts:
        if len(parts) != 1:
            raise argparse.ArgumentTypeError(
                "all cannot be combined with individual resolutions"
            )
        return None

    result: list[tuple[int, int]] = []
    for part in parts:
        resolution = _RESOLUTION_ALIASES.get(part)
        if resolution is None:
            match = re.fullmatch(r"(\d+)x(\d+)", part)
            if match is None:
                raise argparse.ArgumentTypeError(
                    f"unknown resolution {part!r}; use 720p, 1080p, "
                    "1440p/qhd/2k, 2160p/4k, WIDTHxHEIGHT, or all"
                )
            resolution = int(match.group(1)), int(match.group(2))
            if any(not 16 <= dimension <= 16_384 for dimension in resolution):
                raise argparse.ArgumentTypeError(
                    "resolution dimensions must be between 16 and 16384"
                )
        if resolution not in result:
            result.append(resolution)
    return tuple(result)


def _print_json(value: Any) -> None:
    print(
        json.dumps(
            to_json_value(value),
            ensure_ascii=False,
            allow_nan=False,
            indent=2,
            sort_keys=True,
        )
    )


def _print_devices(devices: Sequence[Any]) -> None:
    if not devices:
        print("No capture devices found.")
        return
    for index, device in enumerate(devices):
        print(f"[{index}] {device.name}")
        print(f"    device: {device.identifier}")
        if len(device.nodes) > 1:
            print(f"    nodes: {', '.join(device.nodes)}")
        for warning in device.warnings:
            print(f"    warning: {warning}")


def _print_probe(probe: dict[str, Any]) -> None:
    device = probe.get("device", {})
    print(
        f"{device.get('name', 'Camera')} ({device.get('identifier', 'unknown')})"
    )
    for field in ("metadata", "capabilities", "controls", "usb"):
        evidence = probe.get(field, {})
        value = evidence.get("value") if isinstance(evidence, Mapping) else None
        count = f" ({len(value)})" if isinstance(value, list) else ""
        reason = (
            evidence.get("reason") if isinstance(evidence, Mapping) else None
        )
        print(f"{field:<13} {evidence.get('status', 'UNKNOWN')}{count}")
        if reason:
            print(f"              {reason}")
    for warning in probe.get("warnings", []):
        print(f"WARNING: {warning}")


def _print_benchmark_rows(rows: Sequence[Any]) -> None:
    normalized = [
        _benchmark_row(value) for value in rows if isinstance(value, Mapping)
    ]
    if not normalized:
        print("No benchmark rows.")
        return
    terminal_width = shutil.get_terminal_size((120, 24)).columns
    columns = [
        ("device", "Device"),
        ("mode", "Mode"),
        ("actual_fps", "Actual FPS"),
        ("missing", "Missing*"),
        ("jitter", "Jitter"),
        ("rate", "Payload"),
        ("storage", "GB/h"),
        ("status", "Status"),
    ]
    if terminal_width < 105:
        columns = [
            item for item in columns if item[0] not in {"rate", "storage"}
        ]
    widths = {
        key: min(
            30, max(len(title), *(len(str(row[key])) for row in normalized))
        )
        for key, title in columns
    }
    print("  ".join(title.ljust(widths[key]) for key, title in columns))
    print("  ".join("-" * widths[key] for key, _ in columns))
    for row in normalized:
        print("  ".join(str(row[key]).ljust(widths[key]) for key, _ in columns))
    print(
        "* estimated from requested-frame timestamp slots; not a camera-side drop counter"
    )


def _benchmark_row(value: Mapping[str, Any]) -> dict[str, str]:
    request = value.get("request", {})
    timing = value.get("timing") or {}
    throughput = value.get("throughput") or {}
    fps = timing.get("actual_fps")
    jitter = timing.get("interval_stddev_seconds")
    rate = throughput.get("average_bytes_per_second")
    width = request.get("width", "?")
    height = request.get("height", "?")
    requested_fps = request.get("fps", {})
    fps_text = _rational_text(requested_fps)
    device = str(request.get("device", "?"))
    return {
        "device": _ellipsize(device, 30),
        "mode": f"{width}x{height}@{fps_text} {request.get('pixel_format', '?')}",
        "actual_fps": f"{fps:.3f}"
        if isinstance(fps, (int, float))
        else "unknown",
        "missing": str(timing.get("estimated_missing_frames", "unknown")),
        "jitter": f"{jitter * 1000:.3f}ms"
        if isinstance(jitter, (int, float))
        else "unknown",
        "rate": (
            f"{rate * 8 / 1_000_000:.3f}Mbit/s"
            if isinstance(rate, (int, float))
            else "unknown"
        ),
        "storage": (
            f"{rate * 3600 / 1_000_000_000:.3f}"
            if isinstance(rate, (int, float))
            else "unknown"
        ),
        "status": str(value.get("status", "UNKNOWN")),
    }


def _rational_text(value: Any) -> str:
    if isinstance(value, Mapping):
        numerator = value.get("numerator")
        denominator = value.get("denominator")
        if (
            isinstance(numerator, int)
            and isinstance(denominator, int)
            and denominator
        ):
            return (
                str(numerator)
                if denominator == 1
                else f"{numerator}/{denominator}"
            )
    return "?"


def _ellipsize(value: str, length: int) -> str:
    return value if len(value) <= length else value[: length - 1] + "…"


def _write_exclusive_json(value: Mapping[str, JsonValue], path: Path) -> Path:
    destination = path.expanduser().resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(
            value, ensure_ascii=False, allow_nan=False, indent=2, sort_keys=True
        )
        + "\n"
    )
    try:
        descriptor = os.open(
            destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
    except FileExistsError as exc:
        raise ReportError(
            f"Refusing to overwrite existing config: {destination}"
        ) from exc
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(payload)
    return destination


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
