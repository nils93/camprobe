"""Shared device-domain models and backend selection."""

from __future__ import annotations

import platform
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Protocol

from camprobe.errors import DeviceError
from camprobe.models import Evidence, JsonMixin, JsonValue


@dataclass(frozen=True, slots=True)
class DeviceRecord(JsonMixin):
    """One physical camera, possibly exposing several capture nodes."""

    identifier: str
    name: str
    backend: str
    nodes: tuple[str, ...]
    physical_id: Evidence[str]
    metadata: Mapping[str, JsonValue] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ProbeResult(JsonMixin):
    """Read-only device details with explicit support semantics."""

    device: DeviceRecord
    metadata: Evidence[Mapping[str, JsonValue]]
    capabilities: Evidence[tuple[Mapping[str, JsonValue], ...]]
    controls: Evidence[tuple[Mapping[str, JsonValue], ...]]
    usb: Evidence[Mapping[str, JsonValue]]
    warnings: tuple[str, ...] = ()


class DeviceBackend(Protocol):
    """Interface implemented by platform-specific camera backends."""

    name: str

    def list_devices(self) -> tuple[DeviceRecord, ...]:
        """Return the capture devices visible to this backend."""
        ...

    def probe(self, identifier: str) -> ProbeResult:
        """Inspect one capture device without changing its configuration."""
        ...


def get_backend(system: str | None = None) -> DeviceBackend:
    """Select the native backend for Linux or macOS."""
    active_system = system or platform.system()
    if active_system == "Linux":
        # Local import avoids a cycle: LinuxBackend imports these base types.
        from camprobe.devices.linux import LinuxBackend  # noqa: PLC0415

        return LinuxBackend()
    if active_system == "Darwin":
        # Local import avoids a cycle: MacOSBackend imports these base types.
        from camprobe.devices.macos import MacOSBackend  # noqa: PLC0415

        return MacOSBackend()
    raise DeviceError(
        f"camprobe does not support {active_system!r}; use Linux or macOS"
    )
