"""Application-specific exceptions."""


class CamprobeError(Exception):
    """Base class for actionable camprobe failures."""


class DependencyError(CamprobeError):
    """A required external program is unavailable or unusable."""


class DeviceError(CamprobeError):
    """A capture device cannot be discovered or inspected."""


class CapabilityError(CamprobeError):
    """Device capabilities cannot be enumerated."""


class CaptureError(CamprobeError):
    """A requested capture failed or produced invalid telemetry."""


class ReportError(CamprobeError):
    """A report cannot be read or written safely."""
