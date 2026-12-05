"""Linux discovery and read-only V4L2/sysfs introspection."""

from __future__ import annotations

import re
from pathlib import Path

from camprobe.devices.base import DeviceRecord, ProbeResult
from camprobe.errors import DependencyError, DeviceError
from camprobe.models import Evidence, JsonValue, to_json_value
from camprobe.parsers.v4l2 import (
    V4L2DeviceGroup,
    parse_list_ctrls_menus,
    parse_list_devices,
    parse_list_formats_ext,
    parse_querycap,
)
from camprobe.runner import CommandRunner, SubprocessRunner

_DEVICE_SELECTOR = re.compile(
    r"^/dev/(?:video\d+|v4l/(?:by-id|by-path)/[^/]+)$"
)


class LinuxBackend:
    """Discover V4L2 cameras, grouping nodes from one listed device."""

    name = "video4linux2"

    def __init__(
        self,
        runner: CommandRunner | None = None,
        *,
        dev_root: Path = Path("/dev"),
        sys_class_root: Path = Path("/sys/class/video4linux"),
    ) -> None:
        self._runner = runner or SubprocessRunner()
        self._dev_root = dev_root
        self._sys_class_root = sys_class_root

    def list_devices(self) -> tuple[DeviceRecord, ...]:
        """Return grouped V4L2 capture devices visible to the backend."""
        try:
            result = self._runner.run(
                ["v4l2-ctl", "--list-devices"], timeout=10.0
            )
        except DependencyError:
            return self._fallback_devices(
                "v4l2-ctl is missing; install v4l-utils for grouping and metadata"
            )
        if not result.ok:
            detail = _last_diagnostic(result.stderr)
            raise DeviceError(f"v4l2-ctl could not list devices: {detail}")

        records: list[DeviceRecord] = []
        for group in parse_list_devices(result.stdout + result.stderr):
            record = self._group_to_record(group)
            if record is not None:
                records.append(record)
        return tuple(records)

    def probe(self, identifier: str) -> ProbeResult:
        """Inspect one V4L2 camera without changing its controls."""
        _validate_device_selector(identifier)
        record = self._find_or_create_record(identifier)
        node = _primary_node(record, identifier)
        try:
            all_result = self._runner.run(
                ["v4l2-ctl", "--device", node, "--all"], timeout=10.0
            )
        except DependencyError as exc:
            reason = str(exc)
            failed = Evidence.failed(reason, source="v4l2-ctl")
            return ProbeResult(
                device=record,
                metadata=failed,
                capabilities=failed,
                controls=failed,
                usb=_usb_evidence(node, self._sys_class_root),
                warnings=("Install v4l-utils to inspect V4L2 devices.",),
            )

        if not all_result.ok:
            reason = _actionable_device_error(all_result.stderr)
            failed = Evidence.failed(reason, source="v4l2-ctl --all")
            return ProbeResult(
                device=record,
                metadata=failed,
                capabilities=failed,
                controls=failed,
                usb=_usb_evidence(node, self._sys_class_root),
                warnings=(),
            )

        metadata = parse_querycap(all_result.stdout + all_result.stderr)
        metadata_value = to_json_value(metadata.to_dict())
        assert isinstance(metadata_value, dict)
        metadata_evidence = Evidence.supported(
            metadata_value, source="VIDIOC_QUERYCAP via v4l2-ctl"
        )
        warnings: list[str] = []
        if not metadata.is_video_capture_node:
            warnings.append(
                f"{node} is classified as {metadata.node_kind}, not a video capture node"
            )

        formats_result = self._runner.run(
            ["v4l2-ctl", "--device", node, "--list-formats-ext"], timeout=15.0
        )
        if formats_result.ok:
            listing = parse_list_formats_ext(
                formats_result.stdout + formats_result.stderr
            )
            capabilities_value = tuple(
                {
                    **pixel_format.to_dict(),
                    "buffer_type": listing.buffer_type,
                    "source": "VIDIOC_ENUM_FMT/FRAMESIZES/FRAMEINTERVALS via v4l2-ctl",
                }
                for pixel_format in listing.formats
            )
            capabilities = (
                Evidence.supported(
                    capabilities_value, source="v4l2-ctl --list-formats-ext"
                )
                if capabilities_value
                else Evidence.unknown(
                    "device returned no parseable formats",
                    source="v4l2-ctl --list-formats-ext",
                )
            )
        else:
            capabilities = Evidence.failed(
                _actionable_device_error(formats_result.stderr),
                source="v4l2-ctl --list-formats-ext",
            )

        controls_result = self._runner.run(
            ["v4l2-ctl", "--device", node, "--list-ctrls-menus"], timeout=10.0
        )
        if controls_result.ok:
            parsed_controls = tuple(
                control.to_dict()
                for control in parse_list_ctrls_menus(
                    controls_result.stdout + controls_result.stderr
                )
            )
            controls = Evidence.supported(
                parsed_controls,
                source="VIDIOC_QUERYCTRL/QUERYMENU via v4l2-ctl",
            )
        else:
            controls = Evidence.failed(
                _actionable_device_error(controls_result.stderr),
                source="v4l2-ctl --list-ctrls-menus",
            )

        return ProbeResult(
            device=record,
            metadata=metadata_evidence,
            capabilities=capabilities,
            controls=controls,
            usb=_usb_evidence(node, self._sys_class_root),
            warnings=tuple(warnings),
        )

    def _group_to_record(self, group: V4L2DeviceGroup) -> DeviceRecord | None:
        capture_nodes: list[str] = []
        unknown_nodes: list[str] = []
        node_metadata: dict[str, JsonValue] = {}
        for node in group.video_nodes:
            result = self._runner.run(
                ["v4l2-ctl", "--device", node, "--all"], timeout=5.0
            )
            if not result.ok:
                unknown_nodes.append(node)
                continue
            metadata = parse_querycap(result.stdout + result.stderr)
            node_metadata[node] = to_json_value(metadata.to_dict())
            if metadata.is_video_capture_node:
                capture_nodes.append(node)

        # Keep unclassifiable nodes visible, but never include nodes positively
        # identified as metadata-only capture interfaces.
        eligible = tuple(capture_nodes or unknown_nodes)
        if not eligible:
            return None
        primary = eligible[0]
        stable = _stable_device_symlink(primary, self._dev_root)
        sysfs = _read_sysfs_metadata(primary, self._sys_class_root)
        physical_value = (
            _string_value(sysfs, "serial_number")
            or group.bus_info
            or (stable.name if stable is not None else None)
        )
        physical_id = (
            Evidence.supported(physical_value, source="sysfs/v4l2")
            if physical_value
            else Evidence.unknown(
                "camera exposes no serial, bus_info, or stable by-id link",
                source="sysfs/v4l2",
            )
        )
        warnings: list[str] = []
        if stable is None:
            warnings.append(
                "/dev/videoN indices are not stable across reconnects"
            )
        if unknown_nodes and not capture_nodes:
            warnings.append("node capture capability could not be verified")
        return DeviceRecord(
            identifier=str(stable) if stable else primary,
            name=group.name,
            backend=self.name,
            nodes=eligible,
            physical_id=physical_id,
            metadata={
                "bus_info": group.bus_info,
                "all_listed_nodes": list(group.nodes),
                "capture_nodes": list(capture_nodes),
                "unclassified_nodes": list(unknown_nodes),
                "node_querycap": node_metadata,
                "sysfs": sysfs,
            },
            warnings=tuple(warnings),
        )

    def _fallback_devices(self, warning: str) -> tuple[DeviceRecord, ...]:
        video_nodes = sorted(self._dev_root.glob("video[0-9]*"))
        return tuple(
            DeviceRecord(
                identifier=str(node),
                name=node.name,
                backend=self.name,
                nodes=(str(node),),
                physical_id=Evidence.unknown(warning, source="/dev scan"),
                metadata={
                    "sysfs": _read_sysfs_metadata(
                        str(node), self._sys_class_root
                    )
                },
                warnings=(warning, "capture capability is unverified"),
            )
            for node in video_nodes
        )

    def _find_or_create_record(self, identifier: str) -> DeviceRecord:
        try:
            records = self.list_devices()
        except DeviceError:
            records = ()
        resolved = _safe_resolve(Path(identifier))
        for record in records:
            selectors = (record.identifier, *record.nodes)
            if any(
                _safe_resolve(Path(value)) == resolved for value in selectors
            ):
                return record
        sysfs = _read_sysfs_metadata(identifier, self._sys_class_root)
        return DeviceRecord(
            identifier=identifier,
            name=Path(identifier).name,
            backend=self.name,
            nodes=(identifier,),
            physical_id=Evidence.unknown(
                "device was not present in v4l2-ctl grouping",
                source="direct selector",
            ),
            metadata={"sysfs": sysfs},
            warnings=("physical device grouping is unknown",),
        )


