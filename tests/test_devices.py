from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

import pytest

from camprobe.devices.linux import LinuxBackend
from camprobe.devices.macos import MacOSBackend
from camprobe.errors import DependencyError, DeviceError
from camprobe.models import EvidenceStatus
from camprobe.runner import CommandResult

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeCommandRunner:
    """Small command boundary fake; unexpected commands fail the test."""

    def __init__(
        self,
        handler: Callable[[tuple[str, ...]], CommandResult],
    ) -> None:
        self._handler = handler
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
        command = tuple(argv)
        self.calls.append(command)
        return self._handler(command)


def command_result(
    argv: tuple[str, ...],
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 0,
) -> CommandResult:
    return CommandResult(
        argv=argv,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def linux_runner() -> FakeCommandRunner:
    def handle(argv: tuple[str, ...]) -> CommandResult:
        if argv == ("v4l2-ctl", "--list-devices"):
            return command_result(argv, stdout=fixture("v4l2_list_devices.txt"))
        if "--all" in argv:
            node = argv[argv.index("--device") + 1]
            output = (
                fixture("v4l2_all_metadata.txt")
                if node == "/dev/video1"
                else fixture("v4l2_all_capture.txt")
            )
            return command_result(argv, stdout=output)
        if "--list-formats-ext" in argv:
            return command_result(argv, stdout=fixture("v4l2_formats_ext.txt"))
        if "--list-ctrls-menus" in argv:
            return command_result(argv, stdout=fixture("v4l2_controls.txt"))
        raise AssertionError(f"unexpected command: {argv!r}")

    return FakeCommandRunner(handle)


def test_linux_listing_groups_devices_and_filters_metadata_capture_node(
    tmp_path: Path,
) -> None:
    runner = linux_runner()
    by_id = tmp_path / "dev" / "v4l" / "by-id"
    by_id.mkdir(parents=True)
    stable_selector = by_id / "usb-C920-video-index0"
    stable_selector.symlink_to("/dev/video0")
    backend = LinuxBackend(
        runner,
        dev_root=tmp_path / "dev",
        sys_class_root=tmp_path / "missing-sysfs",
    )

    devices = backend.list_devices()

    assert len(devices) == 2
    c920 = devices[0]
    assert c920.name == "HD Pro Webcam C920"
    assert c920.identifier == str(stable_selector)
    assert c920.nodes == ("/dev/video0",)
    assert c920.metadata["all_listed_nodes"] == [
        "/dev/video0",
        "/dev/video1",
        "/dev/media0",
    ]
    assert c920.metadata["capture_nodes"] == ["/dev/video0"]
    assert "/dev/video1" not in c920.nodes
    assert c920.physical_id.status is EvidenceStatus.SUPPORTED
    assert c920.physical_id.value == "usb-0000:00:14.0-2"
    json.dumps(c920.to_dict())


def test_linux_probe_reports_independent_evidence_without_hardware(
    tmp_path: Path,
) -> None:
    runner = linux_runner()
    backend = LinuxBackend(
        runner,
        dev_root=tmp_path / "dev",
        sys_class_root=tmp_path / "missing-sysfs",
    )

    probe = backend.probe("/dev/video0")

    assert probe.metadata.status is EvidenceStatus.SUPPORTED
    assert probe.capabilities.status is EvidenceStatus.SUPPORTED
    assert probe.controls.status is EvidenceStatus.SUPPORTED
    assert probe.usb.status is EvidenceStatus.UNKNOWN
    assert probe.capabilities.value is not None
    assert [item["fourcc"] for item in probe.capabilities.value] == [
        "MJPG",
        "YUYV",
    ]
    assert probe.controls.value is not None
    assert any(item["name"] == "brightness" for item in probe.controls.value)
    assert any("--list-formats-ext" in call for call in runner.calls)
    json.dumps(probe.to_dict())


def macos_runner(
    *,
    listing: str | None = None,
    capability_diagnostic: str | None = None,
    pixel_format_diagnostic: str | None = None,
    pixel_format_returncode: int = 0,
    format_mode_diagnostics: Mapping[str, str] | None = None,
) -> FakeCommandRunner:
    device_listing = listing or fixture("macos/avfoundation_devices.txt")
    supported_modes = capability_diagnostic or fixture(
        "macos/avfoundation_supported_modes.txt"
    )
    profiler = fixture("macos/system_profiler.json")

    def handle(argv: tuple[str, ...]) -> CommandResult:
        if argv[0] == "system_profiler":
            return command_result(argv, stdout=profiler)
        if argv[0] == "ffmpeg" and "-list_devices" in argv:
            # FFmpeg's listing mode commonly exits non-zero after printing its
            # useful device list to stderr.
            return command_result(argv, stderr=device_listing, returncode=1)
        if argv[0] == "ffmpeg" and "-frames:v" in argv:
            return command_result(
                argv,
                stderr=pixel_format_diagnostic or supported_modes,
                returncode=pixel_format_returncode,
            )
        if argv[0] == "ffmpeg":
            pixel_format = argv[argv.index("-pixel_format") + 1]
            if (
                format_mode_diagnostics is not None
                and pixel_format in format_mode_diagnostics
            ):
                return command_result(
                    argv,
                    stderr=format_mode_diagnostics[pixel_format],
                    returncode=1,
                )
            return command_result(argv, stderr=supported_modes, returncode=1)
        raise AssertionError(f"unexpected command: {argv!r}")

    return FakeCommandRunner(handle)


def test_macos_listing_preserves_indices_and_best_effort_profiler_matches() -> (
    None
):
    backend = MacOSBackend(macos_runner())

    devices = backend.list_devices()

    assert [device.identifier for device in devices] == [
        "0",
        "1",
        "2",
        "3",
        "4",
    ]
    assert [device.name for device in devices[2:4]] == [
        "USB Camera",
        "USB Camera",
    ]
    builtin = devices[0]
    assert builtin.physical_id.status is EvidenceStatus.SUPPORTED
    assert builtin.physical_id.value == "0x8020000005ac1570"
    external = devices[1]
    assert external.metadata["usb_profiler"]["vendor_id"] == "0x046d"
    assert external.metadata["selector"] == "1:none"
    assert external.metadata["capture_selector"] == "Caméra Über ✨"
    assert external.metadata["capture_selector_kind"] == "name"
    assert devices[2].metadata["capture_selector"] == "2"
    assert devices[2].metadata["capture_selector_kind"] == "numeric_index"
    assert any("duplicated" in warning for warning in devices[2].warnings)
    assert (
        "do not identify the camera USB transport codec" in external.warnings[1]
    )


def test_macos_probe_reports_partial_modes_and_explicit_unknowns() -> None:
    runner = macos_runner()
    backend = MacOSBackend(runner)

    probe = backend.probe("1")

    assert probe.metadata.status is EvidenceStatus.SUPPORTED
    assert probe.usb.status is EvidenceStatus.SUPPORTED
    assert probe.controls.status is EvidenceStatus.UNSUPPORTED
    assert probe.capabilities.status is EvidenceStatus.SUPPORTED
    assert probe.capabilities.value is not None
    first_mode = probe.capabilities.value[0]
    assert first_mode["frame_rate"] == {
        "kind": "range",
        "minimum_fps": 1.0,
        "maximum_fps": 30.0,
    }
    assert first_mode["transport_format"]["status"] == "UNKNOWN"
    assert first_mode["delivered_pixel_formats"]["status"] == "SUPPORTED"
    assert "independent" in first_mode["combination_validity"]
    assert first_mode["pixel_format_mode_association"]["status"] == "UNKNOWN"
    assert not any("-frames:v" in call for call in runner.calls)
    mode_queries = [
        call
        for call in runner.calls
        if call[0] == "ffmpeg"
        and "-list_devices" not in call
        and "-frames:v" not in call
    ]
    assert len(mode_queries) == 1
    assert mode_queries[0][mode_queries[0].index("-loglevel") + 1] == (
        "repeat+info"
    )
    probe_inputs = [
        call[call.index("-i") + 1]
        for call in runner.calls
        if call[0] == "ffmpeg" and "-i" in call and "-list_devices" not in call
    ]
    assert probe_inputs
    assert set(probe_inputs) == {"Caméra Über ✨:none"}


def test_macos_probe_verifies_default_format_when_list_is_absent() -> None:
    modes_without_formats = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   480x320@[30.000030 30.000030]fps
[AVFoundation indev @ 0x1]   320x240@[30.000030 30.000030]fps
"""
    successful_frame = """
Input #0, avfoundation, from '1:none':
  Stream #0:0: Video: rawvideo, yuv420p, 320x240, 30 fps
"""
    runner = macos_runner(
        capability_diagnostic=modes_without_formats,
        pixel_format_diagnostic=successful_frame,
    )

    probe = MacOSBackend(runner).probe("1")

    assert probe.capabilities.value is not None
    delivered = probe.capabilities.value[0]["delivered_pixel_formats"]
    assert delivered["status"] == "SUPPORTED"
    assert delivered["value"] == ["yuv420p"]
    assert (
        delivered["source"]
        == "negotiated one-frame FFmpeg AVFoundation input stream"
    )
    verification = next(call for call in runner.calls if "-frames:v" in call)
    assert verification[verification.index("-video_size") + 1] == "320x240"
    assert verification[verification.index("-framerate") + 1] == "30.00003"
    assert verification[verification.index("-pixel_format") + 1] == "yuv420p"
    assert verification[verification.index("-map") + 1] == "0:v:0"
    assert "-an" in verification
    assert "-sn" in verification
    assert "-dn" in verification
    assert verification[verification.index("-c:v") + 1] == "copy"
    assert verification[verification.index("-frames:v") + 1] == "1"
    probe_commands = [
        call
        for call in runner.calls
        if call[0] == "ffmpeg" and "-list_devices" not in call
    ]
    assert len(probe_commands) == 2
    assert all(
        call[call.index("-pixel_format") + 1] == "yuv420p"
        for call in probe_commands
    )


def test_macos_probe_records_actual_negotiated_pixel_format() -> None:
    modes_without_formats = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   320x240@[30.000030 30.000030]fps
"""
    negotiated_frame = """
Input #0, avfoundation, from '1:none':
  Stream #0:0: Video: rawvideo, nv12, 320x240, 30 fps
"""
    runner = macos_runner(
        capability_diagnostic=modes_without_formats,
        pixel_format_diagnostic=negotiated_frame,
    )

    probe = MacOSBackend(runner).probe("1")

    assert probe.capabilities.value is not None
    delivered = probe.capabilities.value[0]["delivered_pixel_formats"]
    assert delivered["status"] == "SUPPORTED"
    assert delivered["value"] == ["nv12"]
    assert (
        delivered["source"]
        == "negotiated one-frame FFmpeg AVFoundation input stream"
    )


def test_macos_probe_keeps_formats_unknown_when_verification_fails() -> None:
    modes_without_formats = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   320x240@[30.000030 30.000030]fps
"""
    runner = macos_runner(
        capability_diagnostic=modes_without_formats,
        pixel_format_diagnostic="Error opening input: Input/output error",
        pixel_format_returncode=1,
    )

    probe = MacOSBackend(runner).probe("1")

    assert probe.capabilities.value is not None
    delivered = probe.capabilities.value[0]["delivered_pixel_formats"]
    assert delivered["status"] == "UNKNOWN"
    assert delivered["value"] is None
    assert "verification failed" in delivered["reason"]
    assert any("verification failed" in warning for warning in probe.warnings)


@pytest.mark.parametrize(
    ("diagnostic", "reason"),
    [
        ("Camera access was denied", "denied"),
        ("Device or resource busy", "busy"),
    ],
)
def test_macos_probe_classifies_mode_query_access_failures(
    diagnostic: str,
    reason: str,
) -> None:
    probe = MacOSBackend(macos_runner(capability_diagnostic=diagnostic)).probe(
        "1"
    )

    assert probe.capabilities.status is EvidenceStatus.FAILED
    assert probe.capabilities.reason is not None
    assert reason in probe.capabilities.reason


def test_macos_probe_does_not_trust_failed_negotiated_stream() -> None:
    modes_without_formats = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   320x240@[30.000030 30.000030]fps
"""
    failed_after_negotiation = """
Input #0, avfoundation, from '1:none':
  Stream #0:0: Video: rawvideo, nv12, 320x240, 30 fps
Error while reading from the camera
"""
    runner = macos_runner(
        capability_diagnostic=modes_without_formats,
        pixel_format_diagnostic=failed_after_negotiation,
        pixel_format_returncode=1,
    )

    probe = MacOSBackend(runner).probe("1")

    assert probe.capabilities.value is not None
    delivered = probe.capabilities.value[0]["delivered_pixel_formats"]
    assert delivered["status"] == "UNKNOWN"
    assert delivered["value"] is None


def test_macos_probe_keeps_timeout_as_unknown_evidence() -> None:
    modes_without_formats = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   320x240@[30.000030 30.000030]fps
"""
    base_runner = macos_runner(capability_diagnostic=modes_without_formats)

    def handle(argv: tuple[str, ...]) -> CommandResult:
        if "-frames:v" in argv:
            raise DependencyError("Command timed out after 20s: ffmpeg")
        return base_runner.run(argv)

    probe = MacOSBackend(FakeCommandRunner(handle)).probe("1")

    assert probe.capabilities.value is not None
    delivered = probe.capabilities.value[0]["delivered_pixel_formats"]
    assert delivered["status"] == "UNKNOWN"
    assert delivered["value"] is None
    assert "timed out after 20s" in delivered["reason"]
    assert any("could not complete" in warning for warning in probe.warnings)


def test_macos_probe_uses_fallback_list_when_default_format_is_rejected() -> (
    None
):
    modes_without_formats = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   1280x720@[30.000000 60.000000]fps
"""
    fallback_formats = """
[AVFoundation indev @ 0x1] Selected pixel format (yuv420p) is not supported by the input device.
[AVFoundation indev @ 0x1] Supported pixel formats:
[AVFoundation indev @ 0x1]   nv12
[AVFoundation indev @ 0x1]   uyvy422
[AVFoundation indev @ 0x1] Overriding selected pixel format to use nv12 instead.
Input #0, avfoundation, from '1:none':
  Stream #0:0: Video: rawvideo, nv12, 1280x720, 60 fps
"""
    runner = macos_runner(
        capability_diagnostic=modes_without_formats,
        pixel_format_diagnostic=fallback_formats,
    )

    probe = MacOSBackend(runner).probe("1")

    assert probe.capabilities.value is not None
    delivered = probe.capabilities.value[0]["delivered_pixel_formats"]
    assert delivered["status"] == "SUPPORTED"
    assert delivered["value"] == ["nv12", "uyvy422"]
    assert "fallback-formats" in delivered["source"]


def test_macos_probe_keeps_modes_and_fallback_formats_independent() -> None:
    initial_modes = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   320x240@[30.000030 30.000030]fps
[AVFoundation indev @ 0x1]   480x320@[30.000030 30.000030]fps
"""
    fallback_formats = """
[AVFoundation indev @ 0x1] Selected pixel format (yuv420p) is not supported by the input device.
[AVFoundation indev @ 0x1] Supported pixel formats:
[AVFoundation indev @ 0x1]   nv12
[AVFoundation indev @ 0x1]   yuyv422
[AVFoundation indev @ 0x1] Overriding selected pixel format to use nv12 instead.
"""
    runner = macos_runner(
        capability_diagnostic=initial_modes,
        pixel_format_diagnostic=fallback_formats,
        pixel_format_returncode=1,
        format_mode_diagnostics={
            "nv12": "must not be queried",
            "yuyv422": "must not be queried",
        },
    )

    probe = MacOSBackend(runner).probe("1")

    assert probe.capabilities.value is not None
    dimensions = {
        (mode["width"], mode["height"]) for mode in probe.capabilities.value
    }
    assert dimensions == {(320, 240), (480, 320)}
    assert all(
        mode["delivered_pixel_formats"]["value"] == ["nv12", "yuyv422"]
        for mode in probe.capabilities.value
    )
    assert all(
        mode["pixel_format_mode_association"]["status"] == "UNKNOWN"
        for mode in probe.capabilities.value
    )
    invalid_mode_queries = [
        call
        for call in runner.calls
        if "-frames:v" not in call
        and "-list_devices" not in call
        and call[0] == "ffmpeg"
    ]
    assert len(invalid_mode_queries) == 1
    assert (
        invalid_mode_queries[0][
            invalid_mode_queries[0].index("-pixel_format") + 1
        ]
        == "yuv420p"
    )


def test_macos_probe_marks_independent_mode_format_association_unknown() -> (
    None
):
    independent_lists = """
[AVFoundation indev @ 0x1] Selected video size (1x1) is not supported.
[AVFoundation indev @ 0x1] Supported modes:
[AVFoundation indev @ 0x1]   320x240@[30.000000 30.000000]fps
[AVFoundation indev @ 0x1] Supported pixel formats:
[AVFoundation indev @ 0x1]   nv12
"""
    runner = macos_runner(
        capability_diagnostic=independent_lists,
        format_mode_diagnostics={
            "nv12": "Error opening input: Input/output error",
        },
    )

    probe = MacOSBackend(runner).probe("1")

    assert probe.capabilities.value is not None
    mode = probe.capabilities.value[0]
    delivered = mode["delivered_pixel_formats"]
    assert delivered["status"] == "SUPPORTED"
    assert delivered["value"] == ["nv12"]
    assert mode["pixel_format_mode_association"]["status"] == "UNKNOWN"
    assert "independent" in mode["combination_validity"]


def test_macos_listing_permission_denial_is_actionable() -> None:
    backend = MacOSBackend(
        macos_runner(
            listing=fixture("macos/avfoundation_permission_denied.txt")
        )
    )

    with pytest.raises(DeviceError, match="allow camera access"):
        backend.list_devices()
