# Automatic qualification

`camprobe auto` is the primary workflow for qualifying one or two cameras. It
discovers capabilities, selects a bounded set of useful computer-vision modes,
runs a 10–30-second benchmark for every trial, preserves a short prefix as a
temporary validation clip, writes the measurements to one JSON report, and
deletes the clips.

## Basic use

When exactly one camera is visible:

```console
camprobe auto --cameras 1
```

When exactly two cameras are visible:

```console
camprobe auto --cameras 2
```

If the host exposes additional cameras, including a built-in Mac camera, pass
the intended selectors explicitly:

```console
camprobe auto 1 --cameras 1
camprobe auto /dev/video2 /dev/video4 --cameras 2
```

Use `camprobe list` to obtain the selectors. Automatic selection deliberately
fails when more cameras are visible than requested; silently choosing the first
device could qualify the wrong hardware.

Every benchmark is 10 seconds by default. The configured total, including
warm-up, must remain between 10 and 30 seconds. Only the first second is written
to the temporary validation clip by default:

```console
camprobe auto /dev/video2 \
  --cameras 1 \
  --clip-duration 20s \
  --warmup 1s \
  --validation-duration 1s \
  --max-modes 8 \
  --note "normal room light; person walking across the frame"
```

## Test scene

A static room is sufficient for transport-level qualification: mode
negotiation, packet timing, delivered rate, payload, temporary-file structure,
and cleanup do not depend on recognizing scene content. Ordinary motion is
still recommended when the intended workload contains motion because exposure,
compression, and payload behavior can change with the scene.

camprobe does not decode or grade image content in this workflow. It therefore
does not score sharpness, exposure, repeated images, or visual motion quality.
Record the conditions with `--note` so reports from different runs remain
interpretable.

## Candidate policy

The default automatic policy is deterministic and bounded. It tests this exact
standard-resolution profile when the camera advertises the combinations:

- 1280×720 at 30 and 60 FPS;
- 1920×1080 at 30 and 60 FPS;
- 2560×1440 QHD at 30 FPS;
- 3840×2160 4K UHD at 30 FPS.

Only advertised rates are requested. Rates close to the broadcast variants
29.97 and 59.94 remain exact rational values in the report. Native 3, 5, or
15 FPS modes are not substituted into this default matrix. Likewise,
1280×1024, 2048×1536, and similar dimensions are not treated as replacements
for a missing 16:9 target.

For this command, `1440p`, `qhd`, and the colloquial `2k` alias all mean
2560×1440. `2160p`, `uhd`, and `4k` mean 3840×2160. Custom exact dimensions are
also accepted:

```console
camprobe auto DEVICE --resolutions 720p,1080p,1440p,2160p
camprobe auto DEVICE --resolutions 1920x1080,3840x2160
camprobe auto DEVICE --resolutions all
```

`--resolutions all` restores the broad compatibility/detail/motion selection.
There is no silent fallback to legacy resolutions when a standard target is
missing. Missing targets, FPS gaps, budget skips, and selection-limit gaps are
reported separately in JSON and as warnings.

Within the default profile, resolution coverage is selected before format
diversity. A format with the broadest useful matrix coverage is used first
(NV12 for the tested UGREEN camera); remaining slots compare the next useful
format, such as YUYV422. `--max-modes` defaults to eight per camera and can be
set from 1 through 20. A smaller explicit cap is honored, but the run is marked
partial and reports which target resolutions or advertised matrix FPS points
were not covered.

The complete advertised capabilities remain in the report even when only a
subset is empirically tested.

On Linux, discrete candidates retain the V4L2 format → size → frame-interval
hierarchy. Stepwise and continuous ranges are sampled only at standard,
in-range, step-aligned anchors. Derived range points are identified as such.

On macOS, FFmpeg's AVFoundation diagnostic commonly exposes resolution/FPS
ranges and delivered pixel formats separately. camprobe retains that separation
in capability evidence, then creates only a bounded set of cross-list
combinations as explicitly `UNKNOWN` empirical trials. The real capture and its
negotiated-mode evidence must establish each requested combination.
FFmpeg selects an AVFoundation native frame-rate range by its reported maximum,
so the automatic planner requests only that maximum while preserving the full
minimum/maximum range as capability evidence.

If FFmpeg prints modes but no pixel-format list, camprobe performs a one-frame
preflight at the smallest advertised mode. It records the actual negotiated
input format or obtains the fallback-format list emitted when AVFoundation
rejects the requested `yuv420p`. No preflight video is retained, and the result
is not treated as proof that every mode works with every listed output format.

Large raw validation prefixes are filtered against the documented per-clip
temporary-storage budget before capture. The normal 10–30-second benchmark is
sent to a null output and does not consume that file budget. A runtime size
watchdog also terminates a recording that grows past the limit. A budget skip
is not a camera failure.

