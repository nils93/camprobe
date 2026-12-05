from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from camprobe import cli
from camprobe.dependencies import DependencyCheck
from camprobe.devices.base import DeviceRecord, ProbeResult
from camprobe.models import Evidence, Rational


class FakeBackend:
    name = "fake-camera"

    def __init__(self) -> None:
        self.device = DeviceRecord(
            identifier="0",
            name="Fixture Camera",
            backend=self.name,
            nodes=("0",),
            physical_id=Evidence.supported("fixture-id", source="test"),
            metadata={"transport": "fixture"},
        )

    def list_devices(self) -> tuple[DeviceRecord, ...]:
        return (self.device,)

    def probe(self, identifier: str) -> ProbeResult:
        assert identifier == "0"
        return ProbeResult(
            device=self.device,
            metadata=Evidence.supported(
                {"name": "Fixture Camera"}, source="test"
            ),
            capabilities=Evidence.unknown(
                "fixture is intentionally partial", source="test"
            ),
            controls=Evidence.unsupported(
                "not exposed by fixture", source="test"
            ),
            usb=Evidence.unknown("not measured by fixture", source="test"),
        )


def benchmark_argv(*extra: str) -> list[str]:
    base = [
        "benchmark",
        "0",
        "--width",
        "1920",
        "--height",
        "1080",
        "--fps",
        "30000/1001",
        "--pixel-format",
        "MJPG",
    ]
    return [*base, *extra]


def test_parser_accepts_exact_fps_and_duration_units() -> None:
    args = cli.build_parser().parse_args(
        benchmark_argv("--duration", "2m", "--warmup", "1.5s")
    )

    assert args.fps == Rational(30_000, 1_001)
    assert args.duration == 120.0
    assert args.warmup == 1.5


def test_auto_parser_defaults_to_one_camera_and_ten_second_clips() -> None:
    args = cli.build_parser().parse_args(["auto"])

    assert args.cameras == 1
    assert args.devices == []
    assert args.clip_duration == 10.0
    assert args.warmup == 1.0
    assert args.validation_duration == 1.0
    assert args.max_modes == 8
    assert args.resolutions == (
        (1280, 720),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    )


def test_auto_parser_accepts_two_explicit_cameras_and_duration_alias() -> None:
    args = cli.build_parser().parse_args(
        [
            "qualify",
            "/dev/video2",
            "/dev/video4",
            "--cameras",
            "2",
            "--duration",
            "30s",
            "--max-modes",
            "12",
        ]
    )

    assert args.cameras == 2
    assert args.devices == ["/dev/video2", "/dev/video4"]
    assert args.clip_duration == 30.0
    assert args.max_modes == 12


def test_auto_parser_normalizes_resolution_aliases_and_custom_targets() -> None:
    args = cli.build_parser().parse_args(
        [
            "auto",
            "--resolutions",
            "720P, fullhd, 2k, 4K, 1920x1080",
            "--validation-duration",
            "2s",
        ]
    )

    assert args.resolutions == (
        (1280, 720),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    )
    assert args.validation_duration == 2.0


def test_auto_parser_all_restores_unfiltered_candidate_selection() -> None:
    args = cli.build_parser().parse_args(["auto", "--resolutions", "all"])

    assert args.resolutions is None


@pytest.mark.parametrize(
    "targets",
    ("", "720p,", "all,1080p", "bogus", "1x1080"),
)
def test_auto_parser_rejects_invalid_resolution_targets(targets: str) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["auto", "--resolutions", targets])


@pytest.mark.parametrize("duration", ("0.9", "5.1", "nan"))
def test_auto_parser_rejects_invalid_validation_duration(duration: str) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(
            ["auto", "--validation-duration", duration]
        )


def test_automatic_probe_selector_prefers_resolved_unique_name() -> None:
    backend = FakeBackend()
    device = replace(
        backend.device,
        metadata={
            **backend.device.metadata,
            "capture_selector": "UGREEN Camera 4K",
            "capture_selector_kind": "name",
        },
    )

    selectors = cli._stable_probe_selectors((device,), ("0",))

    assert selectors == ("UGREEN Camera 4K",)


@pytest.mark.parametrize("duration", ["9.9", "31", "1m", "nan"])
def test_auto_parser_rejects_clip_duration_outside_ten_to_thirty(
    duration: str,
) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["auto", "--clip-duration", duration])


@pytest.mark.parametrize(
    "duration", ["", "0", "0.5s", "24.1h", "nan", "forever"]
)
def test_parser_rejects_invalid_capture_duration(duration: str) -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(benchmark_argv("--duration", duration))


@pytest.mark.parametrize("fps", ["0", "-1", "1/0", "nan"])
def test_parser_rejects_invalid_fps(fps: str) -> None:
    argv = benchmark_argv()
    argv[argv.index("30000/1001")] = fps

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(argv)


