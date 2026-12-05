"""Best-effort parsers for macOS ``system_profiler -json`` output.

Apple has changed individual JSON keys between macOS releases and USB trees
may contain buses, hubs, and devices at arbitrary depths.  The parser uses a
small set of normalized aliases for commonly useful fields, retains every
scalar field as immutable metadata, and walks nested mappings/lists
recursively.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TypeAlias

ProfilerScalar: TypeAlias = bool | int | float | str | None
MetadataItems: TypeAlias = tuple[tuple[str, ProfilerScalar], ...]

_CAMERA_SECTION = "spcameradatatype"
_USB_SECTION = "spusbdatatype"
_HEX_IDENTIFIER = re.compile(r"0x[0-9a-fA-F]+")
_MAX_DEPTH = 64


@dataclass(frozen=True, slots=True)
class CameraMetadata:
    """One camera record reported by ``SPCameraDataType``."""

    name: str
    model_id: str | None
    unique_id: str | None
    manufacturer: str | None
    location_id: str | None
    connection_type: str | None
    path: tuple[str, ...]
    metadata: MetadataItems

    def to_dict(self) -> dict[str, object]:
        """Return this camera record as a JSON-compatible mapping."""
        return {
            "name": self.name,
            "model_id": self.model_id,
            "unique_id": self.unique_id,
            "manufacturer": self.manufacturer,
            "location_id": self.location_id,
            "connection_type": self.connection_type,
            "path": list(self.path),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class USBDeviceMetadata:
    """One non-bus node in the recursive ``SPUSBDataType`` topology."""

    name: str
    vendor_id: str | None
    product_id: str | None
    serial_number: str | None
    manufacturer: str | None
    location_id: str | None
    speed: str | None
    bus_name: str | None
    host_controller: str | None
    path: tuple[str, ...]
    metadata: MetadataItems

    def to_dict(self) -> dict[str, object]:
        """Return this USB record as a JSON-compatible mapping."""
        return {
            "name": self.name,
            "vendor_id": self.vendor_id,
            "product_id": self.product_id,
            "serial_number": self.serial_number,
            "manufacturer": self.manufacturer,
            "location_id": self.location_id,
            "speed": self.speed,
            "bus_name": self.bus_name,
            "host_controller": self.host_controller,
            "path": list(self.path),
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True, slots=True)
class SystemProfilerMetadata:
    """Camera and USB records parsed from one or two profiler documents."""

    cameras: tuple[CameraMetadata, ...] = ()
    usb_devices: tuple[USBDeviceMetadata, ...] = ()
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        """Return the parsed metadata as a JSON-compatible mapping."""
        return {
            "cameras": [camera.to_dict() for camera in self.cameras],
            "usb_devices": [device.to_dict() for device in self.usb_devices],
            "warnings": list(self.warnings),
        }


def parse_system_profiler_json(
    payload: str | bytes | Mapping[str, object] | Sequence[object],
    usb_payload: (
        str | bytes | Mapping[str, object] | Sequence[object] | None
    ) = None,
) -> SystemProfilerMetadata:
    """Parse combined JSON, or separate camera and USB JSON documents.

    When ``usb_payload`` is supplied, the first document is treated as camera
    output and the second as USB output even if a caller has already removed
    the top-level ``SP*DataType`` keys.  Without it, only explicitly named
    sections are consumed so unrelated profiler records are not misclassified.
    Invalid or truncated JSON produces warnings and empty/partial results.
    """
    if usb_payload is not None:
        camera_document, camera_warnings = _load_document(payload)
        usb_document, usb_warnings = _load_document(usb_payload)
        cameras = (
            _parse_camera_document(camera_document, allow_unwrapped=True)
            if camera_document is not None
            else ()
        )
        usb_devices = (
            _parse_usb_document(usb_document, allow_unwrapped=True)
            if usb_document is not None
            else ()
        )
        return SystemProfilerMetadata(
            cameras=cameras,
            usb_devices=usb_devices,
            warnings=tuple(dict.fromkeys((*camera_warnings, *usb_warnings))),
        )

    document, warnings = _load_document(payload)
    if document is None:
        return SystemProfilerMetadata(warnings=warnings)

    camera_sections = _find_sections(document, _CAMERA_SECTION)
    usb_sections = _find_sections(document, _USB_SECTION)
    cameras = _parse_camera_sections(camera_sections)
    usb_devices = _parse_usb_sections(usb_sections)
    if not camera_sections and not usb_sections:
        warnings = (
            *warnings,
            "no SPCameraDataType or SPUSBDataType section found",
        )

    return SystemProfilerMetadata(
        cameras=cameras,
        usb_devices=usb_devices,
        warnings=tuple(dict.fromkeys(warnings)),
    )


def parse_camera_profiler_json(
    payload: str | bytes | Mapping[str, object] | Sequence[object],
) -> SystemProfilerMetadata:
    """Parse camera output, accepting either a full or unwrapped document."""
    document, warnings = _load_document(payload)
    if document is None:
        return SystemProfilerMetadata(warnings=warnings)
    cameras = _parse_camera_document(document, allow_unwrapped=True)
    return SystemProfilerMetadata(cameras=cameras, warnings=warnings)


def parse_usb_profiler_json(
    payload: str | bytes | Mapping[str, object] | Sequence[object],
) -> SystemProfilerMetadata:
    """Parse USB output, accepting either a full or unwrapped document."""
    document, warnings = _load_document(payload)
    if document is None:
        return SystemProfilerMetadata(warnings=warnings)
    usb_devices = _parse_usb_document(document, allow_unwrapped=True)
    return SystemProfilerMetadata(usb_devices=usb_devices, warnings=warnings)


def _load_document(
    payload: str | bytes | Mapping[str, object] | Sequence[object],
) -> tuple[object | None, tuple[str, ...]]:
    if isinstance(payload, Mapping) or (
        isinstance(payload, Sequence)
        and not isinstance(payload, (str, bytes, bytearray, memoryview))
    ):
        return payload, ()
    if isinstance(payload, bytes):
        try:
            text = payload.decode("utf-8-sig")
            decode_warning: tuple[str, ...] = ()
        except UnicodeDecodeError:
            text = payload.decode("utf-8-sig", errors="replace")
            decode_warning = ("system_profiler output contained invalid UTF-8",)
    elif isinstance(payload, str):
        text = payload.removeprefix("\ufeff")
        decode_warning = ()
    else:
        raise TypeError(
            "payload must be JSON text, bytes, a mapping, or a sequence"
        )

    if not text.strip():
        return None, (*decode_warning, "system_profiler output was empty")

    try:
        return _strict_json_loads(text), decode_warning
    except (json.JSONDecodeError, RecursionError, ValueError) as original_error:
        for candidate in _embedded_json_candidates(text):
            try:
                document = _strict_json_loads(candidate)
            except (json.JSONDecodeError, RecursionError, ValueError):
                continue
            else:
                return (
                    document,
                    (
                        *decode_warning,
                        "ignored non-JSON text surrounding system_profiler output",
                    ),
                )
        description = getattr(original_error, "msg", str(original_error))
        return (
            None,
            (*decode_warning, f"invalid system_profiler JSON: {description}"),
        )


def _strict_json_loads(text: str) -> object:
    def reject_constant(value: str) -> object:
        raise ValueError(f"non-standard JSON constant: {value}")

    return json.loads(text, parse_constant=reject_constant)


def _embedded_json_candidates(text: str) -> Iterator[str]:
    for match in re.finditer(r"[\[{]", text):
        start = match.start()
        closing = "}" if text[start] == "{" else "]"
        end = text.rfind(closing)
        if end > start:
            yield text[start : end + 1]


def _find_sections(document: object, wanted_key: str) -> tuple[object, ...]:
    found: list[object] = []
    stack: list[tuple[object, int]] = [(document, 0)]
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_DEPTH:
            continue
        if isinstance(node, Mapping):
            for key, value in reversed(tuple(node.items())):
                if isinstance(key, str) and _normalize_key(key) == wanted_key:
                    found.append(value)
                else:
                    stack.append((value, depth + 1))
        elif _is_sequence(node):
            for value in reversed(node):
                stack.append((value, depth + 1))
    return tuple(found)


def _parse_camera_document(
    document: object, *, allow_unwrapped: bool
) -> tuple[CameraMetadata, ...]:
    sections = _find_sections(document, _CAMERA_SECTION)
    if not sections and allow_unwrapped:
        sections = (document,)
    return _parse_camera_sections(sections)


def _parse_camera_sections(
    sections: tuple[object, ...],
) -> tuple[CameraMetadata, ...]:
    records: list[CameraMetadata] = []
    for section in sections:
        _walk_camera_tree(section, (), 0, records)
    return tuple(records)


def _walk_camera_tree(
    node: object,
    path: tuple[str, ...],
    depth: int,
    records: list[CameraMetadata],
) -> None:
    if depth > _MAX_DEPTH:
        return
    if _is_sequence(node):
        for child in node:
            _walk_camera_tree(child, path, depth + 1, records)
        return
    if not isinstance(node, Mapping):
        return

    name = _field_text(node, "_name", "name", "device_name")
    next_path = (*path, name) if name is not None else path
    normalized_keys = {
        _normalize_key(key) for key in node if isinstance(key, str)
    }
    has_camera_marker = any(
        key.startswith("spcamera_") for key in normalized_keys
    )
    has_camera_identity = bool(
        normalized_keys
        & {
            "connection_type",
            "location_id",
            "manufacturer",
            "model_id",
            "unique_id",
        }
    )
    complex_children = [
        value
        for value in node.values()
        if isinstance(value, Mapping) or _is_sequence(value)
    ]
    # Current versions expose camera-specific ``spcamera_*`` keys.  Retaining
    # named leaves as a fallback also handles older/nested output while still
    # excluding named grouping records that contain child devices.
    should_record = name is not None and (
        has_camera_marker
        or has_camera_identity
        or (depth <= 1 and not complex_children)
    )

    if should_record:
        records.append(
            CameraMetadata(
                name=name,
                model_id=_field_text(node, "spcamera_model_id", "model_id"),
                unique_id=_field_text(node, "spcamera_unique_id", "unique_id"),
                manufacturer=_field_text(
                    node, "spcamera_manufacturer", "manufacturer"
                ),
                location_id=_field_text(
                    node, "spcamera_location_id", "location_id", "location"
                ),
                connection_type=_field_text(
                    node, "spcamera_connection_type", "connection_type"
                ),
                path=next_path,
                metadata=_scalar_metadata(node),
            )
        )

    for child in complex_children:
        _walk_camera_tree(child, next_path, depth + 1, records)


def _parse_usb_document(
    document: object, *, allow_unwrapped: bool
) -> tuple[USBDeviceMetadata, ...]:
    sections = _find_sections(document, _USB_SECTION)
    if not sections and allow_unwrapped:
        sections = (document,)
    return _parse_usb_sections(sections)


def _parse_usb_sections(
    sections: tuple[object, ...],
) -> tuple[USBDeviceMetadata, ...]:
    records: list[USBDeviceMetadata] = []
    for section in sections:
        _walk_usb_tree(
            section,
            path=(),
            depth=0,
            bus_name=None,
            host_controller=None,
            records=records,
        )
    return tuple(records)


def _walk_usb_tree(
    node: object,
    *,
    path: tuple[str, ...],
    depth: int,
    bus_name: str | None,
    host_controller: str | None,
    records: list[USBDeviceMetadata],
) -> None:
    if depth > _MAX_DEPTH:
        return
    if _is_sequence(node):
        for child in node:
            _walk_usb_tree(
                child,
                path=path,
                depth=depth + 1,
                bus_name=bus_name,
                host_controller=host_controller,
                records=records,
            )
        return
    if not isinstance(node, Mapping):
        return

    name = _field_text(node, "_name", "name", "device_name")
    controller = _field_text(
        node, "host_controller", "host_controller_driver", "controller"
    )
    vendor_raw = _field_text(node, "vendor_id")
    product_raw = _field_text(node, "product_id")
    serial_number = _field_text(node, "serial_num", "serial_number")
    location_id = _field_text(node, "location_id")
    complex_children = [
        value
        for value in node.values()
        if isinstance(value, Mapping) or _is_sequence(value)
    ]
    is_bus = name is not None and (
        controller is not None
        or (
            depth <= 1
            and bool(complex_children)
            and vendor_raw is None
            and product_raw is None
            and serial_number is None
            and location_id is None
        )
    )

    current_bus = name if is_bus else bus_name
    current_controller = controller or host_controller
    next_path = (*path, name) if name is not None else path

    if name is not None and not is_bus:
        records.append(
            USBDeviceMetadata(
                name=name,
                vendor_id=_normalize_hex_identifier(vendor_raw),
                product_id=_normalize_hex_identifier(product_raw),
                serial_number=serial_number,
                manufacturer=_field_text(node, "manufacturer", "vendor_name"),
                location_id=location_id,
                speed=_field_text(node, "device_speed", "speed"),
                bus_name=current_bus,
                host_controller=current_controller,
                path=next_path,
                metadata=_scalar_metadata(node),
            )
        )

    for child in complex_children:
        _walk_usb_tree(
            child,
            path=next_path,
            depth=depth + 1,
            bus_name=current_bus,
            host_controller=current_controller,
            records=records,
        )


def _field_text(record: Mapping[object, object], *aliases: str) -> str | None:
    wanted = {_normalize_key(alias) for alias in aliases}
    for key, value in record.items():
        if not isinstance(key, str) or _normalize_key(key) not in wanted:
            continue
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, (str, int, float)):
            if isinstance(value, float) and not math.isfinite(value):
                return None
            text = str(value).strip()
            return text or None
    return None


def _scalar_metadata(record: Mapping[object, object]) -> MetadataItems:
    values: list[tuple[str, ProfilerScalar]] = []
    for key, value in record.items():
        if not isinstance(key, str) or not _is_scalar(value):
            continue
        if isinstance(value, float) and not math.isfinite(value):
            continue
        values.append((key, value))
    return tuple(sorted(values))


def _normalize_hex_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    match = _HEX_IDENTIFIER.search(value)
    return match.group(0).casefold() if match is not None else value


def _normalize_key(key: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", key.casefold()).strip("_")


def _is_sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray, memoryview)
    )


def _is_scalar(value: object) -> bool:
    return value is None or isinstance(value, (bool, int, float, str))


# Concise aliases for platform discovery code.
parse_camera_metadata = parse_camera_profiler_json
parse_usb_metadata = parse_usb_profiler_json


__all__ = [
    "CameraMetadata",
    "SystemProfilerMetadata",
    "USBDeviceMetadata",
    "parse_camera_metadata",
    "parse_camera_profiler_json",
    "parse_system_profiler_json",
    "parse_usb_metadata",
    "parse_usb_profiler_json",
]
