# Platform behavior and limitations

Linux and macOS expose different camera APIs. camprobe keeps their discovery and
probe behavior separate and uses explicit evidence states instead of forcing
fields into false cross-platform equivalence.

Ubuntu 26.04 and current macOS on Apple silicon, including M3, are the primary
compatibility targets. That target statement is not a substitute for recorded
hardware validation of a particular camera, driver, and connection topology.

## Support matrix

| Capability | Linux | macOS |
| --- | --- | --- |
| Camera listing | V4L2 device groups | FFmpeg AVFoundation device diagnostic |
| Capture selector | `/dev/videoN` or stable `/dev/v4l` symlink | AVFoundation numeric index for the current listing |
| Format/size/rate introspection | Detailed V4L2 hierarchy | Partial AVFoundation diagnostic ranges |
| Valid format + size + FPS relationship | Preserved where V4L2 reports it | Usually unknown from independent diagnostic lists |
| Camera controls | Read-only V4L2 control metadata | Unsupported by the current backend |
| Camera metadata | V4L2 query capabilities and platform metadata | `system_profiler` camera metadata |
| USB metadata/topology hints | Bus/platform metadata when exposed | Recursive `system_profiler` USB metadata |
| Empirical packet benchmark | FFmpeg video4linux2 | FFmpeg AVFoundation |
| Multi-camera benchmark | Concurrent FFmpeg inputs | Concurrent FFmpeg inputs |
| Hardware synchronization | Not provided | Not provided |

Availability can still be `UNKNOWN` or `FAILED` on either platform.

## Linux and V4L2

### Device identity and nodes

A single physical UVC camera can expose several `/dev/video*` nodes. Some nodes
carry video, some metadata, and some another interface. camprobe parses
`v4l2-ctl --list-devices` as groups, then uses effective `Device Caps` from
query-capability output to distinguish:

- video capture;
- metadata capture;
- streaming support;
- non-capture nodes.

Aggregate `Capabilities` is not authoritative for a selected node when
`Device Caps` is present.

`/dev/videoN` numbering can change after reconnect or reboot. Prefer
`/dev/v4l/by-id/...` when the system provides a stable identity, or
`/dev/v4l/by-path/...` when physical port location is the intended identity.
Reports should retain the selector and available physical/bus metadata.

### Capability enumeration

`v4l2-ctl --list-formats-ext` expresses a nested relationship:

```text
pixel format
└── frame size or size constraint
    └── frame interval or interval constraint
```

camprobe preserves that hierarchy. It does not create a Cartesian product of
formats, sizes, and FPS values. Stepwise and continuous ranges remain ranges;
the user must still select a concrete value for an empirical benchmark.

An advertised mode is not a measured mode. Drivers and firmware can reject a
combination at stream start or negotiate something else, so benchmark results
store both request and negotiated evidence.

### Controls

The V4L2 parser preserves control type, minimum, maximum, step, default, current
value, flags, and menu labels where `v4l2-ctl` prints them. List and probe paths
are read-only.

The current qualification path does not set controls. A future setter must be
explicitly enabled and restore original values on success, error, and interrupt.

### Permissions and contention

Common Linux failures include:

- the user is not allowed to open the video node;
- another application holds the camera exclusively;
- a selected node is metadata-only;
- the requested format alias is not accepted by the driver;
- a USB disconnect occurs during capture.

Distribution policy varies. Membership in a `video` group may be relevant, but
users should follow their operating system's device-access policy rather than
blindly changing permissions.

### USB interpretation

V4L2 bus information and platform metadata can help group interfaces and
identify topology. They do not directly measure:

- negotiated isochronous/bulk allocation;
- transaction overhead;
- host-controller scheduling;
- bus retries;
- live USB wire utilization.

Use simultaneous baseline comparisons to observe degradation. Do not infer the
exact physical cause from packet bitrate alone.

## macOS and AVFoundation

### Device selection

FFmpeg lists AVFoundation video devices by numeric index. Duplicate display names
are legal, so the index is the unambiguous selector for that listing. Indices are
not guaranteed stable across reconnects, reboots, permission changes, or device
addition/removal.

Run `camprobe list` again before qualification rather than treating a stored
index as a permanent hardware identifier. `system_profiler` may provide a unique
ID, model, location, connection type, or manufacturer, but correlating that
record with an AVFoundation index is not always reliable. Uncertain correlation
must remain `UNKNOWN`.

After resolving the user's index, camprobe uses the AVFoundation display name
for subsequent probe and capture processes when that name is unique and contains
no selector separator. This prevents an index reordering from silently opening a
different camera. Duplicate or ambiguous names must continue using the numeric
index and retain the instability warning.

### Capability limits

FFmpeg's AVFoundation diagnostics can expose:

- resolution with a discrete FPS or FPS range;
- a separate list of delivered pixel formats.

Those are independent within one diagnostic. They do not prove that each pixel
format works with every resolution and FPS value. camprobe therefore keeps
their provenance and association logically independent. For report-schema
compatibility, the same global delivered-format evidence is repeated in each
mode record and explicitly marked with an `UNKNOWN`
`pixel_format_mode_association`. The bounded automatic planner may combine
selected points only as `UNKNOWN` empirical trials. A validated clip proves
capture and container structure; `SUPPORTED` additionally requires sufficient
negotiated-mode evidence.

