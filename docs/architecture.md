# Architecture

camprobe is an orchestration application, not a new video stack. Mature native
tools negotiate and transport camera data; Python provides safe process
management, platform adapters, auditable calculations, reporting, and policy.

## Design goals

- Preserve evidence instead of filling gaps with guesses.
- Keep advertised capabilities separate from empirical benchmark results.
- Represent an explicit format, width, height, and frame rate as one mode.
- Verify the negotiated mode and fail on a known mismatch.
- Keep platform-specific discovery outside generic capture and metrics code.
- Avoid decoding frames in Python when timestamps and packet sizes are enough.
- Make calculations independently testable without camera hardware.
- Retain enough provenance for a later implementation to reinterpret a report.

The current implementation is deliberately not a CV pipeline, production
recorder, camera control daemon, or synchronization system. Automatic
qualification creates only short-lived diagnostic recordings.

## Data flow

```mermaid
flowchart LR
    A[Platform discovery] --> B[DeviceRecord and ProbeResult]
    B --> P[Bounded qualification plan]
    P --> C[Explicit CaptureRequest]
    C --> D[FFmpeg input adapter]
    D --> E[Full-duration null output and PacketSample stream]
    D --> T[Short temporary NUT prefix]
    T --> V[ffprobe structure check]
    V --> X[Delete clip]
    E --> F[Timing and throughput metrics]
    C --> G[Requested versus negotiated check]
    F --> H[BenchmarkResult]
    G --> H
    H --> I[Versioned JSON report]
    I --> J[Transparent recommendation]
```

Discovery says what a platform advertises. Only the capture path says what a
requested mode delivered during one run.

## Module boundaries

### Domain and serialization

`camprobe.models` contains immutable typed models shared by the rest of the
application:

- `Rational` keeps rates such as `30000/1001` exact.
- `CaptureRequest` and `CaptureMode` keep mode components together.
- `PacketSample` records PTS, packet size, keyframe evidence, and an optional
  host observation time.
- `Evidence[T]` attaches `SUPPORTED`, `UNSUPPORTED`, `UNKNOWN`, or `FAILED`
  semantics to platform-dependent values.
- `BenchmarkResult` is the capture-to-report envelope.
- `to_json_value` and `canonical_json` reject non-finite values and serialize
  dataclasses deterministically.

These models contain no subprocess or platform knowledge.

### Safe external-tool boundary

`camprobe.runner` provides a mockable `CommandRunner` protocol and a
`SubprocessRunner`. Commands are always argument sequences; shell interpolation
is not used. The runner:

- supplies a deterministic `C` locale;
- captures UTF-8 output with replacement for malformed bytes;
- uses explicit timeouts;
- converts missing tools and timeouts into actionable application errors.

`camprobe.dependencies` resolves FFmpeg, ffprobe, and Linux `v4l2-ctl`. It also
checks whether FFmpeg exposes `stats_mux_pre`, because feature detection is more
reliable than assuming every vendor build matches a version label.

### Platform discovery and parsers

`camprobe.devices.base` defines the small backend protocol:

```python
class DeviceBackend(Protocol):
    name: str

    def list_devices(self) -> tuple[DeviceRecord, ...]: ...
    def probe(self, identifier: str) -> ProbeResult: ...
```

Linux and macOS adapters can evolve independently behind this boundary.

The parser modules are pure and fixture-testable:

- `camprobe.parsers.v4l2` parses device groups, query capabilities, valid nested
  format/size/interval constraints, and read-only controls.
- `camprobe.parsers.avfoundation` parses FFmpeg's device and partial capability
  diagnostics while preserving independent mode and pixel-format evidence;
  only the qualification planner creates bounded `UNKNOWN` empirical trials.
- `camprobe.parsers.system_profiler` extracts camera and USB metadata from
  recursive macOS JSON without assuming a fixed nesting depth.

Unknown sections are tolerated. Stepwise and continuous constraints remain
constraints; they are not expanded into invented discrete modes.

### Capture

`camprobe.capture.inputs` translates a `CaptureRequest` into platform-specific
FFmpeg input arguments:

- Linux uses the `video4linux2` input and validates `/dev/videoN`,
  `/dev/v4l/by-id/...`, or `/dev/v4l/by-path/...` selectors.
- macOS uses `avfoundation`, a video-only selector, and disables
  `drop_late_frames` so the input backend does not intentionally hide late
  delivery from the measurement.

The telemetry command is equivalent in shape to:

