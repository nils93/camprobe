# Metric definitions

This document defines what camprobe calculates and, equally importantly, what
the values do not prove. Field names refer to the canonical JSON representation.

## Input observations

The packet telemetry path emits ordered `PacketSample` values:

| Field | Unit | Meaning |
| --- | --- | --- |
| `pts_seconds` | seconds | FFmpeg packet presentation timestamp converted using its time base |
| `size_bytes` | bytes | Packet payload size reported before the null muxer |
| `keyframe` | boolean/unknown | FFmpeg packet keyframe flag |
| `host_observed_ns` | monotonic nanoseconds/unknown | Time Python parsed the FFmpeg pipe line |

Packet PTS is the timing source used for single-camera interval metrics. Its
upstream origin is backend and driver dependent. `host_observed_ns` includes
subprocess and pipe buffering and is not a frame-arrival or exposure timestamp.

The benchmark assumes one capture-device packet represents one delivered frame.
That assumption commonly holds for raw and MJPEG camera input, but some
inter-frame codecs can packetize data differently. Reports retain this caveat.

## Warm-up and measurement window

The requested benchmark duration excludes warm-up. FFmpeg runs for:

```text
requested measurement duration + warm-up duration
```

If the first packet PTS is `t0`, packets are retained for metrics when their PTS
falls in:

```text
[t0 + warmup, t0 + warmup + requested_duration]
```

For throughput, the effective window is the smaller of the requested duration
and the observed packet span plus one requested frame period, with a minimum of
one frame period. This accounts for the time represented by the final packet
without projecting beyond the requested measurement.

## Timing

Let:

- `n` be the number of retained packet samples;
- `t_i` be packet PTS in capture order;
- `Δ_i = t_i - t_(i-1)` be each interval;
- `F` be requested FPS;
- `T = 1 / F` be the requested frame period.

Timestamps must be finite and strictly increasing. A discontinuity makes timing
metrics unavailable rather than silently sorting or repairing the series.

### Duration

For at least two packets:

```text
duration_seconds = t_(n-1) - t_0
```

For zero or one packet, duration is zero.

### Actual FPS

For at least two packets:

```text
actual_fps = (n - 1) / (t_(n-1) - t_0)
```

This avoids counting `n` frames across only `n - 1` intervals. For fewer than
two packets, `actual_fps` is unknown (`null`).

`actual_fps` is an empirical delivered-rate measurement from packet PTS. It is
not the same field as a rate printed in FFmpeg's input-stream diagnostic:

- a value followed by `fps` is retained as FFmpeg's directly reported rate;
- a value followed by `tbr` is retained separately as a rate hint, together
  with that provenance.

FFmpeg's `tbr` value is not by itself positive proof of the negotiated camera
rate. camprobe uses it for a positive rate match only when the packet-PTS rate
is available and agrees with the hint within the documented tolerance.

### Interval statistics

camprobe reports:

- arithmetic mean;
- median;
- population standard deviation;
- minimum and maximum;
- p95 and p99.

`interval_stddev_seconds` is also the defined jitter value. It is the population
standard deviation of all observed intervals:

```text
sqrt(sum((Δ_i - mean(Δ))²) / number_of_intervals)
```

P95 and p99 use linear interpolation between closest ranks, commonly called the
R-7 definition. For sorted intervals `x` and percentile `p`:

```text
h = (m - 1) × p
percentile = x[floor(h)] × (1 - fraction(h))
           + x[ceil(h)]  × fraction(h)
```

where `m` is the number of intervals.

### Late intervals

```text
late_frame_threshold_seconds = 1.5 × T
late_frame_count = count(Δ_i > late_frame_threshold_seconds)
```

The comparison is strictly greater than the threshold. The field counts late
intervals; it does not identify a camera-side dropped frame.

### Stalls

```text
stall_threshold_seconds = max(3 × T, 0.5 seconds)
stall_count = count(Δ_i >= stall_threshold_seconds)
```

This metric detects conspicuously long timestamp gaps. The separate capture
watchdog uses host pipe-observation time and is process-lifecycle policy, not
this metric.

