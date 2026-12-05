"""Tests for bounded automatic one- and two-camera qualification."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from camprobe.devices.base import DeviceRecord, ProbeResult
from camprobe.devices.linux import LinuxBackend
from camprobe.devices.macos import MacOSBackend
from camprobe.models import (
    CaptureRequest,
    Evidence,
    EvidenceStatus,
    PacketSample,
)
from camprobe.qualification import (
    QualificationPolicy,
    run_automatic_qualification,
    select_candidate_modes,
)
from camprobe.qualification.planning import plan_camera_modes
from tests.helpers import make_telemetry
from tests.test_devices import linux_runner, macos_runner


def linux_probe(tmp_path: Path) -> ProbeResult:
    backend = LinuxBackend(
        linux_runner(),
        dev_root=tmp_path / "dev",
        sys_class_root=tmp_path / "missing-sysfs",
    )
    return backend.probe("/dev/video0")


def standard_matrix_probe(
    *,
    baseline_fps: float = 30.0,
    motion_fps: float = 60.0,
) -> ProbeResult:
    """Return the relevant native UGREEN-style resolution/FPS matrix."""
    device = DeviceRecord(
        identifier="1",
        name="UGREEN Camera 4K",
        backend="avfoundation",
        nodes=("1",),
        physical_id=Evidence.unknown("fixture", source="test"),
    )
    native_modes = (
        (1280, 720, baseline_fps),
        (1280, 720, motion_fps),
        (1920, 1080, 5.0),
        (1920, 1080, baseline_fps),
        (1920, 1080, motion_fps),
        (2560, 1440, 3.0),
        (2560, 1440, baseline_fps),
        (3840, 2160, baseline_fps),
        (1280, 1024, baseline_fps),
    )
    delivered_formats = ["uyvy422", "yuyv422", "nv12", "0rgb", "bgr0"]
    capabilities = tuple(
        {
            "width": width,
            "height": height,
            "frame_rate": {
                "kind": "discrete",
                "minimum_fps": fps,
                "maximum_fps": fps,
            },
            "delivered_pixel_formats": {
                "status": "SUPPORTED",
                "value": delivered_formats,
            },
        }
        for width, height, fps in native_modes
    )
    return ProbeResult(
        device=device,
        metadata=Evidence.unknown("fixture", source="test"),
        capabilities=Evidence.supported(capabilities, source="test"),
        controls=Evidence.unknown("fixture", source="test"),
        usb=Evidence.unknown("fixture", source="test"),
    )


class RecordingFakeCapture:
    """Write a small clip and return deterministic packet telemetry."""

    def __init__(
        self,
        calls: list[tuple[object, Path, int | None, float | None]],
        lock: threading.Lock,
    ) -> None:
        self.calls = calls
        self.lock = lock

    def capture(
        self,
        request: object,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ):
        assert output_path is not None
        assert isinstance(request, CaptureRequest)
        output_path.write_bytes(b"temporary-video")
        with self.lock:
            self.calls.append(
                (
                    request,
                    output_path,
                    max_output_bytes,
                    output_duration_seconds,
                )
            )
        fps = request.fps.as_float()
        count = round(request.duration_seconds * fps) + 1
        packets = tuple(
            PacketSample(
                pts_seconds=index / fps,
                size_bytes=1_000,
                keyframe=index == 0,
                host_observed_ns=1_000_000_000 + index * 1_000_000,
            )
            for index in range(count)
        )
        return make_telemetry(
            request=request,
            packets=packets,
            process_started_ns=500_000_000,
            process_ended_ns=(
                500_000_000 + int(request.duration_seconds * 1_000_000_000)
            ),
        )


class UnknownNegotiationFakeCapture(RecordingFakeCapture):
    """Return useful packet metrics without negotiated-mode evidence."""

    def capture(
        self,
        request: object,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ):
        telemetry = super().capture(
            request,
            output_path=output_path,
            max_output_bytes=max_output_bytes,
            output_duration_seconds=output_duration_seconds,
        )
        return replace(telemetry, negotiated=None)


class MismatchedNegotiationFakeCapture(RecordingFakeCapture):
    """Return useful packet metrics with an explicit dimension mismatch."""

    def capture(
        self,
        request: object,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ):
        assert isinstance(request, CaptureRequest)
        telemetry = super().capture(
            request,
            output_path=output_path,
            max_output_bytes=max_output_bytes,
            output_duration_seconds=output_duration_seconds,
        )
        assert telemetry.negotiated is not None
        mismatched = replace(
            telemetry.negotiated,
            width=request.width + 1,
        )
        return replace(telemetry, negotiated=mismatched)


def successful_inspector(path: Path) -> dict[str, object]:
    assert path.is_file()
    assert path.read_bytes() == b"temporary-video"
    return {
        "status": "SUPPORTED",
        "size_bytes": path.stat().st_size,
        "container": "nut",
        "duration_seconds": 1.0,
        "video_stream": {"codec": "fixture"},
    }


def test_linux_selection_is_bounded_and_preserves_exact_discrete_fps(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)

    selected = select_candidate_modes(
        probe,
        max_modes=8,
        clip_duration_seconds=10.0,
    )

    assert 1 <= len(selected) <= 8
    assert len({candidate.mode.to_json() for candidate in selected}) == len(
        selected
    )
    discovered = [
        candidate
        for candidate in selected
        if candidate.mode.width == 1920
        and candidate.mode.height == 1080
        and candidate.mode.pixel_format == "MJPG"
    ]
    assert discovered
    assert discovered[0].mode.fps.numerator == 2997
    assert discovered[0].mode.fps.denominator == 100
    assert any(
        candidate.selection_reason == "balanced" for candidate in selected
    )
    known_raw = [
        candidate
        for candidate in selected
        if candidate.theoretical_clip_bytes is not None
    ]
    assert known_raw
    assert all(
        candidate.temporary_clip_budget_bytes < candidate.theoretical_clip_bytes
        for candidate in known_raw
    )


def test_macos_candidates_remain_unknown_empirical_combinations() -> None:
    probe = MacOSBackend(macos_runner()).probe("1")

    selected = select_candidate_modes(
        probe,
        max_modes=6,
        clip_duration_seconds=10.0,
    )

    assert 1 <= len(selected) <= 6
    assert all(
        candidate.origin.value == "empirical_combination"
        for candidate in selected
    )
    assert all(
        candidate.combination_status is EvidenceStatus.UNKNOWN
        for candidate in selected
    )


def test_macos_verified_default_format_creates_automatic_candidates() -> None:
    modes_without_formats = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   320x240@[30.000030 30.000030]fps
[AVFoundation indev @ 0x1]   480x320@[30.000030 30.000030]fps
"""
    successful_frame = """
Input #0, avfoundation, from '1:none':
  Stream #0:0: Video: rawvideo, yuv420p, 320x240, 30 fps
"""
    probe = MacOSBackend(
        macos_runner(
            capability_diagnostic=modes_without_formats,
            pixel_format_diagnostic=successful_frame,
        )
    ).probe("1")

    selected = select_candidate_modes(
        probe,
        max_modes=4,
        clip_duration_seconds=10.0,
    )

    assert selected
    assert all(
        candidate.mode.pixel_format == "yuv420p" for candidate in selected
    )
    assert all(
        candidate.combination_status is EvidenceStatus.UNKNOWN
        for candidate in selected
    )