FFmpeg configures an AVFoundation native frame-rate range by matching the
requested value to that range's reported maximum. camprobe therefore retains
the complete minimum/maximum evidence but creates an automatic capture
candidate only for the maximum; it does not invent requestable intermediate
rates from the printed range.

FFmpeg validates the requested video size and frame rate before checking the
pixel format. When the initial mode-enumeration diagnostic therefore contains
modes but no pixel-format list, camprobe opens the smallest advertised mode for
a single frame. camprobe retains the pixel format from the negotiated input
stream; if FFmpeg rejects the requested `yuv420p`, camprobe instead retains the
fallback list FFmpeg prints. Repeating an invalid-size query with each pixel
format would not prove a format/mode association, so camprobe does not make
that claim.

The mode query enables FFmpeg's repeated-log output, and the parser also ignores
`Last message repeated N times` summaries without ending the mode section.
This preserves modes printed after repeated native format descriptions.

AVFoundation does not provide the current backend with Linux-equivalent UVC
control enumeration. Controls therefore remain `UNSUPPORTED` rather than empty
or guessed.

### Permissions

macOS can deny camera access before a device opens or can prompt on first use.
Grant camera permission to the terminal or application that launches camprobe
under:

```text
System Settings → Privacy & Security → Camera
```

Permission denial is different from “no devices” and is reported separately.

### Late-frame policy

FFmpeg's AVFoundation input defaults can drop late frames. camprobe explicitly
uses `-drop_late_frames 0` for the empirical packet path so the demuxer does not
intentionally hide late delivery. This can expose queuing or latency under load;
the policy is recorded in benchmark metadata.

### USB and built-in cameras

`system_profiler` camera and USB JSON is recursive and varies across macOS
versions and hardware. camprobe retains scalar metadata and topology paths
without assuming fixed nesting.

Not every camera is USB. A built-in or continuity camera may have no meaningful
USB record. Even for a USB webcam, name/location matching can be incomplete.
Link-speed text is a capability hint, not measured stream utilization.

## Shared FFmpeg behavior

Both capture paths require an FFmpeg build that supports:

- `-stats_mux_pre`;
- `-stats_mux_pre_fmt`;
- `-fps_mode passthrough`;
- the target platform input backend.

camprobe requires the feature exposed by typical FFmpeg 6+ builds and checks it
through `doctor`.

Manual capture output is packet copy to a null muxer. Automatic qualification
adds a shortened temporary NUT output to that same full-duration input and null
output. Neither path re-encodes video. This minimizes Python and codec work but
does not eliminate driver, FFmpeg, kernel, disk, scheduling, or pipe effects.
FFmpeg's input
diagnostic is parsed narrowly for negotiated codec, decoded pixel format,
dimensions, and rate evidence. A value labeled `fps` is retained as FFmpeg's
directly reported rate. A value labeled `tbr` is retained separately as a rate
hint with explicit provenance; it is not treated as a direct camera-rate
report. camprobe accepts that hint as positive rate evidence only when packet
PTS provide a consistent empirical rate. A known contradiction produces
`FAILED`; incomplete or inconclusive evidence remains `UNKNOWN`. A corroborated
effective-rate contradiction uses `DELIVERED_FPS_MISMATCH` rather than claiming
that `tbr` exposed the camera's internal negotiated rate.

Some FFmpeg versions expose `stats_mux_pre` but emit no stats for stream copy.
camprobe therefore also reads the PTS and packet size printed for the
full-duration muxer by FFmpeg's global `-debug_ts` path. A full-length NUT
output can still provide post-capture packet evidence through ffprobe. The
shortened automatic-validation prefix deliberately cannot replace a longer
metric window, so no prefix-only measurement is claimed for the full duration.

For raw AVFoundation frames, FFmpeg allocates each packet from the Core Video
pixel buffer's data size. Plane and row alignment can make that allocation
larger than the active image layout. The planner preserves the normal
format-specific theoretical payload metric, but uses a separate conservative
four-byte-per-pixel envelope plus margin when deciding whether the shortened
macOS raw validation prefix fits the configured budget.

## Multi-camera limitations

Concurrent qualification can reveal that Camera A behaves differently while
Camera B is active. It records:

- per-camera FPS, gaps, stalls, and observed packet payload;
- total observed packet payload;
- optional changes from individual baseline runs;
- approximate first host-observation offsets.

It does not establish:

- exposure synchronization;
- frame-number correspondence;
- a shared timestamp epoch;
- camera-clock drift;
- which USB controller or hub caused a slowdown;
- whether another physical port uses an independent controller.

True synchronization requires camera/trigger hardware and a timestamp path that
proves its clock semantics.

## Reproducibility checklist

For comparable runs, record or control:

- camera selector and stable identity metadata;
- camera firmware and driver;
- operating system and architecture;
- FFmpeg build;
- exact requested and negotiated mode;
- exposure, focus, white-balance, gain, and power-line settings where known;
- scene and lighting;
- cable, hub, port, and power arrangement;
- other cameras and USB devices;
- warm-up and measurement duration;
- CPU, thermal, and disk load.

The canonical report records much of the software context, but it cannot infer
all physical conditions.