### Estimated missing frames

camprobe maps every packet PTS to the nearest cumulative requested-frame slot,
relative to the first measured packet:

```text
slot_i = floor(((t_i - t_0) / T) + 0.5)
slot_gap_i = max(0, slot_i - slot_(i-1) - 1)
estimated_missing_frames = sum(slot_gap_i), for i = 1 ... n - 1
expected_frame_count = n + estimated_missing_frames
```

For example, consecutive packets assigned to slots 3 and 6 contribute two
estimated missing slots. Assignments to the same slot or adjacent slots
contribute zero.

Mapping cumulative PTS preserves sub-slot phase across the series. It is more
stable than independently rounding every `Δ_i / T`, which discards that phase
at each interval and can accumulate false deficits or hide a persistent rate
offset.

This remains a nearest-slot heuristic based on requested FPS. At or near a
half-slot rounding boundary, timestamp quantization, driver behavior, variable
frame rate, or clock error can move an assignment by one slot. Such a boundary
therefore has ±1 requested-frame-slot uncertainty; this is not a global
confidence interval, and several ambiguous boundaries can compound.

`estimated_missing_frames` is never a camera-side or driver-side drop counter.
It describes gaps in the observed PTS sequence relative to requested-frame
slots and cannot by itself identify where or why a frame was lost, delayed, or
omitted.

`expected_frame_count` deliberately retains its operational definition
`observed packets + estimated missing slots`. If multiple packets map to the
same requested slot, it is therefore a denominator for the missing-ratio
heuristic, not a count of distinct requested timeline slots.

camprobe does not currently report probable duplicated images. Duplicate
detection needs decoded image evidence and scene-motion context; timestamp
counting alone cannot distinguish a repeated image from a static scene.

## Observed packet throughput

Let `s_i` be packet sizes in bytes and `D` the effective measurement duration.

### Total and average

```text
total_bytes = sum(s_i)
average_bytes_per_second = total_bytes / D
average_megabits_per_second = average_bytes_per_second × 8 / 1,000,000
```

`average_bytes_per_packet` is `total_bytes / packet_count`, or unknown for no
packets.

### Peak and p95

Packets are assigned to fixed one-second bins beginning at the measurement
start. Empty bins are retained. A final partial bin is divided by its actual
duration so it is comparable to full bins.

```text
bin_rate = bytes_in_bin / bin_duration
peak_bytes_per_second = max(bin_rate)
p95_bytes_per_second = R7_percentile(bin_rates, 0.95)
```

Mbit/s fields use exactly 1,000,000 bits per megabit.

These rates describe demuxed packet payload delivered by the FFmpeg input. They
exclude:

- USB packet, transaction, bus, and protocol overhead;
- host-controller scheduling;
- container overhead;
- filesystem allocation;
- a future recording encoder's output;
- audio or other streams.

Consequently, `peak_bytes_per_second` means peak fixed-window payload rate, not
an instantaneous physical-bus rate.

## Theoretical raw payload

For a known uncompressed layout:

```text
bytes_per_frame = width × height × stored_bits_per_pixel / 8
bytes_per_second = bytes_per_frame × requested_fps
megabits_per_second = bytes_per_second × 8 / 1,000,000
```

For example, the theoretical image payload for 1920×1080 YUYV 4:2:2 at 30 fps
is:

```text
1920 × 1080 × 16 / 8 × 30
= 124,416,000 bytes/s
= 124.416 MB/s
= 995.328 Mbit/s
```

The format table covers common packed RGB/YUV, planar YUV, grayscale, Bayer, and
P010 layouts. Alignment requirements are checked for subsampled formats.

Compressed formats such as MJPEG, H.264, HEVC, VP9, and AV1 return `UNKNOWN` for
theoretical raw payload. Their observed packet rate depends on content, camera
firmware, exposure, and compression behavior and must be measured.

The raw estimate is image payload only. It is not a guaranteed USB requirement,
because UVC headers, USB framing, bus encoding, scheduling, padding, and driver
behavior are outside the formula.