def test_list_json_stdout_contains_json_only(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    backend = FakeBackend()
    monkeypatch.setattr(cli, "get_backend", lambda: backend)

    exit_code = cli.main(["list", "--json"])
    captured = capsys.readouterr()

    assert exit_code == cli.EXIT_OK
    assert captured.err == ""
    document = json.loads(captured.out)
    assert document[0]["identifier"] == "0"
    assert document[0]["physical_id"]["status"] == "SUPPORTED"
    assert captured.out.lstrip().startswith("[")


def test_doctor_json_is_machine_readable_and_reports_readiness(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    backend = FakeBackend()
    checks: Sequence[DependencyCheck] = (
        DependencyCheck(
            name="ffmpeg",
            required=True,
            available=True,
            path="/fixture/ffmpeg",
            version="fixture",
        ),
    )
    monkeypatch.setattr(cli, "get_backend", lambda: backend)
    monkeypatch.setattr(cli, "check_dependencies", lambda: checks)

    exit_code = cli.main(["doctor", "--json"])
    captured = capsys.readouterr()

    assert exit_code == cli.EXIT_OK
    assert captured.err == ""
    document = json.loads(captured.out)
    assert document["platform_backend"] == "fake-camera"
    assert document["ready"] is True
    assert document["dependencies"][0]["name"] == "ffmpeg"


def test_probe_alias_json_has_no_human_summary(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    backend = FakeBackend()
    monkeypatch.setattr(cli, "get_backend", lambda: backend)

    def fake_build_report(**kwargs: object) -> dict[str, object]:
        probes = kwargs["capability_probes"]
        assert isinstance(probes, list)
        return {
            "schema_version": "fixture",
            "command": kwargs["command"],
            "probe": probes[0].to_dict(),
        }

    monkeypatch.setattr(cli, "build_report", fake_build_report)

    exit_code = cli.main(["info", "0", "--json"])
    captured = capsys.readouterr()

    assert exit_code == cli.EXIT_OK
    assert captured.err == ""
    document = json.loads(captured.out)
    assert document["command"] == "probe"
    assert document["probe"]["capabilities"]["status"] == "UNKNOWN"
    assert "Fixture Camera (" not in captured.out


def test_auto_writes_auditable_json_when_capabilities_are_unknown(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    checks: Sequence[DependencyCheck] = (
        DependencyCheck(
            name="ffmpeg",
            required=True,
            available=True,
            path="/fixture/ffmpeg",
            version="fixture",
        ),
        DependencyCheck(
            name="ffprobe",
            required=True,
            available=True,
            path="/fixture/ffprobe",
            version="fixture",
        ),
    )
    monkeypatch.setattr(cli, "get_backend", lambda: backend)
    dependency_options: list[dict[str, object]] = []

    def fake_check_dependencies(**kwargs: object) -> Sequence[DependencyCheck]:
        dependency_options.append(kwargs)
        return checks

    monkeypatch.setattr(cli, "check_dependencies", fake_check_dependencies)
    report_path = tmp_path / "automatic.json"

    exit_code = cli.main(
        [
            "auto",
            "--cameras",
            "1",
            "--output",
            str(report_path),
            "--json",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == cli.EXIT_BENCHMARK_FAILED
    document = json.loads(captured.out)
    assert document["tool"]["command"] == "auto"
    assert document["qualification"]["status"] == "failed"
    assert document["benchmarks"] == []
    assert document["artifacts"] == []
    assert report_path.is_file()
    assert f"report: {report_path.resolve()}" in captured.err
    assert {"require_v4l2": True} in dependency_options


def test_auto_prints_reason_when_no_safe_candidates_are_available(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    backend = FakeBackend()
    checks: Sequence[DependencyCheck] = (
        DependencyCheck(
            name="ffmpeg",
            required=True,
            available=True,
            path="/fixture/ffmpeg",
            version="fixture",
        ),
        DependencyCheck(
            name="ffprobe",
            required=True,
            available=True,
            path="/fixture/ffprobe",
            version="fixture",
        ),
    )
    monkeypatch.setattr(cli, "get_backend", lambda: backend)
    monkeypatch.setattr(cli, "check_dependencies", lambda **kwargs: checks)

    exit_code = cli.main(
        [
            "auto",
            "--cameras",
            "1",
            "--output",
            str(tmp_path / "automatic.json"),
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == cli.EXIT_BENCHMARK_FAILED
    assert (
        "WARNING: No safe automatic mode candidates were available."
        in captured.out
    )
    assert "No benchmark rows." in captured.out


def test_auto_rejects_explicit_device_count_before_dependency_access(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    touched = False

    def unexpected_dependency_check() -> list[object]:
        nonlocal touched
        touched = True
        return []

    monkeypatch.setattr(cli, "check_dependencies", unexpected_dependency_check)

    exit_code = cli.main(["auto", "/dev/video2", "--cameras", "2"])
    captured = capsys.readouterr()

    assert exit_code == cli.EXIT_DEVICE
    assert touched is False
    assert "requires exactly 2" in captured.err


def test_stress_requires_two_devices_before_dependency_or_hardware_access(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    touched = False

    def unexpected_dependency_check() -> list[object]:
        nonlocal touched
        touched = True
        return []

    monkeypatch.setattr(cli, "check_dependencies", unexpected_dependency_check)
    exit_code = cli.main(
        [
            "stress",
            "0",
            "--width",
            "640",
            "--height",
            "480",
            "--fps",
            "30",
            "--pixel-format",
            "YUYV",
        ]
    )
    captured = capsys.readouterr()

    assert exit_code == cli.EXIT_DEVICE
    assert touched is False
    assert "at least two" in captured.err
    assert captured.out == ""