```console
ffmpeg INPUT \
  -map 0:v:0 -an -sn -dn \
  -c:v copy -fps_mode passthrough \
  -stats_mux_pre pipe:1 \
  -stats_mux_pre_fmt '{n}|{pts}|{tb}|{size}|{key}' \
  -f null -
```

The real command also applies the requested duration and platform input
options. It does not use `-r`, an FPS filter, or video decoding. One stats line
is converted to one `PacketSample`. Automatic qualification keeps the
full-duration null output and adds a second, shortened NUT output from the same
input. `stats_mux_pre` is the preferred live source. FFmpeg 8.1 does not emit
those lines for stream copy, so camprobe also parses `-debug_ts` evidence from
the full-duration muxer output. The short validation clip is never substituted
for the longer metric window. File growth and full-output packet observations
supply liveness.

`FFmpegCapture` reads stdout and stderr concurrently so neither pipe can
deadlock. It maintains:

- an eight-second startup deadline;
- an activity-stall watchdog of `max(2 seconds, 5 / requested_fps)`, using
  live packet stats or temporary-file growth;
- a wall deadline of requested capture duration plus eight seconds;
- graceful `SIGINT`, then `SIGTERM`, then `SIGKILL` escalation;
- bounded diagnostic stderr retention.

The exact watchdog constants are implementation policy, not camera timing
metrics.

### Benchmark orchestration

`camprobe.benchmarking.single.run_benchmark`:

1. adds the requested warm-up time to the FFmpeg run;
2. removes warm-up packets by PTS;
3. parses FFmpeg's input stream diagnostic as negotiated evidence, preserving
   direct `fps` reports separately from provenance-tagged `tbr` hints;
4. checks requested dimensions, format aliases, and rate tolerance, using a
   `tbr` hint positively only when a consistent packet-PTS rate corroborates it;
5. calculates timing, payload, raw-theory, and storage metrics;
6. records methods, timestamp semantics, resource monitoring, and errors;
7. returns one `BenchmarkResult`.

A positively detected mode mismatch or contradiction produces `FAILED`. If the
negotiated mode cannot be established from complete evidence, the result is
`UNKNOWN`; it is not silently marked as a successful match. Timing and payload
metrics, and even a valid temporary clip, may coexist with that `UNKNOWN`
status: they prove that packets were captured, not that every requested mode
property was positively verified.

Rate evidence has one additional qualification outcome. A `tbr` hint and
packet-PTS rate that agree with each other but contradict the request produce
`FAILED / DELIVERED_FPS_MISMATCH` while negotiated-rate evidence remains
`UNKNOWN`. This intentionally avoids claiming that an effective-rate shortfall
proves how AVFoundation or the camera negotiated internally.

`camprobe.benchmarking.multi.run_multi_camera` starts independent benchmark
workers behind a thread barrier. It can run individual baselines first and
reports per-camera differences in actual FPS, observed payload rate, and
estimated missing-frame slots.

The barrier coordinates process launch. It does not synchronize cameras,
exposure, frames, or clocks.

### Automatic qualification

`camprobe.qualification` turns capability evidence into a deterministic,
bounded plan:

- Linux candidates follow the nested V4L2 format/size/interval hierarchy.
- Standard points sampled from ranges retain range provenance.
- macOS resolution/FPS and delivered-pixel-format combinations remain
  `UNKNOWN` empirical trials until capture and negotiated-mode evidence
  establish them.
- Balanced, detail, motion, format-diversity, and compatibility roles limit the
  plan to a configured maximum.
- Format-specific theoretical raw size remains reportable measurement
  evidence.
- A separate storage estimate filters modes that would exceed the temporary
  budget. AVFoundation raw candidates use a conservative four-byte-per-pixel
  envelope because Core Video buffer allocation can exceed active image bytes.

One-camera plans run selected modes sequentially. Two-camera plans first collect
individual baselines and then run at most three compatible or deliberately
heterogeneous pairs. Pair ranking uses both results and the worse camera's
stability; it cannot promote one camera while hiding failure of the other.

Each trial writes a short prefix to a private NUT stream-copy file while the
same input continues through the full telemetry output. ffprobe confirms the
prefix's container and stream structure, after which the file is deleted. The
report contains validation and cleanup evidence, never the temporary path. See
[automatic-qualification.md](automatic-qualification.md).

Qualification completion is stricter than capture usefulness. `completed`
requires the required benchmark results to be `SUPPORTED` and their temporary
clips to be validated and deleted. A run whose benchmarks are all `UNKNOWN` can
still be `partial` when at least one benchmark has complete timing and payload
metrics and its clip was validated and deleted. It is never promoted to
`completed` merely because recording and cleanup succeeded.

