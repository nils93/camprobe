# camprobe

**Benchmark and qualify cameras for computer vision and multi-camera capture.**

camprobe is a Python command-line tool for discovering cameras, selecting a
bounded set of useful modes, and empirically checking whether those modes
actually deliver usable packet timing and throughput. One command can qualify
one camera or compare two cameras under concurrent load.

The project is aimed at engineers choosing cameras and capture modes for offline
computer-vision workflows, especially systems that will eventually record two
or more viewpoints at once.

> **Development status:** alpha. Linux and macOS are the target platforms, but
> camera drivers, FFmpeg builds, permissions, and USB topologies vary. Treat a
> report as evidence about the tested machine, camera, mode, lighting, and run,
> not as a universal camera specification.

The primary compatibility targets are Ubuntu 26.04 and contemporary macOS on
Apple silicon, including M3 systems. These are project targets, not a claim that
every release, camera, or topology has already been validated on that hardware.

## Why camprobe?

A product page saying “1080p60” does not establish that a camera can deliver
1920×1080 at 60 fps in every advertised format. A UVC device may expose several
video nodes, silently negotiate another mode, repeat or omit frames, or compete
with another camera on the same USB path. macOS and Linux also expose very
different levels of introspection.

camprobe keeps these questions separate:

- What did the device or driver advertise?
- What exact mode did the user request?
- What did FFmpeg report as negotiated?
- What packet timestamps and sizes were actually observed?
- Which facts are supported, unsupported, unknown, or failed?

It does not silently substitute a different capture mode.

## Current scope

- Read-only camera discovery and capability parsing for Linux V4L2 and macOS
  AVFoundation diagnostics.
- Preservation of valid format → size → frame-interval relationships on Linux,
  including discrete, stepwise, and continuous constraints.
- Read-only V4L2 control parsing, including ranges, defaults, current values,
  flags, and menu labels.
- Automatic, deterministic mode selection and qualification for one or two
  cameras.
- Short-lived NUT stream-copy clips with ffprobe packet/structure validation
  and immediate cleanup.
- Packet-level empirical capture through FFmpeg/ffprobe without decoding
  frames in Python.
- Requested-versus-negotiated mode verification.
- Actual FPS, interval statistics, jitter, late intervals, stalls, and estimated
  missing-frame slots.
- Observed packet-payload throughput with average, peak, and p95 one-second
  rates.
- Theoretical raw-payload estimates for known uncompressed pixel formats.
- Explicit decimal SI and binary IEC storage projections.
- Concurrent multi-camera qualification, with optional individual baselines.
- Versioned canonical JSON reports and transparent, profile-based
  recommendations.
- Optional process/system CPU and memory sampling through `psutil`.

camprobe does **not** currently perform computer-vision inference, hardware
synchronization, image-quality scoring, encoder comparisons, or production
recording. Manual benchmarks send copied packets to FFmpeg's null muxer.
Automatic qualification writes clips only to a private temporary workspace,
validates their container/stream structure, and deletes them after each trial.

## Requirements

- Python 3.11 or newer
- FFmpeg and ffprobe
- An FFmpeg build exposing `-stats_mux_pre` and `-stats_mux_pre_fmt` (normally
  FFmpeg 6 or newer)
- Linux: `v4l2-ctl` from `v4l-utils` is required by automatic qualification
  and detailed capability/control introspection; explicit manual FFmpeg
  benchmarks can run without it
- macOS: camera permission for the terminal or application running camprobe

The Python core has no mandatory third-party runtime package. `psutil` is an
optional extra.

## Installation

Clone the repository and install it into a virtual environment:

```console
git clone https://github.com/nils93/camprobe.git
cd camprobe
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e .
```

For optional CPU/RSS monitoring:

```console
python -m pip install -e '.[system]'
```

On Ubuntu, install the external tools with the distribution package manager:

```console
sudo apt update
sudo apt install ffmpeg v4l-utils python3-venv
```

On macOS with Homebrew:

```console
brew install python@3.11 ffmpeg
python3.11 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[system]'
```

Run dependency diagnostics before opening a camera:

```console
camprobe doctor
```

The diagnostic checks capabilities, including `stats_mux_pre`; it does not rely
only on a parsed FFmpeg version number.

## Command-line workflow

The primary workflow automatically selects sensible modes and writes one JSON
report. When exactly the requested number of cameras is visible:

```console
camprobe auto --cameras 1
camprobe auto --cameras 2
```

When the machine exposes additional cameras, pass explicit selectors:

