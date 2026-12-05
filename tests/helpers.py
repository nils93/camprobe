"""Small deterministic capture fakes shared by orchestration tests."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from camprobe.capture.ffmpeg import CaptureTelemetry, ResourceUsage
from camprobe.capture.parsing import NegotiatedVideo
from camprobe.models import CaptureRequest, PacketSample, Rational


class _DefaultNegotiated:
    pass


_DEFAULT_NEGOTIATED = _DefaultNegotiated()


def make_request(
    *,
    device: str = "/dev/video0",
    width: int = 640,
    height: int = 480,
    fps: Rational | None = None,
    pixel_format: str = "MJPG",
    duration_seconds: float = 2.0,
) -> CaptureRequest:
    return CaptureRequest(
        device=device,
        width=width,
        height=height,
        fps=fps or Rational(10),
        pixel_format=pixel_format,
        duration_seconds=duration_seconds,
    )


def make_packets(
    timestamps: Iterable[float],
    *,
    size_bytes: int = 1_000,
    host_start_ns: int = 1_000_000_000,
    host_step_ns: int = 100_000_000,
) -> tuple[PacketSample, ...]:
    return tuple(
        PacketSample(
            pts_seconds=timestamp,
            size_bytes=size_bytes,
            keyframe=index == 0,
            host_observed_ns=host_start_ns + index * host_step_ns,
        )
        for index, timestamp in enumerate(timestamps)
    )


def matching_negotiated(request: CaptureRequest) -> NegotiatedVideo:
    normalized_format = request.pixel_format.strip().upper()
    if normalized_format in {"JPEG", "MJPG", "MJPEG"}:
        codec = "mjpeg"
        decoded_pixel_format = "yuvj422p"
    elif normalized_format in {"YUY2", "YUYV"}:
        codec = "rawvideo"
        decoded_pixel_format = "yuyv422"
    else:
        codec = "rawvideo"
        decoded_pixel_format = request.pixel_format.strip().lower()
    return NegotiatedVideo(
        codec=codec,
        pixel_format=decoded_pixel_format,
        width=request.width,
        height=request.height,
        reported_fps=request.fps.as_float(),
        raw_line=(
            f"Stream #0:0: Video: {codec}, {decoded_pixel_format}, "
            f"{request.width}x{request.height}, {request.fps.as_float():g} fps"
        ),
    )


def make_telemetry(
    *,
    request: CaptureRequest,
    packets: Iterable[PacketSample] = (),
    negotiated: (
        NegotiatedVideo | _DefaultNegotiated | None
    ) = _DEFAULT_NEGOTIATED,
    backend: str = "video4linux2",
    byte_rate_semantics: str = "fake_demuxed_packet_payload",
    returncode: int = 0,
    wall_timeout: bool = False,
    error_code: str | None = None,
    stderr_tail: tuple[str, ...] = (),
    process_started_ns: int = 500_000_000,
    process_ended_ns: int = 4_500_000_000,
) -> CaptureTelemetry:
    packet_tuple = tuple(packets)
    selected_negotiated = (
        matching_negotiated(request)
        if isinstance(negotiated, _DefaultNegotiated)
        else negotiated
    )
    return CaptureTelemetry(
        packets=packet_tuple,
        negotiated=selected_negotiated,
        backend=backend,
        byte_rate_semantics=byte_rate_semantics,
        command=("ffmpeg", "<fake>"),
        process_started_ns=process_started_ns,
        process_ended_ns=process_ended_ns,
        first_packet_observed_ns=(
            packet_tuple[0].host_observed_ns if packet_tuple else None
        ),
        returncode=returncode,
        wall_timeout=wall_timeout,
        stderr_tail=stderr_tail,
        error_code=error_code,
        resource_usage=ResourceUsage(status="UNSUPPORTED", reason="test fake"),
    )


@dataclass(slots=True)
class FakeCapture:
    telemetry: CaptureTelemetry | Callable[[CaptureRequest], CaptureTelemetry]
    requests: list[CaptureRequest] = field(default_factory=list)

    def capture(self, request: CaptureRequest) -> CaptureTelemetry:
        self.requests.append(request)
        if callable(self.telemetry):
            return self.telemetry(request)
        return self.telemetry