### Metrics

`camprobe.metrics` is platform-independent:

- `timing` operates on ordered packet PTS values.
- `throughput` operates on packet byte counts and explicit measurement windows.
- `storage` provides decimal SI and binary IEC projections.

The modules use only the Python standard library. Definitions are specified in
[metrics.md](metrics.md).

### Reporting

`camprobe.reporting.json_report` builds report schema `1.0.0`, records system
and dependency metadata, and performs strict JSON conversion. Automatic reports
add a compatible `qualification` object containing the policy, plan, trials,
temporary-clip evidence, and pair recommendation. Default output directories
contain a UTC timestamp, command slug, and report ID. File creation uses
exclusive semantics and does not overwrite prior evidence.

The JSON Schema is packaged at
`src/camprobe/schemas/report-v1.schema.json`.

### Recommendations

`camprobe.recommend` considers only benchmark entries with timing and throughput
data. It first identifies a preferred stable pool:

- no detected stalls;
- actual/requested FPS ratio at least 0.95;
- estimated missing ratio no more than 1%.

It then applies a documented lexicographic ordering for the selected profile.
Separate categories expose image detail, temporal resolution, bandwidth
efficiency, stability, and storage efficiency. There is no opaque aggregate
score.

Automatic qualification applies an additional gate: only `SUPPORTED`
benchmarks with validated and deleted temporary clips are recommendation
candidates. An `UNKNOWN` benchmark can make the overall run `partial`, but is
not presented as a positively qualified mode.

## Evidence and failure semantics

The four evidence states have intentionally different meanings:

| State | Meaning |
| --- | --- |
| `SUPPORTED` | The operation established a usable value. |
| `UNSUPPORTED` | The platform/backend definitively lacks the feature. |
| `UNKNOWN` | Available evidence cannot establish the fact, even if related observations succeeded. |
| `FAILED` | An attempted operation failed or known evidence contradicts the requested fact. |

This distinction propagates from platform probes into reports. A missing macOS
control API, an uncorrelated USB device, and a permission-denied operation are
not the same outcome.

## Format vocabulary

The architecture keeps these fields independent:

- **Input/transport format:** what the camera or capture API delivers, such as
  MJPEG, H.264, or YUYV.
- **Decoded pixel format:** a decoded image representation reported by FFmpeg,
  such as `yuvj422p`.
- **Recording codec/container:** a future output choice such as H.264 in
  Matroska.

Packet-copy benchmarking does not evaluate recording encoders. Packet payload
also does not equal USB wire traffic.

## Extension points

New functionality should follow existing boundaries:

- Add platform commands and correlation logic inside a `DeviceBackend`.
- Add tolerant text/JSON parsing as pure parser functions with recorded
  fixtures.
- Add a capture backend behind the `CaptureProvider` protocol.
- Add metrics as pure functions accepting immutable samples and returning typed
  dataclasses.
- Version the report schema before making an incompatible JSON change.
- Add recommendation profiles by defining eligibility and lexicographic
  priorities explicitly.

Image metrics should sample only the frames they require. They should not force
the packet timing path to decode every frame.

## Security and lifecycle

- No `shell=True` or concatenated command strings.
- Linux device selectors are constrained before reaching FFmpeg.
- Capture subprocesses run in their own process group.
- Ctrl+C and watchdog termination release FFmpeg in stages.
- Reports use exclusive file creation.
- Basic probing is read-only; camera controls are not changed.

Any future control-setting feature must be explicit, snapshot original values,
restore them on normal exit and interruption, and report restoration failure.

## Known architectural limits

- FFmpeg diagnostic text is not a stable machine API; parsing is deliberately
  narrow and records uncertainty.
- FFmpeg's `tbr` token is only a rate hint. It needs consistent packet-PTS
  evidence before camprobe uses it as a positive negotiated-rate match.
- Live `stats_mux_pre`/`debug_ts` and post-capture ffprobe evidence describe
  muxed packets, not sensor exposure events or USB transactions.
- Treating one input packet as one delivered frame is reasonable for common
  raw/MJPEG camera streams but may be invalid for some inter-frame codecs.
- Long runs need periodic aggregation to avoid retaining unbounded packet
  arrays.
- AVFoundation does not expose the same detailed device controls and valid mode
  combinations as V4L2.
- Independent camera clocks are not proven to share an epoch or rate.
