"""Bounded FFmpeg capture with packet-level stats and no frame decoding."""

from __future__ import annotations

import os
import selectors
import signal
import subprocess
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from pathlib import Path

from camprobe.capture.inputs import build_ffmpeg_capture_command
from camprobe.capture.parsing import (
    NegotiatedVideo,
    classify_capture_error,
    parse_debug_ts_muxer_line,
    parse_ffprobe_packets,
    parse_negotiated_video,
    parse_stats_line,
)
from camprobe.errors import CaptureError, DependencyError
from camprobe.models import CaptureRequest, PacketSample


@dataclass(frozen=True, slots=True)
class ResourceUsage:
    """Optional low-frequency process and system resource observations."""

    status: str
    process_cpu_percent_mean: float | None = None
    process_cpu_percent_peak: float | None = None
    process_rss_bytes_peak: int | None = None
    system_cpu_percent_mean: float | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Return JSON-friendly resource evidence."""
        return {
            "status": self.status,
            "process_cpu_percent_mean": self.process_cpu_percent_mean,
            "process_cpu_percent_peak": self.process_cpu_percent_peak,
            "process_rss_bytes_peak": self.process_rss_bytes_peak,
            "system_cpu_percent_mean": self.system_cpu_percent_mean,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class CaptureTelemetry:
    """Raw packet, process, negotiation, and temporary-output telemetry."""

    packets: tuple[PacketSample, ...]
    negotiated: NegotiatedVideo | None
    backend: str
    byte_rate_semantics: str
    command: tuple[str, ...]
    process_started_ns: int
    process_ended_ns: int
    first_packet_observed_ns: int | None
    returncode: int
    wall_timeout: bool
    stderr_tail: tuple[str, ...]
    error_code: str | None
    resource_usage: ResourceUsage
    packet_evidence_source: str = "unknown"

    @property
    def completed(self) -> bool:
        """Whether FFmpeg completed and delivered at least one packet."""
        return (
            self.returncode == 0
            and not self.wall_timeout
            and bool(self.packets)
        )

    @property
    def wall_duration_seconds(self) -> float:
        """The host-observed subprocess lifetime in seconds."""
        return (self.process_ended_ns - self.process_started_ns) / 1_000_000_000


class _OptionalResourceMonitor:

    def __init__(self, pid: int) -> None:
        self._process_cpu: list[float] = []
        self._system_cpu: list[float] = []
        self._rss: list[int] = []
        self._last_sample = 0.0
        try:
            # Optional dependency: importing here keeps the core dependency-free.
            import psutil  # type: ignore[import-not-found]  # noqa: PLC0415

            self._psutil = psutil
            self._process = psutil.Process(pid)
            self._process.cpu_percent(None)
            psutil.cpu_percent(None)
        except (ImportError, OSError):
            self._psutil = None
            self._process = None

    def sample(self, now: float) -> None:
        if (
            self._process is None
            or self._psutil is None
            or now - self._last_sample < 0.5
        ):
            return
        self._last_sample = now
        try:
            self._process_cpu.append(float(self._process.cpu_percent(None)))
            self._system_cpu.append(float(self._psutil.cpu_percent(None)))
            self._rss.append(int(self._process.memory_info().rss))
        except (self._psutil.Error, OSError):
            self._process = None

    def finish(self) -> ResourceUsage:
        if self._psutil is None:
            return ResourceUsage(
                status="UNSUPPORTED",
                reason="install camprobe[system] to sample CPU and RSS with psutil",
            )
        if not self._process_cpu:
            return ResourceUsage(
                status="UNKNOWN",
                reason="capture ended before a sample was read",
            )
        return ResourceUsage(
            status="SUPPORTED",
            process_cpu_percent_mean=sum(self._process_cpu)
            / len(self._process_cpu),
            process_cpu_percent_peak=max(self._process_cpu),
            process_rss_bytes_peak=max(self._rss) if self._rss else None,
            system_cpu_percent_mean=sum(self._system_cpu)
            / len(self._system_cpu),
        )


class FFmpegCapture:
    """Run one explicit camera mode and stream bounded packet observations."""

    def __init__(
        self,
        *,
        ffmpeg: str = "ffmpeg",
        ffprobe: str = "ffprobe",
        system: str | None = None,
        monotonic_ns: Callable[[], int] = time.monotonic_ns,
    ) -> None:
        self._ffmpeg = ffmpeg
        self._ffprobe = ffprobe
        self._system = system
        self._monotonic_ns = monotonic_ns

    def capture(
        self,
        request: CaptureRequest,
        *,
        output_path: Path | None = None,
        max_output_bytes: int | None = None,
        output_duration_seconds: float | None = None,
    ) -> CaptureTelemetry:
        """Capture packet telemetry and optionally write a temporary clip.

        Args:
            request: Explicit camera mode and total capture duration.
            output_path: Optional new NUT file populated through stream copy.
            max_output_bytes: Optional hard stop for temporary file growth.
            output_duration_seconds: Optional shortened NUT duration. The full
                request continues through a null output for packet telemetry.

        Returns:
            Packet, negotiation, process, and resource telemetry.

        Raises:
            ValueError: If the output-size limit is invalid or has no output.
        """
        if max_output_bytes is not None:
            if (
                isinstance(max_output_bytes, bool)
                or not isinstance(max_output_bytes, int)
                or max_output_bytes <= 0
            ):
                raise ValueError("max_output_bytes must be a positive integer")
            if output_path is None:
                raise ValueError(
                    "max_output_bytes requires a temporary output path"
                )

        command, backend, semantics = build_ffmpeg_capture_command(
            request,
            ffmpeg=self._ffmpeg,
            system=self._system,
            output_path=output_path,
            output_duration_seconds=output_duration_seconds,
        )
        process_started_ns = self._monotonic_ns()
        environment = os.environ.copy()
        environment.update(
            {"LC_ALL": "C", "LANG": "C", "AV_LOG_FORCE_NOCOLOR": "1"}
        )
        try:
            process = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,
                env=environment,
            )
        except FileNotFoundError as exc:
            raise DependencyError(
                f"Required executable not found: {self._ffmpeg}"
            ) from exc
        except OSError as exc:
            raise CaptureError(f"Unable to start FFmpeg: {exc}") from exc

        assert process.stdout is not None
        assert process.stderr is not None
        monitor = _OptionalResourceMonitor(process.pid)
        selector = selectors.DefaultSelector()
        selector.register(process.stdout, selectors.EVENT_READ, "stdout")
        selector.register(process.stderr, selectors.EVENT_READ, "stderr")
        buffers = {"stdout": bytearray(), "stderr": bytearray()}
        stderr_head: list[str] = []
        stderr_tail: deque[str] = deque(maxlen=200)
        stats_packets: list[PacketSample] = []
        debug_packets: list[PacketSample] = []
        full_output_index = 1 if output_duration_seconds is not None else 0
        last_packet_observed_ns: int | None = None
        last_output_progress_ns: int | None = None
        last_output_size = 0
        wall_timeout = False
        watchdog_error: str | None = None
        deadline_ns = process_started_ns + int(
            (request.duration_seconds + 8.0) * 1_000_000_000
        )
        startup_deadline_ns = process_started_ns + 8_000_000_000
        stall_timeout_ns = int(
            max(2.0, 5.0 / request.fps.as_float()) * 1_000_000_000
        )

        try:
            while selector.get_map():
                now_ns = self._monotonic_ns()
                monitor.sample(now_ns / 1_000_000_000)
                output_size = (
                    _file_size(output_path) if output_path is not None else 0
                )
                if output_size > last_output_size:
                    last_output_progress_ns = now_ns
                    last_output_size = output_size
                activity_observations = (
                    observation
                    for observation in (
                        last_packet_observed_ns,
                        last_output_progress_ns,
                    )
                    if observation is not None
                )
                last_activity_ns = max(activity_observations, default=None)
                if now_ns >= deadline_ns and process.poll() is None:
                    wall_timeout = True
                    self._stop_process(process)
                elif (
                    not stats_packets
                    and not debug_packets
                    and last_output_progress_ns is None
                    and now_ns >= startup_deadline_ns
                    and process.poll() is None
                ):
                    watchdog_error = "CAPTURE_START_TIMEOUT"
                    self._stop_process(process)
                elif (
                    last_activity_ns is not None
                    and now_ns - last_activity_ns >= stall_timeout_ns
                    and now_ns < deadline_ns - 500_000_000
                    and process.poll() is None
                ):
                    watchdog_error = "CAPTURE_STALL"
                    self._stop_process(process)
                elif (
                    output_path is not None
                    and max_output_bytes is not None
                    and output_size > max_output_bytes
                    and process.poll() is None
                ):
                    watchdog_error = "TEMP_CLIP_SIZE_LIMIT"
                    self._stop_process(process)

                events = selector.select(timeout=0.2)
                for key, _ in events:
                    stream_name = key.data
                    try:
                        chunk = os.read(key.fileobj.fileno(), 65_536)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    buffers[stream_name].extend(chunk)
                    self._consume_lines(
                        stream_name,
                        buffers[stream_name],
                        stats_packets,
                        debug_packets,
                        full_output_index,
                        stderr_head,
                        stderr_tail,
                    )
                    last_packet_observed_ns = _latest_packet_observation(
                        stats_packets,
                        debug_packets,
                        previous=last_packet_observed_ns,
                    )

                if process.poll() is not None and not events:
                    # One final iteration drains readable bytes before EOF unregisters both pipes.
                    continue
        except KeyboardInterrupt:
            self._stop_process(process)
            raise
        finally:
            selector.close()

        for stream_name, buffer in buffers.items():
            if buffer:
                self._consume_line(
                    stream_name,
                    bytes(buffer).decode("utf-8", "replace"),
                    stats_packets,
                    debug_packets,
                    full_output_index,
                    stderr_head,
                    stderr_tail,
                )

        if process.poll() is None:
            self._stop_process(process)
        returncode = process.wait(timeout=1.0)
        process_ended_ns = self._monotonic_ns()
        stderr_text = "\n".join((*stderr_head, *stderr_tail))
        if stats_packets:
            packets = stats_packets
            packet_evidence_source = "ffmpeg_stats_mux_pre"
        elif debug_packets:
            packets = debug_packets
            packet_evidence_source = "ffmpeg_debug_ts_muxer"
        else:
            packets = []
            packet_evidence_source = "none"
        first_packet_observed_ns = (
            packets[0].host_observed_ns if packets else None
        )
        ffprobe_error: str | None = None
        # A shortened validation clip cannot replace missing live telemetry for
        # the longer request without silently shrinking the metric window.
        output_covers_full_request = (
            output_duration_seconds is None
            or output_duration_seconds >= request.duration_seconds
        )
        if (
            output_path is not None
            and output_covers_full_request
            and not packets
            and returncode == 0
            and not wall_timeout
            and watchdog_error is None
        ):
            posthoc_packets, ffprobe_error, ffprobe_stderr = (
                self._probe_output_packets(output_path, environment)
            )
            packets.extend(posthoc_packets)
            if posthoc_packets:
                packet_evidence_source = "ffprobe_temporary_nut_packet_pts"
            for line in ffprobe_stderr.splitlines():
                if line.strip():
                    stderr_tail.append(f"ffprobe: {line.rstrip()}")

        error_code = None
        if watchdog_error:
            error_code = watchdog_error
        elif wall_timeout:
            error_code = "CAPTURE_WALL_TIMEOUT"
        elif ffprobe_error:
            error_code = ffprobe_error
        elif returncode != 0 or not packets:
            error_code = (
                classify_capture_error(stderr_text) or "NO_PACKETS_RECEIVED"
            )

        return CaptureTelemetry(
            packets=tuple(packets),
            negotiated=parse_negotiated_video(stderr_text),
            backend=backend,
            byte_rate_semantics=semantics,
            command=command,
            process_started_ns=process_started_ns,
            process_ended_ns=process_ended_ns,
            first_packet_observed_ns=first_packet_observed_ns,
            returncode=returncode,
            wall_timeout=wall_timeout,
            stderr_tail=tuple(stderr_tail),
            error_code=error_code,
            resource_usage=monitor.finish(),
            packet_evidence_source=packet_evidence_source,
        )

    def _probe_output_packets(
        self,
        output_path: Path,
        environment: dict[str, str],
    ) -> tuple[tuple[PacketSample, ...], str | None, str]:
        command = (
            self._ffprobe,
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_packets",
            "-show_entries",
            "packet=pts_time,size,flags",
            "-of",
            "json",
            str(output_path.expanduser().resolve()),
        )
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=20.0,
                env=environment,
            )
        except FileNotFoundError:
            return (), "FFPROBE_NOT_FOUND", ""
        except subprocess.TimeoutExpired as exc:
            diagnostic = (
                exc.stderr
                if isinstance(exc.stderr, str)
                else "ffprobe packet inspection timed out"
            )
            return (), "FFPROBE_TIMEOUT", diagnostic
        except OSError as exc:
            return (), "FFPROBE_START_FAILED", str(exc)

        if result.returncode != 0:
            return (), "FFPROBE_FAILED", result.stderr
        packets = parse_ffprobe_packets(result.stdout)
        if packets is None:
            return (), "FFPROBE_INVALID_OUTPUT", result.stderr
        if not packets:
            return (), "FFPROBE_NO_PACKETS", result.stderr
        return packets, None, result.stderr

    def _consume_lines(
        self,
        stream_name: str,
        buffer: bytearray,
        stats_packets: list[PacketSample],
        debug_packets: list[PacketSample],
        full_output_index: int,
        stderr_head: list[str],
        stderr_tail: deque[str],
    ) -> None:
        while True:
            newline = buffer.find(b"\n")
            if newline < 0:
                break
            raw = bytes(buffer[:newline])
            del buffer[: newline + 1]
            self._consume_line(
                stream_name,
                raw.decode("utf-8", "replace"),
                stats_packets,
                debug_packets,
                full_output_index,
                stderr_head,
                stderr_tail,
            )

    def _consume_line(
        self,
        stream_name: str,
        line: str,
        stats_packets: list[PacketSample],
        debug_packets: list[PacketSample],
        full_output_index: int,
        stderr_head: list[str],
        stderr_tail: deque[str],
    ) -> None:
        if stream_name == "stderr":
            sample = parse_debug_ts_muxer_line(
                line,
                output_index=full_output_index,
            )
            if sample is not None:
                debug_packets.append(
                    replace(
                        sample,
                        host_observed_ns=self._monotonic_ns(),
                    )
                )
            if line.strip():
                diagnostic = line.rstrip()
                if len(stderr_head) < 40:
                    stderr_head.append(diagnostic)
                stderr_tail.append(diagnostic)
            return
        observed_ns = self._monotonic_ns()
        sample = parse_stats_line(line, observed_ns)
        if sample is not None:
            stats_packets.append(sample)

    @staticmethod
    def _stop_process(process: subprocess.Popen[bytes]) -> None:
        if process.poll() is not None:
            return
        try:
            os.killpg(process.pid, signal.SIGINT)
            process.wait(timeout=3.0)
            return
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        try:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=1.0)
            return
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


def _file_size(path: Path) -> int:
    """Return a file's current size, or zero while it does not exist."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _latest_packet_observation(
    stats_packets: list[PacketSample],
    debug_packets: list[PacketSample],
    *,
    previous: int | None,
) -> int | None:
    """Return the newest host observation from either live packet source."""
    observations = (
        packet.host_observed_ns
        for packet in stats_packets[-1:] + debug_packets[-1:]
        if packet.host_observed_ns is not None
    )
    return max(observations, default=previous)