def _primary_node(record: DeviceRecord, requested: str) -> str:
    requested_resolved = _safe_resolve(Path(requested))
    for node in record.nodes:
        if _safe_resolve(Path(node)) == requested_resolved:
            return node
    return record.nodes[0]


def _validate_device_selector(identifier: str) -> None:
    if not _DEVICE_SELECTOR.fullmatch(identifier):
        raise DeviceError(
            "Expected /dev/videoN or an absolute /dev/v4l/by-id|by-path selector"
        )


def _stable_device_symlink(node: str, dev_root: Path) -> Path | None:
    target = _safe_resolve(Path(node))
    for relative in (Path("v4l/by-id"), Path("v4l/by-path")):
        directory = dev_root / relative
        try:
            candidates = sorted(directory.iterdir())
        except OSError:
            continue
        for candidate in candidates:
            if _safe_resolve(candidate) == target:
                return candidate
    return None


def _read_sysfs_metadata(
    node: str, sys_class_root: Path
) -> dict[str, JsonValue]:
    node_name = _safe_resolve(Path(node)).name
    device_link = sys_class_root / node_name / "device"
    try:
        device_path = device_link.resolve(strict=True)
    except OSError:
        return {}

    metadata: dict[str, JsonValue] = {
        "device_path": str(device_path),
        "driver": _symlink_name(device_path / "driver"),
    }
    usb_parent: Path | None = None
    for parent in (device_path, *device_path.parents):
        if (parent / "idVendor").is_file() and (parent / "idProduct").is_file():
            usb_parent = parent
            break
        if parent == Path("/sys"):
            break
    if usb_parent is None:
        metadata["transport"] = "unknown_or_non_usb"
        return metadata

    fields = {
        "vendor_id": "idVendor",
        "product_id": "idProduct",
        "serial_number": "serial",
        "manufacturer": "manufacturer",
        "product": "product",
        "usb_speed_mbit_s": "speed",
        "usb_bus_number": "busnum",
        "usb_device_number": "devnum",
        "usb_device_path": "devpath",
        "usb_version": "version",
    }
    metadata["transport"] = "usb"
    metadata["usb_sysfs_path"] = str(usb_parent)
    for report_key, filename in fields.items():
        value = _read_text(usb_parent / filename)
        if value is not None:
            metadata[report_key] = value

    parts = usb_parent.parts
    root_hub = next(
        (part for part in parts if re.fullmatch(r"usb\d+", part)), None
    )
    topology = next(
        (
            part
            for part in reversed(parts)
            if re.fullmatch(r"\d+-\d+(?:\.\d+)*", part)
        ),
        None,
    )
    pci = next(
        (
            part
            for part in reversed(parts)
            if re.fullmatch(
                r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", part
            )
        ),
        None,
    )
    if root_hub:
        metadata["usb_root_hub"] = root_hub
    if topology:
        metadata["usb_topology_path"] = topology
    if pci:
        metadata["host_controller_pci"] = pci
    return metadata