```console
camprobe auto /dev/video2 --cameras 1
camprobe auto /dev/video2 /dev/video4 \
  --cameras 2 \
  --clip-duration 10s \
  --max-modes 8 \
  --note "normal room light; subject walking"
```

By default, automatic selection targets exact 720p, 1080p, 1440p/QHD, and
2160p/4K UHD modes. It prioritizes advertised 30 FPS combinations, adds
advertised 60 FPS at 720p and 1080p, and uses remaining slots for useful format
comparisons. In this project, the `2k` alias means 2560×1440 QHD. Override the
matrix with `--resolutions`, or use `--resolutions all` for the previous broad
candidate selection:

```console
camprobe auto "UGREEN Camera 4K" \
  --resolutions 720p,1080p,2k,4k \
  --clip-duration 10s
```

Each automatic benchmark is 10–30 seconds in total, including warm-up. From
that same camera input, only a one-second prefix is stream-copied to a temporary
NUT file by default. The file is structurally inspected with ffprobe and
deleted; only measurements and cleanup evidence remain in JSON. See
[Automatic qualification](docs/automatic-qualification.md) for the selection,
two-camera, storage-budget, and cleanup policies.

For manual control, start with read-only discovery and probing:

```console
camprobe list
camprobe probe /dev/video2
```

For a local terminal-assisted selection:

```console
camprobe list --interactive
```

On macOS, use the AVFoundation index printed by `list`:

```console
camprobe probe 0
```

Benchmark one exact mode:

```console
camprobe benchmark /dev/video2 \
  --width 1920 \
  --height 1080 \
  --fps 30 \
  --pixel-format MJPG \
  --duration 30 \
  --warmup 1
```

Fractional rates are represented exactly where the platform exposes them:

```console
camprobe benchmark /dev/video2 \
  --width 1920 --height 1080 \
  --fps 30000/1001 \
  --pixel-format MJPG \
  --duration 30
```

Exercise two cameras concurrently and optionally compare them with individual
baseline runs:

```console
camprobe stress /dev/video2 /dev/video4 \
  --width 1280 \
  --height 720 \
  --fps 30 \
  --pixel-format MJPG \
  --duration 300 \
  --baseline
```

Inspect and recommend from a saved report:

```console
camprobe show results/20260726T210000Z_benchmark_ab12cd34/report.json
camprobe recommend results/20260726T210000Z_benchmark_ab12cd34/report.json \
  --profile motion-cv
camprobe recommend results/20260726T210000Z_benchmark_ab12cd34/report.json \
  --profile motion-cv \
  --config camera-config.json
```

Recommendation profiles are `motion-cv`, `static-cv`, `low-bandwidth`, and
`multi-camera`. They use documented lexicographic priorities rather than one
opaque score. Exported configuration is JSON, recorder-neutral, and written
with no-overwrite semantics.

Render benchmark rows from several reports side by side:

```console
camprobe compare results/run-a/report.json results/run-b/report.json
```

Durations accept seconds by default or an `s`, `m`, or `h` suffix, such as
`30s`, `5m`, or `1h`. Warm-up values are expressed in seconds.

Run `camprobe COMMAND --help` for the authoritative options supported by the
installed version.

## Example result shape

The following is illustrative output structure, not a hardware test result:

```text
Requested:             MJPG 1920x1080 @ 30 fps
Negotiated:            mjpeg 1920x1080 @ 30 fps
Status:                SUPPORTED
Actual FPS:            29.97
Mean interval:         33.37 ms
P95 / P99 interval:    34.10 / 36.20 ms
Estimated missing:     1
Observed payload:      18.4 MB/s
Observed payload p95:  20.1 MB/s
Projected storage:     66.2 GB/hour (61.7 GiB/hour)
```

Actual reports retain the requested mode, negotiated evidence, timestamp
semantics, measurement definitions, tool versions, warnings, and errors.

## Interpreting formats correctly

Three different concepts must not be collapsed into one field:

1. **Camera input or transport format** — for example V4L2 `MJPG`, `YUYV`, or
   `H264`.
2. **Decoded pixel format** — for example `yuvj422p`, when FFmpeg reports the
   representation produced after decoding.
3. **Recording output codec and container** — for example H.264 in Matroska.

On Linux, `--pixel-format` is the requested V4L2 input format/FourCC (with
known FFmpeg aliases). On macOS it is the AVFoundation delivered pixel format;
the native camera transport subtype normally remains unknown.

