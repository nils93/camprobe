from __future__ import annotations

import shutil
import stat
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from camprobe.capture.ffmpeg import FFmpegCapture
from camprobe.capture.inputs import build_ffmpeg_capture_command
from camprobe.capture.parsing import (
    parse_debug_ts_muxer_line,
    parse_ffprobe_packets,
    parse_negotiated_video,
    parse_stats_line,
)
from camprobe.errors import CaptureError
from camprobe.models import Rational
from tests.helpers import make_request


def _value_after(argv: tuple[str, ...], option: str) -> str:
    return argv[argv.index(option) + 1]


def _write_executable(path: Path, body: str) -> None:
    path.write_text(
        f"#!{sys.executable}\n{body}",
        encoding="utf-8",
    )
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_parse_stats_line_preserves_pts_timebase_size_key_and_host_time() -> (
    None
):
    sample = parse_stats_line(
        " 7|-1001|1/30000|4096|K ",
        host_observed_ns=8_765_432_100,
    )

    assert sample is not None
    assert sample.pts_seconds == pytest.approx(-1001 / 30_000)
    assert sample.size_bytes == 4_096
    assert sample.keyframe is True
    assert sample.host_observed_ns == 8_765_432_100

    non_keyframe = parse_stats_line("8|0|1001/30000|512|N")
    assert non_keyframe is not None
    assert non_keyframe.pts_seconds == 0
    assert non_keyframe.keyframe is False


def test_parse_debug_ts_muxer_line_filters_for_full_video_output() -> None:
    short_output = (
        "[vost#0:0/copy @ 0x802c50000] muxer <- pts:0 pts_time:0 "
        "dts:0 dts_time:0 duration:12800 duration_time:0.2 size:5299"
    )
    full_output = (
        "[vost#1:0/copy @ 0x802c50300] muxer <- pts:200 "
        "pts_time:0.2 dts:200 dts_time:0.2 duration:200 "
        "duration_time:0.2 size:6415 latency(total:0.083ms)"
    )

    assert parse_debug_ts_muxer_line(short_output, output_index=1) is None
    sample = parse_debug_ts_muxer_line(
        full_output,
        output_index=1,
        host_observed_ns=123_456,
    )

    assert sample is not None
    assert sample.pts_seconds == pytest.approx(0.2)
    assert sample.size_bytes == 6_415
    assert sample.keyframe is None
    assert sample.host_observed_ns == 123_456


@pytest.mark.parametrize(
    "line",
    (
        "[vist#1:0/mjpeg @ 0x1] muxer <- pts:0 pts_time:0 size:12",
        "[vost#1:0/copy @ 0x1] demuxer -> pts:0 pts_time:0 size:12",
        "[vost#1:1/copy @ 0x1] muxer <- pts:0 pts_time:0 size:12",
        "[vost#1:0/copy @ 0x1] muxer <- pts:0 pts_time:NOPTS size:12",
        "[vost#1:0/copy @ 0x1] muxer <- pts:0 pts_time:0 size:-12",
    ),
)
def test_parse_debug_ts_muxer_line_rejects_other_or_malformed_lines(
    line: str,
) -> None:
    assert parse_debug_ts_muxer_line(line, output_index=1) is None


