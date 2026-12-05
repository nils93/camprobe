"""macOS discovery through FFmpeg AVFoundation and system_profiler."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping

from camprobe.capture.parsing import parse_negotiated_video
from camprobe.devices.base import DeviceRecord, ProbeResult
from camprobe.errors import DependencyError, DeviceError
from camprobe.models import Evidence, JsonValue, to_json_value
from camprobe.parsers.avfoundation import (
    AVFoundationModeRange,
    DeviceListingStatus,
    parse_avfoundation_capabilities,
    parse_avfoundation_devices,
)
from camprobe.parsers.system_profiler import (
    CameraMetadata,
    SystemProfilerMetadata,
    USBDeviceMetadata,
    parse_system_profiler_json,
)
from camprobe.runner import CommandRunner, SubprocessRunner

_PROBE_PIXEL_FORMAT = "yuv420p"


class MacOSBackend:
    """Expose only facts that FFmpeg/AVFoundation can establish reliably."""

    name = "avfoundation"

    def __init__(self, runner: CommandRunner | None = None) -> None:
        self._runner = runner or SubprocessRunner()

    def list_devices(self) -> tuple[DeviceRecord, ...]:
        """Return AVFoundation video devices enriched with profiler metadata."""
        result = self._runner.run(
            [
                "ffmpeg",
                "-hide_banner",
                "-nostdin",
                "-f",
                "avfoundation",
                "-list_devices",
                "true",
                "-i",
                "",
            ],
            timeout=15.0,
        )
        listing = parse_avfoundation_devices(result.stderr + result.stdout)
        if listing.status is DeviceListingStatus.PERMISSION_DENIED:
            raise DeviceError(
                "macOS denied camera discovery; allow camera access for this terminal/application"
            )
        if listing.status in {
            DeviceListingStatus.EMPTY_OUTPUT,
            DeviceListingStatus.UNRECOGNIZED,
        }:
            raise DeviceError(
                "FFmpeg did not return a recognizable AVFoundation device list; "
                "verify that this FFmpeg build includes avfoundation"
            )

        profiler = self._profiler_metadata()
        name_counts = Counter(item.name.casefold() for item in listing.devices)
        records: list[DeviceRecord] = []
        for item in listing.devices:
            camera = _match_camera(profiler, item.name)
            usb = _match_usb(profiler, item.name, camera)
            unique_id = camera.unique_id if camera else None
            physical_id = (
                Evidence.supported(
                    unique_id, source="system_profiler/AVFoundation"
                )
                if unique_id
                else Evidence.unknown(
                    "no unique identifier could be matched to the FFmpeg device index",
                    source="FFmpeg + system_profiler",
                )
            )
            name_is_unambiguous = (
                name_counts[item.name.casefold()] == 1 and ":" not in item.name
            )
            capture_selector = (
                item.name if name_is_unambiguous else str(item.index)
            )
            metadata: dict[str, JsonValue] = {
                "avfoundation_index": item.index,
                "selector": item.selector,
                "capture_selector": capture_selector,
                "capture_selector_kind": (
                    "name" if name_is_unambiguous else "numeric_index"
                ),
                "camera_profiler": to_json_value(camera.to_dict())
                if camera
                else None,
                "usb_profiler": to_json_value(usb.to_dict()) if usb else None,
            }
            warnings = [
                "AVFoundation numeric indices may change after reconnect or reboot",
                (
                    "AVFoundation delivered pixel formats do not identify the camera USB "
                    "transport codec"
                ),
            ]
            if not name_is_unambiguous:
                warnings.append(
                    "AVFoundation device name is duplicated or contains a "
                    "selector separator; capture must use its numeric index"
                )
            warnings.extend(profiler.warnings)
            records.append(
                DeviceRecord(
                    identifier=str(item.index),
                    name=item.name,
                    backend=self.name,
                    nodes=(str(item.index),),
                    physical_id=physical_id,
                    metadata=metadata,
                    warnings=tuple(dict.fromkeys(warnings)),
                )
            )
        return tuple(records)

    def probe(self, identifier: str) -> ProbeResult:
        """Inspect one AVFoundation camera without changing its controls."""
        record = self._find_record(identifier)
        capture_selector = record.metadata.get("capture_selector")
        selector = (
            capture_selector
            if isinstance(capture_selector, str)
            else record.identifier
        )
        command = _mode_probe_command(selector, _PROBE_PIXEL_FORMAT)
        result = self._runner.run(command, timeout=20.0)
        diagnostic = result.stderr + result.stdout
        parsed = parse_avfoundation_capabilities(diagnostic)
        pixel_formats = parsed.pixel_formats
        pixel_format_source = "FFmpeg AVFoundation supported-formats diagnostic"
        pixel_format_reason: str | None = None
        pixel_format_warnings: tuple[str, ...] = ()
        if parsed.mode_ranges and not pixel_formats:
            verification_mode = min(
                parsed.mode_ranges,
                key=lambda mode: (
                    mode.width * mode.height,
                    mode.maximum_fps,
                    mode.width,
                    mode.height,
                ),
            )
            (
                pixel_formats,
                pixel_format_source,
                pixel_format_reason,
                pixel_format_warnings,
            ) = self._verify_pixel_formats(
                selector,
                width=verification_mode.width,
                height=verification_mode.height,
                fps=verification_mode.maximum_fps,
            )
        if parsed.mode_ranges:
            capabilities_value = tuple(
                _mode_capability(
                    mode,
                    pixel_formats=pixel_formats,
                    pixel_format_source=pixel_format_source,
                    pixel_format_reason=pixel_format_reason,
                    combination_validity=(
                        "independent resolution/FPS and delivered-pixel-format "
                        "evidence; combination requires empirical capture"
                    ),
                    source="FFmpeg AVFoundation supported-modes diagnostic",
                )
                for mode in parsed.mode_ranges
            )
            capabilities = Evidence.supported(
                capabilities_value,
                source=(
                    "independent FFmpeg AVFoundation mode and delivered-format "
                    "diagnostics"
                ),
            )
        elif _permission_denied(diagnostic):
            capabilities = Evidence.failed(
                "macOS denied camera access; grant camera permission and retry",
                source="FFmpeg AVFoundation",
            )
        elif _device_busy(diagnostic):
            capabilities = Evidence.failed(
                "camera is busy in another application",
                source="FFmpeg AVFoundation",
            )
        else:
            capabilities = Evidence.unknown(
                "FFmpeg AVFoundation exposes no complete machine-readable format enumeration",
                source="FFmpeg AVFoundation",
            )

        camera_metadata = record.metadata.get("camera_profiler")
        metadata = (
            Evidence.supported(
                camera_metadata,
                source="system_profiler SPCameraDataType -json",
            )
            if isinstance(camera_metadata, Mapping)
            else Evidence.unknown(
                "system_profiler camera record could not be matched by name",
                source="system_profiler",
            )
        )
        usb_metadata = record.metadata.get("usb_profiler")
        usb = (
            Evidence.supported(
                usb_metadata,
                source="system_profiler SPUSBDataType -json",
            )
            if isinstance(usb_metadata, Mapping)
            else Evidence.unknown(
                "camera could not be associated reliably with a USB topology node",
                source="system_profiler",
            )
        )
        warnings = (
            *record.warnings,
            *parsed.warnings,
            *pixel_format_warnings,
            "Capability probing briefly opens the camera but never changes camera controls.",
        )
        return ProbeResult(
            device=record,
            metadata=metadata,
            capabilities=capabilities,
            controls=Evidence.unsupported(
                "FFmpeg AVFoundation does not expose a portable read-only camera-control API",
                source="FFmpeg AVFoundation",
            ),
            usb=usb,
            warnings=tuple(dict.fromkeys(warnings)),
        )

    def _verify_pixel_formats(
        self,
        selector: str,
        *,
        width: int,
        height: int,
        fps: float,
    ) -> tuple[tuple[str, ...], str, str | None, tuple[str, ...]]:
        """Verify the probe format at one advertised mode.

        FFmpeg checks video size and frame rate before pixel-format support.
        The deliberately invalid mode probe can therefore return the mode list
        without reaching its pixel-format check. A one-frame capture at an
        advertised mode identifies the negotiated input format or makes FFmpeg
        print the device's fallback pixel-format list.
        """
        command = [
            "ffmpeg",
            "-hide_banner",
            "-nostdin",
            "-loglevel",
            "info",
            "-f",
            "avfoundation",
            "-drop_late_frames",
            "0",
            "-pixel_format",
            _PROBE_PIXEL_FORMAT,
            "-video_size",
            f"{width}x{height}",
            "-framerate",
            f"{fps:.9g}",
            "-i",
            f"{selector}:none",
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-c:v",
            "copy",
            "-frames:v",
            "1",
            "-f",
            "null",
            "-",
        ]
        try:
            result = self._runner.run(command, timeout=20.0)
        except DependencyError as exc:
            reason = (
                "one-frame pixel-format verification could not complete: "
                f"{exc}"
            )
            return (
                (),
                "FFmpeg AVFoundation one-frame verification",
                reason,
                (reason,),
            )
        diagnostic = result.stderr + result.stdout
        parsed = parse_avfoundation_capabilities(diagnostic)
        if parsed.pixel_formats:
            return (
                parsed.pixel_formats,
                "FFmpeg AVFoundation one-frame fallback-formats diagnostic",
                None,
                parsed.warnings,
            )
        negotiated = parse_negotiated_video(diagnostic)
        if (
            result.ok
            and negotiated is not None
            and negotiated.width == width
            and negotiated.height == height
            and negotiated.pixel_format
        ):
            return (
                (negotiated.pixel_format,),
                "negotiated one-frame FFmpeg AVFoundation input stream",
                None,
                parsed.warnings,
            )
        if _permission_denied(diagnostic):
            reason = "macOS denied the one-frame pixel-format verification"
        elif _device_busy(diagnostic):
            reason = "camera became busy during pixel-format verification"
        elif _pixel_format_rejected(diagnostic, _PROBE_PIXEL_FORMAT):
            reason = (
                f"FFmpeg rejected {_PROBE_PIXEL_FORMAT} and returned no "
                "parseable fallback pixel-format list"
            )
        else:
            reason = (
                "FFmpeg returned no pixel-format list and the one-frame "
                f"{_PROBE_PIXEL_FORMAT} verification failed"
            )
        return (
            (),
            "FFmpeg AVFoundation one-frame verification",
            reason,
            (*parsed.warnings, reason),
        )

    def _find_record(self, identifier: str) -> DeviceRecord:
        records = self.list_devices()
        matches = [
            record
            for record in records
            if record.identifier == identifier or record.name == identifier
        ]
        if not matches:
            raise DeviceError(f"AVFoundation camera not found: {identifier!r}")
        if len(matches) > 1:
            raise DeviceError(
                f"Camera name {identifier!r} is ambiguous; use its numeric AVFoundation index"
            )
        return matches[0]

    def _profiler_metadata(self) -> SystemProfilerMetadata:
        camera_result = self._runner.run(
            ["system_profiler", "SPCameraDataType", "-json"], timeout=20.0
        )
        usb_result = self._runner.run(
            ["system_profiler", "SPUSBDataType", "-json"], timeout=30.0
        )
        return parse_system_profiler_json(
            camera_result.stdout if camera_result.ok else "",
            usb_result.stdout if usb_result.ok else "",
        )


def _match_camera(
    profiler: SystemProfilerMetadata, name: str
) -> CameraMetadata | None:
    exact = [
        item
        for item in profiler.cameras
        if item.name.casefold() == name.casefold()
    ]
    return exact[0] if len(exact) == 1 else None


def _match_usb(
    profiler: SystemProfilerMetadata,
    name: str,
    camera: CameraMetadata | None,
) -> USBDeviceMetadata | None:
    candidates = [
        item
        for item in profiler.usb_devices
        if item.name.casefold() == name.casefold()
    ]
    if camera and camera.location_id:
        location_matches = [
            item
            for item in candidates
            if item.location_id == camera.location_id
        ]
        if len(location_matches) == 1:
            return location_matches[0]
    return candidates[0] if len(candidates) == 1 else None


def _mode_probe_command(selector: str, pixel_format: str) -> list[str]:
    """Build an invalid-mode query that makes AVFoundation list modes."""
    input_selector = (
        selector if selector.endswith(":none") else f"{selector}:none"
    )
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "repeat+info",
        "-f",
        "avfoundation",
        "-drop_late_frames",
        "0",
        "-pixel_format",
        pixel_format,
        "-video_size",
        "1x1",
        "-framerate",
        "1",
        "-i",
        input_selector,
        "-t",
        "0.01",
        "-f",
        "null",
        "-",
    ]


def _mode_capability(
    mode: AVFoundationModeRange,
    *,
    pixel_formats: tuple[str, ...],
    pixel_format_source: str,
    pixel_format_reason: str | None,
    combination_validity: str,
    source: str,
) -> dict[str, JsonValue]:
    """Build one reportable AVFoundation mode record."""
    return {
        "width": mode.width,
        "height": mode.height,
        "frame_rate": {
            "kind": "discrete" if mode.is_discrete else "range",
            "minimum_fps": mode.minimum_fps,
            "maximum_fps": mode.maximum_fps,
        },
        "transport_format": {
            "status": "UNKNOWN",
            "reason": (
                "FFmpeg AVFoundation diagnostics omit native transport subtype"
            ),
        },
        "delivered_pixel_formats": {
            "status": "SUPPORTED" if pixel_formats else "UNKNOWN",
            "value": list(pixel_formats) if pixel_formats else None,
            "reason": pixel_format_reason,
            "source": pixel_format_source,
        },
        "combination_validity": combination_validity,
        "pixel_format_mode_association": {
            "status": "UNKNOWN",
            "reason": (
                "FFmpeg AVFoundation exposes native resolution/FPS modes and "
                "delivered CV pixel formats independently"
            ),
        },
        "source": source,
    }


def _permission_denied(text: str) -> bool:
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "permission denied",
            "not authorized",
            "not authorised",
            "authorization denied",
            "authorisation denied",
            "access denied",
            "camera access was denied",
        )
    )


def _device_busy(text: str) -> bool:
    lowered = text.lower()
    return any(
        marker in lowered
        for marker in (
            "device is busy",
            "device or resource busy",
            "already in use",
        )
    )


def _pixel_format_rejected(text: str, pixel_format: str) -> bool:
    lowered = text.casefold()
    return (
        "selected pixel format" in lowered
        and pixel_format.casefold() in lowered
        and "not supported" in lowered
    )
