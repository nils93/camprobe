from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from camprobe.parsers.v4l2 import (
    parse_all_metadata,
    parse_list_ctrls_menus,
    parse_list_devices,
    parse_list_formats_ext,
    parse_querycap,
)

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def test_parse_list_devices_groups_nodes_without_guessing_node_roles() -> None:
    devices = parse_list_devices(fixture("v4l2_list_devices.txt"))

    assert len(devices) == 2
    assert devices[0].name == "HD Pro Webcam C920"
    assert devices[0].bus_info == "usb-0000:00:14.0-2"
    assert devices[0].nodes == ("/dev/video0", "/dev/video1", "/dev/media0")
    assert devices[0].video_nodes == ("/dev/video0", "/dev/video1")
    assert devices[0].media_nodes == ("/dev/media0",)
    assert devices[1].bus_info == "platform:ipu6-csi2 0"
    assert devices[0].to_dict()["nodes"] == [
        "/dev/video0",
        "/dev/video1",
        "/dev/media0",
    ]


def test_parse_list_formats_ext_keeps_valid_combinations_and_exact_2997() -> (
    None
):
    listing = parse_list_formats_ext(fixture("v4l2_formats_ext.txt"))

    assert listing.buffer_type == "Video Capture"
    assert [pixel_format.fourcc for pixel_format in listing.formats] == [
        "MJPG",
        "YUYV",
    ]

    mjpg = listing.formats[0]
    assert mjpg.description == "Motion-JPEG"
    assert mjpg.compressed is True
    assert mjpg.emulated is False
    assert [(size.width, size.height) for size in mjpg.sizes] == [
        (1920, 1080),
        (1280, 720),
    ]
    rate = mjpg.sizes[0].intervals[0]
    assert rate.kind == "discrete"
    assert rate.fps is not None
    assert (rate.fps.numerator, rate.fps.denominator) == (2997, 100)
    assert float(rate.fps) == pytest.approx(29.97)

    serialized = listing.to_dict()
    assert serialized["formats"][0]["sizes"][0]["intervals"][0]["fps"] == {
        "numerator": 2997,
        "denominator": 100,
    }
    json.dumps(serialized)


def test_parse_list_formats_ext_preserves_ranges_without_expansion() -> None:
    yuyv = parse_list_formats_ext(fixture("v4l2_formats_ext.txt")).formats[1]

    assert yuyv.fourcc == "YUYV"
    assert len(yuyv.sizes) == 2

    stepwise = yuyv.sizes[0]
    assert stepwise.kind == "stepwise"
    assert (
        stepwise.minimum_width,
        stepwise.minimum_height,
        stepwise.maximum_width,
        stepwise.maximum_height,
    ) == (320, 240, 1920, 1080)
    assert (stepwise.step_width, stepwise.step_height) == (2, 2)
    assert len(stepwise.intervals) == 1
    interval = stepwise.intervals[0]
    assert interval.kind == "stepwise"
    assert interval.minimum_seconds is not None
    assert interval.maximum_seconds is not None
    assert interval.step_seconds is not None
    assert float(interval.minimum_seconds) == pytest.approx(0.033)
    assert float(interval.maximum_seconds) == pytest.approx(1.0)
    assert float(interval.step_seconds) == pytest.approx(0.001)

    continuous = yuyv.sizes[1]
    assert continuous.kind == "continuous"
    assert continuous.step_width is None
    assert continuous.intervals[0].kind == "continuous"
    assert continuous.intervals[0].step_seconds is None


def test_parse_list_ctrls_menus_handles_negative_values_flags_and_menus() -> (
    None
):
    controls = parse_list_ctrls_menus(fixture("v4l2_controls.txt"))
    by_name = {control.name: control for control in controls}

    brightness = by_name["brightness"]
    assert brightness.minimum == -64
    assert brightness.maximum == 64
    assert brightness.default == 0
    assert brightness.value == -12

    contrast = by_name["contrast"]
    assert contrast.flags == ("inactive", "volatile")

    frequency = by_name["power_line_frequency"]
    assert frequency.value == 2
    assert frequency.value_label == "60 Hz"
    assert [(entry.value, entry.label) for entry in frequency.menu_entries] == [
        (0, "Disabled"),
        (1, "50 Hz"),
        (2, "60 Hz"),
    ]

    exposure = by_name["exposure_auto"]
    assert exposure.value_label == "Manual Mode"
    assert exposure.menu_entries[1].value == 3
    assert exposure.menu_entries[1].label == "Aperture Priority Mode"
    json.dumps([control.to_dict() for control in controls])


def test_parse_querycap_uses_device_caps_for_capture_node_classification() -> (
    None
):
    metadata = parse_querycap(fixture("v4l2_all_capture.txt"))

    assert metadata.driver_name == "uvcvideo"
    assert metadata.card_type == "HD Pro Webcam C920"
    assert metadata.bus_info == "usb-0000:00:14.0-2"
    assert metadata.capabilities_mask == 0x84A00001
    assert metadata.device_caps_mask == 0x04200001
    assert metadata.is_video_capture_node is True
    assert metadata.is_metadata_capture_node is False
    assert metadata.supports_streaming is True
    assert metadata.node_kind == "video_capture"
    assert "Metadata Capture" in metadata.capabilities
    assert "Metadata Capture" not in metadata.effective_capabilities


def test_parse_querycap_identifies_metadata_only_node() -> None:
    metadata = parse_all_metadata(fixture("v4l2_all_metadata.txt"))

    assert metadata.is_video_capture_node is False
    assert metadata.is_metadata_capture_node is True
    assert metadata.supports_streaming is True
    assert metadata.node_kind == "metadata_capture"
    assert metadata.effective_capabilities == (
        "Metadata Capture",
        "Streaming",
        "Extended Pix Format",
    )
    assert metadata.to_dict()["node_kind"] == "metadata_capture"


def test_public_parser_models_are_immutable() -> None:
    device = parse_list_devices(fixture("v4l2_list_devices.txt"))[0]

    with pytest.raises(FrozenInstanceError):
        device.name = "changed"  # type: ignore[misc]