def test_ffmpeg_81_stream_copy_emits_parseable_debug_ts_muxer_packets(
    tmp_path: Path,
) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        pytest.skip("ffmpeg is not installed")
    version = subprocess.run(
        (ffmpeg, "-version"),
        capture_output=True,
        text=True,
        check=True,
        timeout=10.0,
    ).stdout
    if not version.startswith("ffmpeg version 8.1"):
        pytest.skip("fixture targets FFmpeg 8.1 debug_ts output")

    source = tmp_path / "debug-ts-source.nut"
    subprocess.run(
        (
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=16x16:rate=5",
            "-frames:v",
            "4",
            "-c:v",
            "rawvideo",
            str(source),
        ),
        capture_output=True,
        check=True,
        timeout=10.0,
    )
    result = subprocess.run(
        (
            ffmpeg,
            "-hide_banner",
            "-nostdin",
            "-debug_ts",
            "-loglevel",
            "info",
            "-i",
            str(source),
            "-map",
            "0:v:0",
            "-an",
            "-sn",
            "-dn",
            "-c:v",
            "copy",
            "-fps_mode",
            "passthrough",
            "-t",
            "0.400000",
            "-f",
            "null",
            "-",
        ),
        capture_output=True,
        text=True,
        check=True,
        timeout=10.0,
    )

    packets = tuple(
        packet
        for line in result.stderr.splitlines()
        if (
            packet := parse_debug_ts_muxer_line(
                line,
                output_index=0,
                host_observed_ns=42,
            )
        )
        is not None
    )

    assert len(packets) >= 2
    assert [packet.pts_seconds for packet in packets[:2]] == [0.0, 0.2]
    assert all(packet.size_bytes == 384 for packet in packets)
    assert all(packet.keyframe is None for packet in packets)
    assert all(packet.host_observed_ns == 42 for packet in packets)


@pytest.mark.parametrize(
    "line",
    (
        "",
        "not telemetry",
        "0|1|1/0|20|K",
        "0|1|1/30|-20|K",
        "0|1|1/30|20|?",
        "0,1,1/30,20,K",
    ),
)
def test_parse_stats_line_rejects_malformed_or_unsafe_values(line: str) -> None:
    assert parse_stats_line(line) is None


def test_parse_ffprobe_packets_preserves_packet_evidence_without_host_time() -> (
    None
):
    packets = parse_ffprobe_packets(
        """
        {
          "packets": [
            {"pts_time": "-0.033367", "size": "4096", "flags": "K__"},
            {"pts_time": 0, "size": 512, "flags": "___"}
          ]
        }
        """
    )

    assert packets is not None
    assert [packet.pts_seconds for packet in packets] == [
        pytest.approx(-0.033367),
        0.0,
    ]
    assert [packet.size_bytes for packet in packets] == [4096, 512]
    assert [packet.keyframe for packet in packets] == [True, False]
    assert all(packet.host_observed_ns is None for packet in packets)
    assert parse_ffprobe_packets('{"packets": []}') == ()


@pytest.mark.parametrize(
    "document",
    (
        "",
        "[]",
        "{}",
        '{"packets": "not-a-list"}',
        '{"packets": [{"pts_time": "N/A", "size": "10"}]}',
        '{"packets": [{"pts_time": "0.0", "size": "-1"}]}',
    ),
)
def test_parse_ffprobe_packets_rejects_malformed_evidence(
    document: str,
) -> None:
    assert parse_ffprobe_packets(document) is None


def test_parse_negotiated_video_uses_first_input_stream_diagnostic() -> None:
    stderr = """
Input #0, video4linux2,v4l2, from '/dev/video0':
  Stream #0:0: Video: mjpeg (Baseline), yuvj422p(pc, bt470bg), 1920x1080, 29.97 fps
Output #0, null, to 'pipe:':
  Stream #0:0: Video: wrapped_avframe, yuv420p, 640x360, 5 fps
"""

    negotiated = parse_negotiated_video(stderr)

    assert negotiated is not None
    assert negotiated.codec == "mjpeg"
    assert negotiated.pixel_format == "yuvj422p"
    assert (negotiated.width, negotiated.height) == (1920, 1080)
    assert negotiated.reported_fps == pytest.approx(29.97)
    assert negotiated.to_dict()["source"] == "ffmpeg_input_stream_diagnostic"
    assert parse_negotiated_video("no stream diagnostics here") is None