def _usb_evidence(
    node: str, sys_class_root: Path
) -> Evidence[dict[str, JsonValue]]:
    metadata = _read_sysfs_metadata(node, sys_class_root)
    if metadata.get("transport") == "usb":
        return Evidence.supported(metadata, source="Linux sysfs")
    return Evidence.unknown(
        "no USB parent could be associated with this video node",
        source="Linux sysfs",
    )


def _read_text(path: Path) -> str | None:
    try:
        value = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    return value or None


def _symlink_name(path: Path) -> str | None:
    try:
        return path.resolve(strict=True).name
    except OSError:
        return None


def _safe_resolve(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return path


def _string_value(mapping: dict[str, JsonValue], key: str) -> str | None:
    value = mapping.get(key)
    return value if isinstance(value, str) and value else None


def _last_diagnostic(stderr: str) -> str:
    lines = [line.strip() for line in stderr.splitlines() if line.strip()]
    return lines[-1] if lines else "no diagnostic output"


def _actionable_device_error(stderr: str) -> str:
    lowered = stderr.lower()
    if "permission denied" in lowered:
        return "permission denied; check device permissions or video-group membership"
    if "device or resource busy" in lowered or "busy" in lowered:
        return "device is busy; close applications using the camera"
    if "no such file" in lowered or "cannot open device" in lowered:
        return "device is unavailable or was disconnected"
    return _last_diagnostic(stderr)
