from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from camprobe.parsers.avfoundation import (
    DeviceListingStatus,
    parse_avfoundation_capabilities,
    parse_avfoundation_devices,
)

FIXTURES = Path(__file__).parent / "fixtures" / "macos"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_device_listing_keeps_video_indices_duplicates_and_unicode() -> None:
    listing = parse_avfoundation_devices(fixture("avfoundation_devices.txt"))

    assert listing.status is DeviceListingStatus.OK
    assert [(device.index, device.name) for device in listing.devices] == [
        (0, "FaceTime HD Camera"),
        (1, "Caméra Über ✨"),
        (2, "USB Camera"),
        (3, "USB Camera"),
        (4, "Capture screen 0"),
    ]
    assert [device.selector for device in listing.devices] == [
        "0:none",
        "1:none",
        "2:none",
        "3:none",
        "4:none",
    ]
    assert listing.to_dict()["devices"][1]["name"] == "Caméra Über ✨"


def test_device_listing_ignores_audio_only_entries() -> None:
    listing = parse_avfoundation_devices(fixture("avfoundation_empty.txt"))

    assert listing.status is DeviceListingStatus.NO_DEVICES
    assert listing.devices == ()
    assert listing.video_section_seen


@pytest.mark.parametrize(
    ("output", "status"),
    [
        ("", DeviceListingStatus.EMPTY_OUTPUT),
        (
            fixture("avfoundation_permission_denied.txt"),
            DeviceListingStatus.PERMISSION_DENIED,
        ),
        ("ffmpeg: an unrelated diagnostic", DeviceListingStatus.UNRECOGNIZED),
    ],
)
def test_device_listing_reports_non_success_states(
    output: str, status: DeviceListingStatus
) -> None:
    listing = parse_avfoundation_devices(output)

    assert listing.status is status
    assert listing.devices == ()


def test_headerless_listing_is_explicitly_best_effort() -> None:
    listing = parse_avfoundation_devices(
        "\x1b[31m[0] Première caméra\x1b[0m\n[1] Première caméra\n"
    )

    assert listing.status is DeviceListingStatus.OK
    assert [device.name for device in listing.devices] == [
        "Première caméra",
        "Première caméra",
    ]
    assert listing.assumed_video_section
    assert not listing.video_section_seen


def test_capabilities_keep_modes_and_pixel_formats_independent() -> None:
    capabilities = parse_avfoundation_capabilities(
        fixture("avfoundation_supported_modes.txt")
    )

    assert [
        (
            mode.width,
            mode.height,
            mode.minimum_fps,
            mode.maximum_fps,
            mode.is_discrete,
        )
        for mode in capabilities.mode_ranges
    ] == [
        (1920, 1080, 1.0, 30.0, False),
        (1280, 720, pytest.approx(29.97002997), 60.0, False),
        (640, 480, 30.0, 30.0, True),
    ]
    assert capabilities.pixel_formats == ("uyvy422", "yuyv422", "nv12", "bgra")
    as_dict = capabilities.to_dict()
    assert as_dict["pixel_format_mode_combinations"] is None
    assert as_dict["pixel_format_mode_combinations_known"] is False
    assert "malformed supported-mode line" in capabilities.warnings[0]


def test_empty_capability_sections_are_not_fabricated() -> None:
    capabilities = parse_avfoundation_capabilities(
        "[avfoundation @ 0x1] Supported modes:\n[avfoundation @ 0x1] Supported pixel formats:\n"
    )

    assert capabilities.mode_ranges == ()
    assert capabilities.pixel_formats == ()
    assert len(capabilities.warnings) == 2


def test_repeated_log_summary_does_not_end_supported_modes_section() -> None:
    capabilities = parse_avfoundation_capabilities(
        """
[in#0 @ 0x1] Supported modes:
[in#0 @ 0x1]   320x240@[30.000030 30.000030]fps
[in#0 @ 0x1]   480x320@[30.000030 30.000030]fps
    Last message repeated 1 times
[in#0 @ 0x1]   640x360@[60.000240 60.000240]fps
[in#0 @ 0x1]   3840x2160@[30.000030 30.000030]fps
"""
    )

    assert [
        (mode.width, mode.height, mode.maximum_fps)
        for mode in capabilities.mode_ranges
    ] == [
        (320, 240, pytest.approx(30.00003)),
        (480, 320, pytest.approx(30.00003)),
        (640, 360, pytest.approx(60.00024)),
        (3840, 2160, pytest.approx(30.00003)),
    ]
    assert capabilities.warnings == ()


def test_repeated_log_summary_does_not_end_pixel_formats_section() -> None:
    capabilities = parse_avfoundation_capabilities(
        """
[in#0 @ 0x1] Supported pixel formats:
[in#0 @ 0x1]   nv12
    Last message repeated 2 times
[in#0 @ 0x1]   yuyv422
"""
    )

    assert capabilities.pixel_formats == ("nv12", "yuyv422")
    assert capabilities.warnings == ()


def test_parser_models_are_immutable_and_json_serializable() -> None:
    listing = parse_avfoundation_devices(fixture("avfoundation_devices.txt"))
    capabilities = parse_avfoundation_capabilities(
        fixture("avfoundation_supported_modes.txt")
    )

    with pytest.raises(FrozenInstanceError):
        listing.devices[0].name = "changed"  # type: ignore[misc]

    json.dumps(listing.to_dict(), ensure_ascii=False)
    json.dumps(capabilities.to_dict(), ensure_ascii=False)