def test_parse_negotiated_video_preserves_tbr_rate_hint_provenance() -> None:
    stderr = """
Input #0, avfoundation, from 'UGREEN Camera 4K:none':
  Stream #0:0: Video: rawvideo (NV12 / 0x3231564E), nv12, 480x320, 19.92 tbr, 1000k tbn
"""

    negotiated = parse_negotiated_video(stderr)

    assert negotiated is not None
    assert negotiated.reported_fps is None
    assert negotiated.rate_hint_fps == pytest.approx(19.92)
    assert negotiated.rate_hint_source == "ffmpeg_tbr"
    assert negotiated.to_dict()["rate_hint_fps"] == pytest.approx(19.92)
    assert negotiated.to_dict()["rate_hint_source"] == "ffmpeg_tbr"


def test_linux_capture_argv_is_timestamp_passthrough_without_decode() -> None:
    request = make_request(
        width=1920,
        height=1080,
        fps=Rational(30_000, 1_001),
        duration_seconds=3.25,
    )

    argv, backend, semantics = build_ffmpeg_capture_command(
        request,
        ffmpeg="/opt/camprobe/bin/ffmpeg",
        system="Linux",
    )

    assert isinstance(argv, tuple)
    assert argv[0] == "/opt/camprobe/bin/ffmpeg"
    assert backend == "video4linux2"
    assert "usb_overhead" in semantics
    assert _value_after(argv, "-input_format") == "mjpeg"
    assert _value_after(argv, "-video_size") == "1920x1080"
    assert _value_after(argv, "-framerate") == "30000/1001"
    assert _value_after(argv, "-fps_mode") == "passthrough"
    assert _value_after(argv, "-c:v") == "copy"
    assert _value_after(argv, "-t") == "3.250000"
    assert _value_after(argv, "-stats_mux_pre:v:0") == "pipe:1"
    assert "-debug_ts" in argv
    assert _value_after(argv, "-loglevel") == "info"
    assert argv[argv.index("-i") + 1] == "/dev/video0"
    assert (
        argv.index("-input_format") < argv.index("-i") < argv.index("-fps_mode")
    )
    assert "-r" not in argv
    assert "-vf" not in argv