## Storage

Storage is projected from a positive byte rate. Both unit systems are emitted:

| Name | Definition |
| --- | --- |
| MB | 1,000,000 bytes |
| GB | 1,000,000,000 bytes |
| MiB | 1,048,576 bytes |
| GiB | 1,073,741,824 bytes |
| Mbit | 1,000,000 bits |

For rate `R` bytes/s:

```text
MB/s   = R / 1,000,000
MiB/s  = R / 1,048,576
MB/min = R × 60 / 1,000,000
GB/h   = R × 3600 / 1,000,000,000
GiB/h  = R × 3600 / 1,073,741,824
```

Default projections cover 5, 10, 30, and 60 minutes.

Benchmark storage projections use observed camera-input packet payload. They do
not predict a recording file exactly. A recording codec, muxer, audio stream,
metadata, filesystem, and index overhead can all change file size.

## Resource usage

When the optional `psutil` extra is installed, camprobe samples approximately
every 0.5 seconds:

- FFmpeg process CPU percentage mean and peak;
- FFmpeg process RSS peak;
- system CPU percentage mean.

Without `psutil`, resource usage is explicitly `UNSUPPORTED`. Very short runs
may produce `UNKNOWN` because no sample was collected. Sampling is diagnostic
and can itself add small overhead; it is not a laboratory-grade system power or
CPU profiler.

## Requested and negotiated mode

The requested mode and FFmpeg's negotiated input diagnostic are stored
separately. The benchmark checks:

- exact width and height;
- known input-format aliases;
- frame-rate evidence within
  `max(0.01 fps, 1% of requested FPS)`.

For frame rate, an FFmpeg diagnostic value labeled `fps` is direct reported
evidence. A diagnostic value labeled `tbr` remains a provenance-tagged hint and
can establish a positive match only when:

1. packet timing provides an empirical `actual_fps`;
2. the `tbr` hint agrees with the requested rate within tolerance; and
3. the packet-PTS rate independently agrees with the requested rate within the
   same tolerance.

The report keeps `reported_fps`, `rate_hint_fps`, `rate_hint_source`, and
`measured_packet_pts_fps` distinct so later analysis does not mistake one
source for another.

A known contradiction in dimensions, format, or frame-rate evidence fails the
benchmark. If the available evidence is incomplete or cannot establish the
complete negotiated mode, negotiation remains `UNKNOWN`. An `UNKNOWN`
negotiation can still contain valid timing and throughput metrics and can still
have produced a structurally valid temporary clip; those observations do not
silently turn uncertainty about the requested mode into `SUPPORTED`.

A direct diagnostic contradiction uses `MODE_NEGOTIATION_MISMATCH`. When a
`tbr` hint and packet PTS instead agree with each other but both contradict the
requested rate, camprobe uses `DELIVERED_FPS_MISMATCH`. That code describes the
effective stream rate and does not claim to identify whether negotiation,
exposure timing, lighting, or another camera/backend behavior caused it.

## Multi-camera timing

Concurrent workers share a host coordination point, but each camera and FFmpeg
input may use another clock domain. The reported first-observed offset is based
on `time.monotonic_ns()` when Python reads each live packet-evidence line.

It includes process startup, driver buffering, FFmpeg buffering, pipe scheduling,
and Python scheduling. It is useful as operational evidence only. camprobe does
not currently calculate a sensor-time offset or prove relative drift, and it
never labels independent webcams synchronized.

## Interpreting a successful result

`SUPPORTED` means the requested mode matched the available negotiated evidence,
including a direct or packet-corroborated frame-rate match, and the measurement
functions completed for that run. It does not mean:

- the camera supports every combination of individually advertised properties;
- no camera-side frames were dropped;
- another host, hub, cable, lighting condition, or duration will behave the same;
- the observed payload equals USB wire traffic;
- two cameras are synchronized;
- the mode is automatically best for a specific CV model.

Repeat relevant modes under realistic lighting and concurrent load, and preserve
the resulting reports with the system configuration.