The report keeps the format-specific theoretical raw payload separate from the
storage budget estimate. On AVFoundation, FFmpeg sizes raw packets from the
Core Video pixel-buffer allocation, which can be larger than the active image
bytes because of plane and row alignment. The macOS planner therefore uses a
conservative four-byte-per-pixel storage envelope plus the normal margin for
raw temporary prefixes. At the one-second default this permits common 1440p
and 4K30 modes without retaining multi-gigabyte 10-second raw files. The runtime
watchdog remains an independent hard limit.

## One-camera run

The camera is probed once. Selected candidates are then tested sequentially so
only one mode owns the device at a time. A failed mode is recorded and later
candidates continue unless the failure prevents further access.

Existing timing, payload-rate, storage, and recommendation calculations are
used unchanged. Per-packet samples are aggregated rather than retained in the
automatic report, which keeps multi-mode JSON files reasonably sized.

A completed packet measurement does not automatically make the mode
`SUPPORTED`. FFmpeg may omit a directly reported rate and print only a `tbr`
rate hint. camprobe records that hint and its provenance, then uses it
positively only when packet PTS provide a consistent empirical rate. Known
contradictions produce `FAILED`; incomplete negotiated-mode evidence remains
`UNKNOWN`.

A corroborated effective-rate contradiction is reported as
`DELIVERED_FPS_MISMATCH`, separately from a directly observed
`MODE_NEGOTIATION_MISMATCH`. Clip validation can still succeed in either case:
it proves that the temporary file was readable and had the expected structure
and duration, not that the requested rate was delivered.

## Two-camera run

Both cameras are first qualified individually. These runs form the single-camera
baseline. camprobe then selects at most three useful concurrent rounds, covering
balanced, detail, and motion roles where successful candidates permit it.

Exact or compatible common modes are preferred. If different camera models
share no useful exact mode, a bounded heterogeneous pair can still test their
recommended individual modes under simultaneous load. Candidate lists are
never multiplied into every possible pair.

Pair evaluation considers both cameras together. Eligibility requires both
benchmarks to be `SUPPORTED` and both temporary clips to validate and be
deleted. Ranking uses the worse camera's stability and delivered rate together
with combined payload, so one strong camera cannot hide one weak camera.
Existing per-camera recommendation categories remain in the report.

Host-observed start offsets are included only when FFmpeg emits live packet
evidence. Post-capture ffprobe evidence has no host timestamp, and independent
webcams are never declared synchronized.

## Temporary clips

Each trial uses one FFmpeg input and two stream-copy outputs. The full-duration
null output produces packet telemetry; the temporary NUT output stops after the
configured validation prefix:

```text
camera input ─┬→ full benchmark → packet telemetry → null output
              └→ short prefix   → temporary .nut → ffprobe validation → delete
```

Both outputs come from the same camera-open operation; the camera is not opened
a second time for validation. There is no additional video encoding. After
capture, ffprobe checks that the file contains packets and a structurally
readable video stream. This is packet, container, and stream-metadata
validation, not full decoding, image-quality analysis, proof that every frame
is visually intact, or proof that every requested mode property was negotiated.

The report retains:

- configured benchmark, measurement, and validation-prefix durations;
- bytes written;
- ffprobe container and stream evidence;
- whether cleanup completed;
- `retained: false`.

It never stores the temporary path. The file is unlinked immediately after
inspection, and the private workspace is removed when the run exits normally
or raises a handled exception. This is ordinary filesystem deletion, not secure
erasure. A forced `SIGKILL`, kernel crash, or power loss can prevent application
cleanup; operating-system temporary-directory policies remain the final
fallback.

## Output

One automatic run produces one collision-safe JSON report. In addition to the
normal `devices`, `capability_probes`, `benchmarks`, and `recommendations`
sections, it contains a `qualification` section with:

- policy version and limits;
- selected candidates and selection reasons;
- individual and concurrent trial identifiers;
- temporary recording validation and cleanup evidence;
- supported, partial, failed, and skipped counts;
- per-camera and pair recommendations;
- warnings and actionable errors.

Temporary clips are not listed as persistent artifacts.

## Qualification status

The overall status keeps benchmark evidence separate from temporary-file
lifecycle evidence:

- `completed` requires the required benchmarks to be `SUPPORTED`, the temporary
  clips to validate, cleanup to succeed, and the planned one- or two-camera
  coverage to be present;
- `partial` means useful evidence was collected but the full completion
  conditions were not met;
- `failed` means neither the completion nor partial-evidence conditions were
  met; diagnostic observations can still remain in the report.

In particular, a run with only `UNKNOWN` benchmarks is `partial`, not
`completed`, when at least one benchmark still contains complete timing and
payload metrics and its temporary clip was validated and deleted. The report
keeps the unknown benchmark count, measured values, validation result, and
cleanup result separate. Clip success preserves useful evidence without
claiming that the requested mode was positively verified. Such an `UNKNOWN`
benchmark is retained for inspection but is not eligible for a mode or pair
recommendation. A known mode contradiction remains `FAILED` even if metrics and
a valid deleted clip are available.