def test_ffmpeg_capture_invokes_popen_with_argv_and_never_enables_shell(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, object] = {}

    class StopBeforeProcessError(RuntimeError):
        pass

    def fake_popen(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
        observed["args"] = args
        observed["kwargs"] = kwargs
        raise StopBeforeProcessError

    monkeypatch.setattr("camprobe.capture.ffmpeg.subprocess.Popen", fake_popen)

    with pytest.raises(StopBeforeProcessError):
        FFmpegCapture(system="Linux").capture(
            make_request(duration_seconds=0.1)
        )

    positional = observed["args"]
    kwargs = observed["kwargs"]
    assert isinstance(positional, tuple)
    assert isinstance(positional[0], tuple)
    assert isinstance(kwargs, dict)
    assert "shell" not in kwargs
    assert kwargs["start_new_session"] is True


def test_macos_argv_disables_avfoundation_late_frame_drops() -> None:
    request = make_request(
        device="FaceTime HD Camera",
        width=1280,
        height=720,
        fps=Rational(30),
        pixel_format="NV12",
        duration_seconds=1.0,
    )

    argv, backend, semantics = build_ffmpeg_capture_command(
        request,
        system="Darwin",
    )

    assert backend == "avfoundation"
    assert "not_usb_transport" in semantics
    assert _value_after(argv, "-drop_late_frames") == "0"
    assert _value_after(argv, "-pixel_format") == "nv12"
    assert argv[argv.index("-i") + 1] == "FaceTime HD Camera:none"
    assert argv.index("-drop_late_frames") < argv.index("-i")
    assert _value_after(argv, "-fps_mode") == "passthrough"


def test_macos_argv_prefers_resolved_capture_selector() -> None:
    request = make_request(
        device="1",
        width=1280,
        height=720,
        fps=Rational(30),
        pixel_format="NV12",
        duration_seconds=1.0,
    )
    request = replace(request, capture_selector="UGREEN Camera 4K")

    argv, _, _ = build_ffmpeg_capture_command(
        request,
        system="Darwin",
    )

    assert argv[argv.index("-i") + 1] == "UGREEN Camera 4K:none"


def test_temporary_capture_uses_new_nut_file_without_decode(
    tmp_path: Path,
) -> None:
    request = make_request(duration_seconds=10.0)
    output_path = tmp_path / "temporary-clip.nut"

    argv, _, _ = build_ffmpeg_capture_command(
        request,
        system="Linux",
        output_path=output_path,
    )

    assert _value_after(argv, "-c:v") == "copy"
    assert _value_after(argv, "-fps_mode") == "passthrough"
    assert _value_after(argv, "-f") == "video4linux2"
    assert argv[-2:] == ("nut", str(output_path.resolve()))
    assert "null" not in argv
    assert "-r" not in argv
    assert "-vf" not in argv


def test_short_nut_output_keeps_full_duration_stats_on_second_null_output(
    tmp_path: Path,
) -> None:
    request = make_request(duration_seconds=10.0)
    output_path = tmp_path / "short-validation.nut"

    argv, _, _ = build_ffmpeg_capture_command(
        request,
        system="Linux",
        output_path=output_path,
        output_duration_seconds=1.0,
    )

    durations = [
        argv[index + 1] for index, value in enumerate(argv) if value == "-t"
    ]
    destination = str(output_path.resolve())
    assert durations == ["1.000000", "10.000000"]
    assert argv.count("-map") == 2
    assert argv.count("-c:v") == 2
    assert argv.count("-stats_mux_pre:v:0") == 1
    assert argv.index(destination) < argv.index("-stats_mux_pre:v:0")
    assert argv[-2:] == ("null", "-")


@pytest.mark.parametrize(
    "duration",
    (0.0, -1.0, float("nan"), 10.1, True),
)
def test_short_nut_output_rejects_invalid_duration(
    tmp_path: Path,
    duration: float,
) -> None:
    with pytest.raises(ValueError, match="output_duration_seconds"):
        build_ffmpeg_capture_command(
            make_request(duration_seconds=10.0),
            system="Linux",
            output_path=tmp_path / "invalid-duration.nut",
            output_duration_seconds=duration,
        )


def test_short_nut_duration_requires_output_path() -> None:
    with pytest.raises(ValueError, match="requires an output_path"):
        build_ffmpeg_capture_command(
            make_request(duration_seconds=10.0),
            system="Linux",
            output_duration_seconds=1.0,
        )


def test_temporary_capture_refuses_existing_output(tmp_path: Path) -> None:
    output_path = tmp_path / "existing.nut"
    output_path.write_bytes(b"sentinel")

    with pytest.raises(CaptureError, match="Refusing to overwrite"):
        build_ffmpeg_capture_command(
            make_request(),
            system="Linux",
            output_path=output_path,
        )

    assert output_path.read_bytes() == b"sentinel"


def test_temporary_capture_stops_when_clip_exceeds_limit(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "large-fake-ffmpeg"
    fake_ffmpeg.write_text(
        f"""#!{sys.executable}
import pathlib
import sys
import time

output = pathlib.Path(sys.argv[-1])
output.write_bytes(b"x" * 4096)
sys.stderr.write(
    "  Stream #0:0: Video: mjpeg, yuvj422p, 640x480, 10 fps\\n"
)
sys.stderr.flush()
sys.stdout.write("0|0|1/10|100|K\\n")
sys.stdout.flush()
time.sleep(10)
""",
        encoding="utf-8",
    )
    fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)
    output_path = tmp_path / "bounded.nut"

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        system="Linux",
    ).capture(
        make_request(duration_seconds=10.0),
        output_path=output_path,
        max_output_bytes=1024,
    )

    assert telemetry.error_code == "TEMP_CLIP_SIZE_LIMIT"
    assert output_path.stat().st_size == 4096


