from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

import pytest

from camprobe.benchmarking.multi import run_multi_camera
from camprobe.capture.ffmpeg import CaptureTelemetry
from camprobe.models import CaptureRequest, EvidenceStatus
from tests.helpers import make_packets, make_request, make_telemetry


@dataclass(slots=True)
class _ConcurrentProvider:
    owner: ConcurrentCaptureFactory

    def capture(
        self,
        request: CaptureRequest,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ) -> CaptureTelemetry:
        return self.owner.capture(
            request,
            output_path=output_path,
            max_output_bytes=max_output_bytes,
            output_duration_seconds=output_duration_seconds,
        )


class ConcurrentCaptureFactory:
    """Provider factory whose captures cannot finish unless they overlap."""

    def __init__(
        self, expected_captures: int, host_times: dict[str, int]
    ) -> None:
        self._capture_gate = threading.Barrier(expected_captures)
        self._host_times = host_times
        self._lock = threading.Lock()
        self.provider_count = 0
        self.active = 0
        self.maximum_active = 0
        self.requests: list[CaptureRequest] = []
        self.output_options: list[
            tuple[str, Path | None, int | None, float | None]
        ] = []
        self.thread_ids: set[int] = set()

    def __call__(self) -> _ConcurrentProvider:
        with self._lock:
            self.provider_count += 1
        return _ConcurrentProvider(self)

    def capture(
        self,
        request: CaptureRequest,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ) -> CaptureTelemetry:
        with self._lock:
            self.requests.append(request)
            self.output_options.append(
                (
                    request.device,
                    output_path,
                    max_output_bytes,
                    output_duration_seconds,
                )
            )
            self.thread_ids.add(threading.get_ident())
            self.active += 1
            self.maximum_active = max(self.maximum_active, self.active)
        try:
            self._capture_gate.wait(timeout=2)
            packets = make_packets(
                (index / 10 for index in range(6)),
                size_bytes=100,
                host_start_ns=self._host_times[request.device],
            )
            return make_telemetry(request=request, packets=packets)
        finally:
            with self._lock:
                self.active -= 1


def test_multi_camera_runs_fake_providers_concurrently_and_aggregates_results() -> (
    None
):
    requests = (
        make_request(device="/dev/video0", duration_seconds=0.5),
        make_request(device="/dev/video1", duration_seconds=0.5),
    )
    factory = ConcurrentCaptureFactory(
        expected_captures=2,
        host_times={
            "/dev/video0": 10_000_000_000,
            "/dev/video1": 10_005_000_000,
        },
    )

    result = run_multi_camera(
        requests,
        warmup_seconds=0,
        capture_factory=factory,
    )

    assert factory.provider_count == 2
    assert factory.maximum_active == 2
    assert len(factory.thread_ids) == 2
    assert {request.device for request in factory.requests} == {
        "/dev/video0",
        "/dev/video1",
    }
    assert result.result == "completed"
    assert result.baseline == ()
    assert [item.request.device for item in result.concurrent] == [
        "/dev/video0",
        "/dev/video1",
    ]
    assert all(
        item.status is EvidenceStatus.SUPPORTED for item in result.concurrent
    )
    assert all(item.packets == () for item in result.concurrent)
    assert result.total_observed_payload_bytes_per_second == pytest.approx(
        2_400
    )
    assert result.first_observed_offsets_ms == (
        {
            "device": "/dev/video0",
            "offset_ms": 0.0,
            "status": "SUPPORTED",
        },
        {
            "device": "/dev/video1",
            "offset_ms": 5.0,
            "status": "SUPPORTED",
        },
    )
    assert result.synchronization["status"] == "UNKNOWN"
    assert result.synchronization["claim"] == "none"
    assert any("not synchronized" in warning for warning in result.warnings)


def test_multi_camera_forwards_short_output_to_each_concurrent_capture(
    tmp_path: Path,
) -> None:
    requests = (
        make_request(device="/dev/video0", duration_seconds=0.5),
        make_request(device="/dev/video1", duration_seconds=0.5),
    )
    output_paths = {
        "/dev/video0": tmp_path / "first.nut",
        "/dev/video1": tmp_path / "second.nut",
    }
    factory = ConcurrentCaptureFactory(
        expected_captures=2,
        host_times={
            "/dev/video0": 10_000_000_000,
            "/dev/video1": 10_005_000_000,
        },
    )

    result = run_multi_camera(
        requests,
        warmup_seconds=0,
        capture_factory=factory,
        output_paths=output_paths,
        output_max_bytes=987_654,
        output_duration_seconds=0.2,
    )

    options = {device: values for device, *values in factory.output_options}
    assert options == {
        "/dev/video0": [output_paths["/dev/video0"], 987_654, 0.2],
        "/dev/video1": [output_paths["/dev/video1"], 987_654, 0.2],
    }
    assert result.result == "completed"
    assert factory.maximum_active == 2


def test_multi_camera_short_output_requires_paths_before_provider_creation() -> (
    None
):
    requests = (
        make_request(device="/dev/video0"),
        make_request(device="/dev/video1"),
    )

    def forbidden_factory() -> _ConcurrentProvider:
        raise AssertionError("capture factory must not be called")

    with pytest.raises(ValueError, match="requires output_paths"):
        run_multi_camera(
            requests,
            capture_factory=forbidden_factory,
            output_duration_seconds=0.2,
        )


@pytest.mark.parametrize(
    "requests, message",
    (
        ((make_request(),), "at least two"),
        (
            (
                make_request(device="/dev/video0"),
                make_request(device="/dev/video0"),
            ),
            "only once",
        ),
    ),
)
def test_multi_camera_validates_request_set_before_creating_providers(
    requests: tuple[CaptureRequest, ...],
    message: str,
) -> None:
    def forbidden_factory() -> _ConcurrentProvider:
        raise AssertionError("capture factory must not be called")

    with pytest.raises(ValueError, match=message):
        run_multi_camera(requests, capture_factory=forbidden_factory)