def test_macos_automatic_candidates_use_independent_evidence_empirically() -> (
    None
):
    initial_modes = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   1920x1080@[15.000000 30.000000]fps
[AVFoundation indev @ 0x1]   1280x720@[15.000000 30.000000]fps
[AVFoundation indev @ 0x1]   640x480@[15.000000 30.000000]fps
"""
    fallback_formats = """
[AVFoundation indev @ 0x1] Selected pixel format (yuv420p) is not supported by the input device.
[AVFoundation indev @ 0x1] Supported pixel formats:
[AVFoundation indev @ 0x1]   nv12
[AVFoundation indev @ 0x1]   yuyv422
"""
    probe = MacOSBackend(
        macos_runner(
            capability_diagnostic=initial_modes,
            pixel_format_diagnostic=fallback_formats,
            pixel_format_returncode=1,
            format_mode_diagnostics={
                "nv12": "must not be queried",
                "yuyv422": "must not be queried",
            },
        )
    ).probe("1")

    selected = select_candidate_modes(
        probe,
        max_modes=8,
        clip_duration_seconds=10.0,
    )

    assert selected
    assert all(
        (candidate.mode.width, candidate.mode.height)
        in {(1920, 1080), (1280, 720), (640, 480)}
        for candidate in selected
    )
    assert all(
        (candidate.mode.width, candidate.mode.height)
        not in {(320, 240), (480, 320)}
        for candidate in selected
    )
    assert all(
        candidate.combination_status is EvidenceStatus.UNKNOWN
        for candidate in selected
    )


def test_macos_range_plans_only_ffmpeg_requestable_maximum_rate() -> None:
    device = DeviceRecord(
        identifier="range",
        name="AVFoundation Range Camera",
        backend="avfoundation",
        nodes=("range",),
        physical_id=Evidence.unknown("fixture", source="test"),
    )
    probe = ProbeResult(
        device=device,
        metadata=Evidence.unknown("fixture", source="test"),
        capabilities=Evidence.supported(
            (
                {
                    "width": 1280,
                    "height": 720,
                    "frame_rate": {
                        "kind": "range",
                        "minimum_fps": 29.97,
                        "maximum_fps": 60.0,
                    },
                    "delivered_pixel_formats": {
                        "status": "SUPPORTED",
                        "value": ["nv12"],
                    },
                },
            ),
            source="test",
        ),
        controls=Evidence.unknown("fixture", source="test"),
        usb=Evidence.unknown("fixture", source="test"),
    )

    selected = select_candidate_modes(
        probe,
        max_modes=20,
        clip_duration_seconds=10.0,
        max_temp_bytes_per_clip=3_000_000_000,
    )

    assert len(selected) == 1
    assert selected[0].mode.fps.numerator == 60
    assert selected[0].mode.fps.denominator == 1


def test_plan_warns_when_all_candidates_exceed_temporary_budget() -> None:
    device = DeviceRecord(
        identifier="4k",
        name="Raw 4K Camera",
        backend="avfoundation",
        nodes=("4k",),
        physical_id=Evidence.unknown("fixture", source="test"),
    )
    probe = ProbeResult(
        device=device,
        metadata=Evidence.unknown("fixture", source="test"),
        capabilities=Evidence.supported(
            (
                {
                    "width": 3840,
                    "height": 2160,
                    "frame_rate": {
                        "kind": "discrete",
                        "minimum_fps": 60.0,
                        "maximum_fps": 60.0,
                    },
                    "delivered_pixel_formats": {
                        "status": "SUPPORTED",
                        "value": ["yuv420p"],
                    },
                },
            ),
            source="test",
        ),
        controls=Evidence.unknown("fixture", source="test"),
        usb=Evidence.unknown("fixture", source="test"),
    )
    policy = QualificationPolicy(
        camera_count=1,
        clip_duration_seconds=10.0,
        max_temp_bytes_per_clip=1_000_000,
    )

    plan = plan_camera_modes(probe, policy)

    assert plan.discovered_candidate_count > 0
    assert plan.selected == ()
    assert plan.skipped_summary["temporary_clip_budget"] > 0
    assert any(
        "exceeded the temporary clip budget" in warning
        for warning in plan.warnings
    )


def test_macos_budget_uses_conservative_cvpixelbuffer_storage_envelope() -> (
    None
):
    device = DeviceRecord(
        identifier="detail",
        name="AVFoundation Detail Camera",
        backend="avfoundation",
        nodes=("detail",),
        physical_id=Evidence.unknown("fixture", source="test"),
    )
    probe = ProbeResult(
        device=device,
        metadata=Evidence.unknown("fixture", source="test"),
        capabilities=Evidence.supported(
            (
                {
                    "width": 2592,
                    "height": 1520,
                    "frame_rate": {
                        "kind": "discrete",
                        "minimum_fps": 30.0,
                        "maximum_fps": 30.0,
                    },
                    "delivered_pixel_formats": {
                        "status": "SUPPORTED",
                        "value": ["nv12"],
                    },
                },
            ),
            source="test",
        ),
        controls=Evidence.unknown("fixture", source="test"),
        usb=Evidence.unknown("fixture", source="test"),
    )

    plan = plan_camera_modes(
        probe,
        QualificationPolicy(camera_count=1, clip_duration_seconds=10.0),
    )
    candidate = select_candidate_modes(
        probe,
        clip_duration_seconds=10.0,
        max_temp_bytes_per_clip=2_000_000_000,
        max_modes=1,
    )[0]
    exact_budget_selection = select_candidate_modes(
        probe,
        clip_duration_seconds=10.0,
        max_temp_bytes_per_clip=520_058_881,
        max_modes=1,
    )
    below_budget_selection = select_candidate_modes(
        probe,
        clip_duration_seconds=10.0,
        max_temp_bytes_per_clip=520_058_880,
        max_modes=1,
    )

    assert candidate.theoretical_clip_bytes == 1_950_220_801
    assert candidate.temporary_clip_budget_bytes == 520_058_881
    serialized = candidate.to_dict()
    assert serialized["theoretical_clip_bytes"] == 1_950_220_801
    assert serialized["temporary_clip_budget_bytes"] == 520_058_881
    assert exact_budget_selection
    assert below_budget_selection == ()
    assert plan.selected
    assert plan.skipped_summary["temporary_clip_budget"] == 0


def test_standard_profile_covers_resolution_fps_matrix_before_formats() -> None:
    targets = (
        (1280, 720),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    )

    plan = plan_camera_modes(
        standard_matrix_probe(),
        QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=8,
            target_resolutions=targets,
        ),
    )

    selected = [
        (
            candidate.mode.width,
            candidate.mode.height,
            round(candidate.mode.fps.as_float()),
            candidate.mode.pixel_format,
        )
        for candidate in plan.selected
    ]
    assert selected == [
        (1280, 720, 30, "nv12"),
        (1920, 1080, 30, "nv12"),
        (2560, 1440, 30, "nv12"),
        (3840, 2160, 30, "nv12"),
        (1280, 720, 60, "nv12"),
        (1920, 1080, 60, "nv12"),
        (1280, 720, 30, "yuyv422"),
        (1920, 1080, 30, "yuyv422"),
    ]
    assert all(
        candidate.mode.fps.as_float() >= 29.9 for candidate in plan.selected
    )
    assert plan.skipped_summary["temporary_clip_budget"] == 0
    coverage = plan.skipped_summary["target_resolution_coverage"]
    assert isinstance(coverage, dict)
    assert coverage["status"] == "SUPPORTED"


def test_standard_profile_preserves_fractional_broadcast_rates() -> None:
    plan = plan_camera_modes(
        standard_matrix_probe(baseline_fps=29.97, motion_fps=59.94),
        QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=2,
            target_resolutions=((1280, 720),),
        ),
    )

    assert [
        (candidate.mode.fps.numerator, candidate.mode.fps.denominator)
        for candidate in plan.selected
    ] == [(2997, 100), (2997, 50)]


def test_standard_profile_honors_small_limit_and_reports_coverage_gap() -> None:
    targets = (
        (1280, 720),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    )

    plan = plan_camera_modes(
        standard_matrix_probe(),
        QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=3,
            target_resolutions=targets,
        ),
    )

    assert [
        (candidate.mode.width, candidate.mode.height)
        for candidate in plan.selected
    ] == [(1280, 720), (1920, 1080), (3840, 2160)]
    coverage = plan.skipped_summary["target_resolution_coverage"]
    assert isinstance(coverage, dict)
    assert coverage["selection_limited"] == [[2560, 1440]]
    assert coverage["selection_limited_modes"] == [
        [1280, 720, 60],
        [1920, 1080, 60],
        [2560, 1440, 30],
    ]
    assert any("--max-modes limited" in warning for warning in plan.warnings)


def test_standard_profile_reports_advertised_motion_modes_lost_to_limit() -> (
    None
):
    targets = (
        (1280, 720),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    )

    plan = plan_camera_modes(
        standard_matrix_probe(),
        QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=4,
            target_resolutions=targets,
        ),
    )

    coverage = plan.skipped_summary["target_resolution_coverage"]
    assert isinstance(coverage, dict)
    assert coverage["selected"] == [
        [1280, 720],
        [1920, 1080],
        [2560, 1440],
        [3840, 2160],
    ]
    assert coverage["selection_limited"] == []
    assert coverage["selection_limited_modes"] == [
        [1280, 720, 60],
        [1920, 1080, 60],
    ]
    assert coverage["status"] == "UNKNOWN"


def test_standard_profile_uses_exact_dimensions_without_legacy_fallback() -> (
    None
):
    plan = plan_camera_modes(
        standard_matrix_probe(),
        QualificationPolicy(
            camera_count=1,
            target_resolutions=((2048, 1080),),
        ),
    )

    assert plan.selected == ()
    coverage = plan.skipped_summary["target_resolution_coverage"]
    assert isinstance(coverage, dict)
    assert coverage["missing"] == [[2048, 1080]]
    assert plan.skipped_summary["resolution_filter"] == 45


def test_incomplete_standard_matrix_keeps_qualification_partial(
    tmp_path: Path,
) -> None:
    targets = (
        (1280, 720),
        (1920, 1080),
        (2560, 1440),
        (3840, 2160),
    )
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()

    outcome = run_automatic_qualification(
        (standard_matrix_probe(),),
        policy=QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=4,
            target_resolutions=targets,
        ),
        temp_parent=tmp_path,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=successful_inspector,
    )

    assert all(
        result.status is EvidenceStatus.SUPPORTED
        for result in outcome.benchmarks
    )
    assert outcome.summary.status == "partial"
    assert outcome.summary.counts["requested_target_resolutions"] == 4
    assert outcome.summary.counts["selected_target_resolutions"] == 4


def test_macos_automatic_capture_uses_stable_name_selector(
    tmp_path: Path,
) -> None:
    probe = MacOSBackend(macos_runner()).probe("1")
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    policy = QualificationPolicy(
        camera_count=1,
        clip_duration_seconds=10.0,
        warmup_seconds=1.0,
        max_modes_per_camera=1,
    )

    outcome = run_automatic_qualification(
        (probe,),
        policy=policy,
        temp_parent=tmp_path,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=successful_inspector,
    )

    assert outcome.summary.status == "completed"
    assert len(calls) == 1
    request = calls[0][0]
    assert isinstance(request, CaptureRequest)
    assert request.device == "1"
    assert request.capture_selector == "Caméra Über ✨"


def test_single_camera_qualification_uses_exact_total_duration_and_cleans(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    messages: list[str] = []
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()
    policy = QualificationPolicy(
        camera_count=1,
        clip_duration_seconds=10.0,
        warmup_seconds=1.0,
        max_modes_per_camera=3,
    )

    outcome = run_automatic_qualification(
        (probe,),
        policy=policy,
        temp_parent=temp_parent,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=successful_inspector,
        progress=messages.append,
        scene_note="fixture room",
    )

    assert outcome.summary.status == "completed"
    assert len(outcome.benchmarks) == 3
    assert len(calls) == 3
    assert all(call[0].duration_seconds == 10.0 for call in calls)
    assert all(call[2] == policy.max_temp_bytes_per_clip for call in calls)
    assert all(call[3] == policy.validation_clip_seconds for call in calls)
    assert all(
        result.request.duration_seconds == 9.0 for result in outcome.benchmarks
    )
    assert all(not clip.retained for clip in outcome.summary.temporary_clips)
    assert all(
        clip.cleanup_status is EvidenceStatus.SUPPORTED
        for clip in outcome.summary.temporary_clips
    )
    assert not list(temp_parent.iterdir())
    assert len(messages) == 3
    document = json.dumps(outcome.summary.to_dict())
    assert str(temp_parent) not in document
    assert "fixture room" in json.dumps(
        [result.to_dict() for result in outcome.benchmarks]
    )


def test_two_camera_qualification_adds_one_bounded_pair_trial(
    tmp_path: Path,
) -> None:
    first = linux_probe(tmp_path)
    second_device = DeviceRecord(
        identifier="/dev/video4",
        name="Second Fixture Camera",
        backend=first.device.backend,
        nodes=("/dev/video4",),
        physical_id=Evidence.supported("second-camera", source="test"),
        metadata={},
    )
    second = replace(first, device=second_device)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()
    policy = QualificationPolicy(
        camera_count=2,
        clip_duration_seconds=10.0,
        warmup_seconds=1.0,
        max_modes_per_camera=1,
        max_concurrent_trials=1,
    )

    outcome = run_automatic_qualification(
        (first, second),
        policy=policy,
        temp_parent=temp_parent,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=successful_inspector,
    )

    assert outcome.summary.status == "completed"
    assert len(outcome.multi_camera_runs) == 1
    assert len(outcome.benchmarks) == 4
    assert len(calls) == 4
    assert len(outcome.summary.concurrent_trials) == 1
    assert outcome.recommendations["recommended_pair"]["status"] == "SUPPORTED"
    assert not list(temp_parent.iterdir())


def test_two_camera_recommendation_excludes_invalid_concurrent_clips(
    tmp_path: Path,
) -> None:
    first = linux_probe(tmp_path)
    second_device = DeviceRecord(
        identifier="/dev/video4",
        name="Second Fixture Camera",
        backend=first.device.backend,
        nodes=("/dev/video4",),
        physical_id=Evidence.supported("second-camera", source="test"),
        metadata={},
    )
    second = replace(first, device=second_device)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    def phase_inspector(path: Path) -> dict[str, object]:
        return {
            "status": "SUPPORTED",
            "size_bytes": path.stat().st_size,
            "duration_seconds": (
                0.1 if path.name.startswith("concurrent") else 1.0
            ),
            "video_stream": {"codec": "fixture"},
        }

    outcome = run_automatic_qualification(
        (first, second),
        policy=QualificationPolicy(
            camera_count=2,
            max_modes_per_camera=1,
            max_concurrent_trials=1,
        ),
        temp_parent=temp_parent,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=phase_inspector,
    )

    assert outcome.summary.status == "partial"
    assert outcome.recommendations["status"] == "UNKNOWN"
    assert outcome.recommendations["recommended_pair"]["status"] == "UNKNOWN"
    assert all(
        recommendation["status"] == "SUPPORTED"
        for recommendation in outcome.recommendations["per_device"].values()
    )
    assert not list(temp_parent.iterdir())


def test_failed_clip_validation_is_partial_but_always_cleaned(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    outcome = run_automatic_qualification(
        (probe,),
        policy=QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=1,
        ),
        temp_parent=temp_parent,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=lambda path: {
            "status": "FAILED",
            "reason": "fixture validation failure",
            "size_bytes": path.stat().st_size,
        },
    )

    assert outcome.benchmarks[0].status is EvidenceStatus.SUPPORTED
    assert outcome.summary.status == "partial"
    assert outcome.summary.temporary_clips[0].status is EvidenceStatus.FAILED
    assert outcome.recommendations["status"] == "UNKNOWN"
    assert not list(temp_parent.iterdir())


def test_unknown_benchmark_with_metrics_and_valid_clip_is_partial(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    outcome = run_automatic_qualification(
        (probe,),
        policy=QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=1,
        ),
        temp_parent=temp_parent,
        capture_factory=lambda: UnknownNegotiationFakeCapture(calls, lock),
        recording_inspector=successful_inspector,
    )

    benchmark = outcome.benchmarks[0]
    clip = outcome.summary.temporary_clips[0]
    assert benchmark.status is EvidenceStatus.UNKNOWN
    assert benchmark.timing is not None
    assert benchmark.throughput is not None
    assert clip.status is EvidenceStatus.SUPPORTED
    assert clip.cleanup_status is EvidenceStatus.SUPPORTED
    assert not clip.retained
    assert outcome.summary.status == "partial"
    assert not list(temp_parent.iterdir())


def test_unknown_benchmark_without_valid_clip_evidence_is_failed(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    outcome = run_automatic_qualification(
        (probe,),
        policy=QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=1,
        ),
        temp_parent=temp_parent,
        capture_factory=lambda: UnknownNegotiationFakeCapture(calls, lock),
        recording_inspector=lambda path: {
            "status": "FAILED",
            "reason": "fixture validation failure",
            "size_bytes": path.stat().st_size,
        },
    )

    benchmark = outcome.benchmarks[0]
    clip = outcome.summary.temporary_clips[0]
    assert benchmark.status is EvidenceStatus.UNKNOWN
    assert benchmark.timing is not None
    assert benchmark.throughput is not None
    assert clip.status is EvidenceStatus.FAILED
    assert clip.cleanup_status is EvidenceStatus.SUPPORTED
    assert outcome.summary.status == "failed"
    assert not list(temp_parent.iterdir())


def test_failed_negotiation_mismatch_with_valid_clip_is_failed(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    outcome = run_automatic_qualification(
        (probe,),
        policy=QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=1,
        ),
        temp_parent=temp_parent,
        capture_factory=lambda: MismatchedNegotiationFakeCapture(calls, lock),
        recording_inspector=successful_inspector,
    )

    benchmark = outcome.benchmarks[0]
    clip = outcome.summary.temporary_clips[0]
    assert benchmark.status is EvidenceStatus.FAILED
    assert benchmark.metadata["negotiation"] == "mismatched"
    assert benchmark.timing is not None
    assert benchmark.throughput is not None
    assert clip.status is EvidenceStatus.SUPPORTED
    assert clip.cleanup_status is EvidenceStatus.SUPPORTED
    assert outcome.summary.status == "failed"
    assert not list(temp_parent.iterdir())


def test_short_structural_clip_is_rejected_and_not_recommended(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    outcome = run_automatic_qualification(
        (probe,),
        policy=QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=1,
        ),
        temp_parent=temp_parent,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=lambda path: {
            "status": "SUPPORTED",
            "size_bytes": path.stat().st_size,
            "duration_seconds": 0.5,
            "video_stream": {"codec": "fixture"},
        },
    )

    clip = outcome.summary.temporary_clips[0]
    assert clip.status is EvidenceStatus.FAILED
    assert "duration did not match" in str(clip.ffprobe["reason"])
    duration_validation = clip.ffprobe["duration_validation"]
    assert isinstance(duration_validation, dict)
    assert duration_validation["tolerance_seconds"] == pytest.approx(0.15)
    assert outcome.summary.status == "partial"
    assert outcome.recommendations["status"] == "UNKNOWN"
    assert not list(temp_parent.iterdir())


def test_failed_capture_stderr_does_not_persist_temporary_path(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    class PathEchoingFailure:

        def capture(
            self,
            request: CaptureRequest,
            *,
            output_path: Path | None = None,
            max_output_bytes: int | None = None,
            output_duration_seconds: float | None = None,
        ):
            del max_output_bytes, output_duration_seconds
            assert output_path is not None
            output_path.write_bytes(b"temporary-video")
            return make_telemetry(
                request=request,
                returncode=1,
                error_code="FIXTURE_CAPTURE_FAILURE",
                stderr_tail=(f"Output failed: {output_path}",),
            )

    outcome = run_automatic_qualification(
        (probe,),
        policy=QualificationPolicy(
            camera_count=1,
            max_modes_per_camera=1,
        ),
        temp_parent=temp_parent,
        capture_factory=PathEchoingFailure,
        recording_inspector=successful_inspector,
    )

    benchmark_json = json.dumps(outcome.benchmarks[0].to_dict())
    assert str(temp_parent) not in benchmark_json
    assert "<temporary-workspace>" in benchmark_json
    assert not list(temp_parent.iterdir())


def test_two_camera_status_requires_candidate_coverage_for_both_devices(
    tmp_path: Path,
) -> None:
    first = linux_probe(tmp_path)
    second_device = DeviceRecord(
        identifier="/dev/video4",
        name="Second Fixture Camera",
        backend=first.device.backend,
        nodes=("/dev/video4",),
        physical_id=Evidence.supported("second-camera", source="test"),
        metadata={},
    )
    second = replace(
        first,
        device=second_device,
        capabilities=Evidence.unknown(
            "fixture capability gap",
            source="test",
        ),
    )
    calls: list[tuple[object, Path, int | None, float | None]] = []
    lock = threading.Lock()
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    outcome = run_automatic_qualification(
        (first, second),
        policy=QualificationPolicy(
            camera_count=2,
            max_modes_per_camera=1,
        ),
        temp_parent=temp_parent,
        capture_factory=lambda: RecordingFakeCapture(calls, lock),
        recording_inspector=successful_inspector,
    )

    assert [len(plan.selected) for plan in outcome.summary.camera_plans] == [
        1,
        0,
    ]
    assert outcome.summary.status == "partial"
    assert outcome.multi_camera_runs == ()
    assert outcome.recommendations["recommended_pair"]["status"] == "UNKNOWN"
    assert not list(temp_parent.iterdir())


def test_unknown_capabilities_do_not_trigger_guessed_capture(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    unknown = replace(
        probe,
        capabilities=Evidence.unknown(
            "fixture capability gap",
            source="test",
        ),
    )
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    outcome = run_automatic_qualification(
        (unknown,),
        policy=QualificationPolicy(camera_count=1),
        temp_parent=temp_parent,
        capture_factory=lambda: (_ for _ in ()).throw(
            AssertionError("capture must not run")
        ),
    )

    assert outcome.summary.status == "failed"
    assert outcome.benchmarks == ()
    assert outcome.summary.counts["attempted_benchmarks"] == 0
    assert not list(temp_parent.iterdir())


def test_keyboard_interrupt_removes_private_workspace(
    tmp_path: Path,
) -> None:
    probe = linux_probe(tmp_path)
    temp_parent = tmp_path / "temporary-parent"
    temp_parent.mkdir()

    class InterruptingCapture:

        def capture(
            self,
            request: object,
            *,
            output_path: Path | None = None,
            max_output_bytes: int | None = None,
            output_duration_seconds: float | None = None,
        ):
            del request, max_output_bytes, output_duration_seconds
            assert output_path is not None
            output_path.write_bytes(b"partial temporary video")
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        run_automatic_qualification(
            (probe,),
            policy=QualificationPolicy(
                camera_count=1,
                max_modes_per_camera=1,
            ),
            temp_parent=temp_parent,
            capture_factory=InterruptingCapture,
        )

    assert not list(temp_parent.iterdir())