def test_nut_capture_uses_ffprobe_packets_when_live_stats_are_empty(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "fake-ffmpeg-8.1"
    _write_executable(
        fake_ffmpeg,
        """import pathlib
import sys
import time

output = pathlib.Path(sys.argv[-1])
with output.open("wb") as stream:
    for index in range(12):
        stream.write(b"nut-packet")
        stream.flush()
        sys.stderr.write(
            "  Stream #0:0: Video: rawvideo, nv12, 480x320, 30 fps\\n"
            if index == 0
            else f"progress {index}\\n"
        )
        sys.stderr.flush()
        time.sleep(0.03)
""",
    )
    fake_ffprobe = tmp_path / "fake-ffprobe"
    _write_executable(
        fake_ffprobe,
        """import json
import pathlib
import sys

if "-show_packets" not in sys.argv or sys.argv[-1] != str(
    pathlib.Path(sys.argv[-1]).resolve()
):
    sys.exit(23)
json.dump(
    {
        "packets": [
            {"pts_time": "0.000000", "size": "100", "flags": "K__"},
            {"pts_time": "0.033333", "size": "110", "flags": "___"},
            {"pts_time": "0.066667", "size": "120", "flags": "___"},
        ]
    },
    sys.stdout,
)
""",
    )

    class AdvancingClock:

        def __init__(self) -> None:
            self._now_ns = 0

        def __call__(self) -> int:
            self._now_ns += 1_000_000_000
            return self._now_ns

    output_path = tmp_path / "posthoc.nut"
    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        ffprobe=str(fake_ffprobe),
        system="Linux",
        monotonic_ns=AdvancingClock(),
    ).capture(
        make_request(duration_seconds=100.0),
        output_path=output_path,
    )

    assert telemetry.returncode == 0
    assert telemetry.error_code is None
    assert telemetry.completed is True
    assert [packet.pts_seconds for packet in telemetry.packets] == [
        0.0,
        pytest.approx(0.033333),
        pytest.approx(0.066667),
    ]
    assert [packet.size_bytes for packet in telemetry.packets] == [
        100,
        110,
        120,
    ]
    assert all(packet.host_observed_ns is None for packet in telemetry.packets)
    assert telemetry.first_packet_observed_ns is None
    assert (
        telemetry.packet_evidence_source == "ffprobe_temporary_nut_packet_pts"
    )


def test_nut_capture_keeps_live_stats_without_invoking_ffprobe(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "live-stats-ffmpeg"
    _write_executable(
        fake_ffmpeg,
        """import pathlib
import sys

pathlib.Path(sys.argv[-1]).write_bytes(b"nut")
sys.stdout.write("0|0|1/30|123|K\\n")
sys.stdout.flush()
""",
    )
    output_path = tmp_path / "live-stats.nut"

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        ffprobe=str(tmp_path / "must-not-be-run"),
        system="Linux",
    ).capture(
        make_request(duration_seconds=0.1),
        output_path=output_path,
    )

    assert telemetry.error_code is None
    assert len(telemetry.packets) == 1
    assert telemetry.packets[0].size_bytes == 123
    assert telemetry.packets[0].host_observed_ns is not None
    assert telemetry.packet_evidence_source == "ffmpeg_stats_mux_pre"


def test_capture_uses_debug_ts_muxer_packets_when_stats_are_empty(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "debug-ts-only-ffmpeg"
    _write_executable(
        fake_ffmpeg,
        """import sys

for line in (
    "[vost#0:0/copy @ 0x1] muxer <- pts:0 pts_time:0 dts:0 dts_time:0 size:100",
    "[vost#0:0/copy @ 0x1] muxer <- pts:1 pts_time:0.1 dts:1 dts_time:0.1 size:110",
):
    sys.stderr.write(line + "\\n")
    sys.stderr.flush()
""",
    )

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        ffprobe=str(tmp_path / "must-not-be-run"),
        system="Linux",
    ).capture(make_request(duration_seconds=0.1))

    assert telemetry.completed is True
    assert telemetry.error_code is None
    assert telemetry.packet_evidence_source == "ffmpeg_debug_ts_muxer"
    assert [packet.pts_seconds for packet in telemetry.packets] == [0.0, 0.1]
    assert [packet.size_bytes for packet in telemetry.packets] == [100, 110]
    assert all(packet.keyframe is None for packet in telemetry.packets)
    assert all(
        packet.host_observed_ns is not None for packet in telemetry.packets
    )


