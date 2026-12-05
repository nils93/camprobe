from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from camprobe.parsers.system_profiler import (
    parse_camera_profiler_json,
    parse_system_profiler_json,
    parse_usb_profiler_json,
)

FIXTURES = Path(__file__).parent / "fixtures" / "macos"


def fixture_bytes(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def test_combined_profiler_json_walks_camera_and_usb_trees() -> None:
    result = parse_system_profiler_json(fixture_bytes("system_profiler.json"))

    assert [camera.name for camera in result.cameras] == [
        "FaceTime HD Camera",
        "Caméra Über ✨",
    ]
    assert result.cameras[0].model_id == (
        "Apple Camera VendorID_0x106B ProductID_0x1570"
    )
    assert result.cameras[1].path == ("External camera group", "Caméra Über ✨")

    assert [device.name for device in result.usb_devices] == [
        "USB Hub",
        "Caméra Über ✨",
        "USB Camera",
    ]
    camera = result.usb_devices[1]
    assert camera.vendor_id == "0x046d"
    assert camera.product_id == "0x0825"
    assert camera.serial_number == "CAM-\N{GREEK SMALL LETTER ALPHA}-001"
    assert camera.bus_name == "USB 3.1 Bus"
    assert camera.host_controller == "AppleUSBXHCISPT"
    assert camera.path == ("USB 3.1 Bus", "USB Hub", "Caméra Über ✨")
    assert dict(camera.metadata)["extra_scalar"] == 7

    second_bus_camera = result.usb_devices[2]
    assert second_bus_camera.bus_name == "USB4 Bus"
    assert second_bus_camera.host_controller == "AppleT8103USBXHCI"
    assert result.warnings == ()


def test_profiler_to_dict_contains_plain_immutable_data() -> None:
    result = parse_system_profiler_json(fixture_bytes("system_profiler.json"))
    data = result.to_dict()

    assert data["cameras"][1]["name"] == "Caméra Über ✨"
    assert data["usb_devices"][1]["path"] == [
        "USB 3.1 Bus",
        "USB Hub",
        "Caméra Über ✨",
    ]
    assert data["warnings"] == []
    json.dumps(data, ensure_ascii=False)

    with pytest.raises(FrozenInstanceError):
        result.cameras[0].name = "changed"  # type: ignore[misc]


def test_separate_unwrapped_camera_and_usb_documents() -> None:
    camera_payload = [
        {
            "_name": "Legacy camera group",
            "items": [
                {
                    "_name": "Unwrapped Camera",
                    "manufacturer": "Example",
                }
            ],
        }
    ]
    usb_payload = [
        {
            "_name": "Test Bus",
            "host_controller": "Controller",
            "items": [
                {
                    "_name": "Unwrapped Camera",
                    "vendor_id": "0xCAFE (Example)",
                    "product_id": "0x0001",
                }
            ],
        }
    ]

    camera_result = parse_camera_profiler_json(camera_payload)
    usb_result = parse_usb_profiler_json(usb_payload)
    combined = parse_system_profiler_json(camera_payload, usb_payload)

    assert [camera.name for camera in camera_result.cameras] == [
        "Unwrapped Camera"
    ]
    assert [device.name for device in usb_result.usb_devices] == [
        "Unwrapped Camera"
    ]
    assert combined.cameras == camera_result.cameras
    assert combined.usb_devices == usb_result.usb_devices


def test_invalid_empty_and_unrelated_json_are_non_fatal() -> None:
    invalid = parse_system_profiler_json('{"SPCameraDataType": [')
    empty = parse_system_profiler_json("")
    unrelated = parse_system_profiler_json('{"SPHardwareDataType": []}')

    assert invalid.cameras == ()
    assert "invalid system_profiler JSON" in invalid.warnings[0]
    assert empty.usb_devices == ()
    assert empty.warnings == ("system_profiler output was empty",)
    assert unrelated.warnings == (
        "no SPCameraDataType or SPUSBDataType section found",
    )


def test_surrounding_diagnostic_text_is_ignored_best_effort() -> None:
    result = parse_system_profiler_json(
        '[system_profiler] warning before JSON\n{"SPCameraDataType": '
        '[{"_name": "Camera", "spcamera_unique-id": "1"}]}\ntrailing warning'
    )

    assert [camera.name for camera in result.cameras] == ["Camera"]
    assert result.warnings == (
        "ignored non-JSON text surrounding system_profiler output",
    )