The manual benchmark uses `-c:v copy` and a null output. Automatic qualification
keeps the full-duration null output and adds a shortened temporary NUT output
from the same input. Neither workflow measures a recording encoder or a
production output-file bitrate. Copying an MJPEG stream avoids additional
re-encoding loss, but it does not make the camera's already compressed MJPEG
lossless.

## Measurement boundaries

- Packet PTS values come through the active FFmpeg input backend. Their original
  clock and capture-time meaning are driver/backend dependent.
- Host observation timestamps exist only when Python receives live FFmpeg
  packet-stat lines. Post-capture ffprobe packet evidence has no host timestamp.
  Neither source represents sensor exposure time.
- “Estimated missing frames” is a timestamp-slot estimate, not a camera or
  driver drop counter.
- Packet sizes describe delivered demuxed payload. They exclude USB transaction
  overhead and do not measure USB wire rate.
- Storage projections are based on observed camera-input payload, not a future
  recording file with container or encoder overhead.
- AVFoundation may expose mode ranges and pixel formats as separate lists. That
  does not prove every combination is valid; automatic cross-list candidates
  remain `UNKNOWN` until their short capture succeeds with sufficient mode
  evidence.
- AVFoundation raw packet allocation can exceed active image bytes. Automatic
  storage planning therefore uses a conservative macOS-specific envelope while
  reporting the format-specific theoretical payload separately.
- Concurrent process launch and first-observed offsets do not synchronize
  independent cameras.
- A mode can behave differently under other lighting, exposure, hub, thermal,
  CPU, disk, or multi-camera conditions.
- The current capture path accumulates packet telemetry during a run; memory use
  therefore grows with duration and FPS until periodic streaming aggregation is
  implemented.

See [Metric definitions](docs/metrics.md) and
[Platform behavior](docs/platforms.md) before using results for procurement or
system design.

## Evidence states

Every platform-dependent fact uses one of four states:

- `SUPPORTED`: the value was positively established.
- `UNSUPPORTED`: the platform/backend definitively does not provide it.
- `UNKNOWN`: camprobe could not establish the value.
- `FAILED`: an attempted operation failed.

`UNKNOWN` is intentional. camprobe does not replace missing evidence with a
guess.

## Reports

JSON is the canonical report format. Reports use a versioned schema, currently
`1.0.0`, include reproducibility metadata, and reject non-finite numeric values.
Default result paths are unique and existing files are never silently
overwritten.

`auto`, `benchmark`, and `stress` always persist a report, using `results/` when
`--output` is omitted. `probe` writes a report only when `--output` is supplied.
`--json` controls stdout presentation and does not disable report persistence.

The schema is shipped at
`src/camprobe/schemas/report-v1.schema.json`.

## Architecture

Python orchestrates native camera tools while pure functions handle parsing and
metrics. Platform-specific discovery is kept behind a small backend protocol;
capture, analysis, reporting, and recommendation code remain platform-neutral.
Subprocesses receive argument lists rather than shell command strings and run
with a deterministic locale.

See [Architecture](docs/architecture.md) for the module and data-flow design.

## Deliberate additions for measurement integrity

Several safeguards go beyond a minimal camera benchmark:

- `doctor` checks the required FFmpeg feature, not merely executable presence.
- A configurable warm-up interval is excluded using packet PTS rather than an
  assumed frame count.
- Negotiated-mode mismatch is a failed benchmark, never a silent fallback.
- Startup, stream-stall, wall-clock, and interrupt handling bound FFmpeg
  subprocesses.
- Multi-camera runs can compare concurrent results with per-camera baselines.
- Reports record metric semantics and distinguish packet payload from USB
  traffic.
- Recommendations expose eligibility and priority ordering instead of hiding
  trade-offs in one score.
- Collision-safe report writing protects earlier qualification evidence.

## Roadmap

- Broader real-hardware validation across UVC cameras, FFmpeg releases, Linux
  drivers, Apple silicon, hubs, and multi-controller systems.
- Stronger stable-device identity and USB topology correlation.
- Long-duration streaming aggregation without retaining every packet.
- Optional retained diagnostic samples; automatic clips remain temporary.
- Recording encoder benchmarks for H.264, HEVC, and FFV1, clearly separated from
  camera-input measurements.
- Calibrated image, exposure, low-light, motion, and duplicate-frame diagnostics.
- Control transaction support with explicit opt-in and reliable restoration.
- CSV comparison export and richer human-readable tables.
- Optional native timestamp backends where they materially improve provenance.

## Development

Fixture-based parser and metric tests do not require a camera. Hardware tests
must remain separate and opt-in. See [Development](docs/development.md) for the
environment, checks, fixtures, and contribution rules.

## License

MIT