def test_debug_ts_packets_keep_capture_watchdog_active(tmp_path: Path) -> None:
    fake_ffmpeg = tmp_path / "streaming-debug-ts-ffmpeg"
    _write_executable(
        fake_ffmpeg,
        """import sys
import time

for index in range(10):
    sys.stderr.write(
        f"[vost#0:0/copy @ 0x1] muxer <- pts:{index} "
        f"pts_time:{index / 10} dts:{index} dts_time:{index / 10} size:100\\n"
    )
    sys.stderr.flush()
    time.sleep(0.02)
""",
    )

    class AdvancingClock:

        def __init__(self) -> None:
            self._now_ns = 0

        def __call__(self) -> int:
            self._now_ns += 1_500_000_000
            return self._now_ns

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        system="Linux",
        monotonic_ns=AdvancingClock(),
    ).capture(make_request(duration_seconds=100.0))

    assert telemetry.error_code is None
    assert len(telemetry.packets) == 10
    assert telemetry.packet_evidence_source == "ffmpeg_debug_ts_muxer"


def test_live_stats_take_precedence_over_debug_ts_without_duplicates(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "stats-and-debug-ts-ffmpeg"
    _write_executable(
        fake_ffmpeg,
        """import sys

sys.stderr.write(
    "[vost#0:0/copy @ 0x1] muxer <- pts:0 pts_time:0 "
    "dts:0 dts_time:0 size:999\\n"
)
sys.stderr.flush()
sys.stdout.write("0|0|1/30|123|K\\n")
sys.stdout.flush()
""",
    )

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        ffprobe=str(tmp_path / "must-not-be-run"),
        system="Linux",
    ).capture(make_request(duration_seconds=0.1))

    assert telemetry.packet_evidence_source == "ffmpeg_stats_mux_pre"
    assert len(telemetry.packets) == 1
    assert telemetry.packets[0].size_bytes == 123
    assert telemetry.packets[0].keyframe is True


def test_short_output_uses_only_full_output_debug_ts_packets(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "two-output-debug-ts-ffmpeg"
    _write_executable(
        fake_ffmpeg,
        """import pathlib
import sys

output = next(pathlib.Path(value) for value in sys.argv if value.endswith(".nut"))
output.write_bytes(b"short-nut")
for line in (
    "[vost#0:0/copy @ 0x1] muxer <- pts:0 pts_time:0 dts:0 dts_time:0 size:7",
    "[vost#1:0/copy @ 0x2] muxer <- pts:0 pts_time:0 dts:0 dts_time:0 size:100",
    "[vost#1:0/copy @ 0x2] muxer <- pts:1 pts_time:0.1 dts:1 dts_time:0.1 size:110",
):
    sys.stderr.write(line + "\\n")
sys.stderr.flush()
""",
    )
    output_path = tmp_path / "short-debug-ts.nut"

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        ffprobe=str(tmp_path / "must-not-be-run"),
        system="Linux",
    ).capture(
        make_request(duration_seconds=0.2),
        output_path=output_path,
        output_duration_seconds=0.1,
    )

    assert telemetry.packet_evidence_source == "ffmpeg_debug_ts_muxer"
    assert [packet.size_bytes for packet in telemetry.packets] == [100, 110]
    assert [packet.pts_seconds for packet in telemetry.packets] == [0.0, 0.1]


def test_short_nut_output_never_replaces_long_telemetry_with_ffprobe_packets(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "short-output-without-live-stats"
    _write_executable(
        fake_ffmpeg,
        """import pathlib
import sys

output = next(pathlib.Path(value) for value in sys.argv if value.endswith(".nut"))
output.write_bytes(b"short-nut")
""",
    )
    output_path = tmp_path / "short-posthoc.nut"

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        ffprobe=str(tmp_path / "must-not-be-run"),
        system="Linux",
    ).capture(
        make_request(duration_seconds=0.2),
        output_path=output_path,
        output_duration_seconds=0.1,
    )

    assert output_path.read_bytes() == b"short-nut"
    assert telemetry.returncode == 0
    assert telemetry.packets == ()
    assert telemetry.error_code == "NO_PACKETS_RECEIVED"


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected_error"),
    (
        ("", 9, "FFPROBE_FAILED"),
        ("not-json", 0, "FFPROBE_INVALID_OUTPUT"),
        ('{"packets": []}', 0, "FFPROBE_NO_PACKETS"),
    ),
)
def test_nut_capture_reports_clear_ffprobe_errors(
    tmp_path: Path,
    stdout: str,
    returncode: int,
    expected_error: str,
) -> None:
    fake_ffmpeg = tmp_path / "no-live-stats-ffmpeg"
    _write_executable(
        fake_ffmpeg,
        """import pathlib
import sys

pathlib.Path(sys.argv[-1]).write_bytes(b"nut")
""",
    )
    fake_ffprobe = tmp_path / "failing-ffprobe"
    _write_executable(
        fake_ffprobe,
        f"""import sys

sys.stdout.write({stdout!r})
sys.stderr.write("fixture ffprobe diagnostic")
sys.exit({returncode})
""",
    )

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        ffprobe=str(fake_ffprobe),
        system="Linux",
    ).capture(
        make_request(duration_seconds=0.1),
        output_path=tmp_path / "failed-posthoc.nut",
    )

    assert telemetry.completed is False
    assert telemetry.error_code == expected_error
    assert telemetry.stderr_tail[-1] == "ffprobe: fixture ffprobe diagnostic"


def test_ffmpeg_capture_drains_streaming_fake_and_retains_early_negotiation(
    tmp_path: Path,
) -> None:
    fake_ffmpeg = tmp_path / "fake-ffmpeg"
    fake_ffmpeg.write_text(
        f"""#!{sys.executable}
import sys

sys.stderr.write(
    "  Stream #0:0: Video: mjpeg (Baseline), yuvj422p(pc), 640x480, 10 fps\\n"
)
for index in range(220):
    sys.stderr.write(f"diagnostic {{index:03d}}\\n")
sys.stderr.flush()

for line in (
    "0|0|1/10|100|K",
    "1|1|1/10|110|N",
    "2|2|1/10|120|N",
):
    sys.stdout.write(line + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )
    fake_ffmpeg.chmod(fake_ffmpeg.stat().st_mode | stat.S_IXUSR)

    telemetry = FFmpegCapture(
        ffmpeg=str(fake_ffmpeg),
        system="Linux",
    ).capture(make_request(duration_seconds=0.2))

    assert telemetry.returncode == 0
    assert telemetry.error_code is None
    assert telemetry.completed is True
    assert telemetry.command[0] == str(fake_ffmpeg)
    assert [packet.pts_seconds for packet in telemetry.packets] == [
        0.0,
        0.1,
        0.2,
    ]
    assert [packet.size_bytes for packet in telemetry.packets] == [
        100,
        110,
        120,
    ]
    assert telemetry.first_packet_observed_ns is not None
    assert telemetry.negotiated is not None
    assert telemetry.negotiated.codec == "mjpeg"
    assert telemetry.negotiated.pixel_format == "yuvj422p"
    assert (telemetry.negotiated.width, telemetry.negotiated.height) == (
        640,
        480,
    )
    assert telemetry.negotiated.reported_fps == pytest.approx(10)
    assert len(telemetry.stderr_tail) == 200
    assert telemetry.stderr_tail[-1] == "diagnostic 219"
