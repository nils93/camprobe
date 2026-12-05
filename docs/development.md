# Development

camprobe targets Python 3.11+ on Linux and macOS. The core remains
standard-library-only; native camera transport is delegated to FFmpeg and
platform tools.

## Environment

Create an isolated environment from the repository root:

```console
python3 --version
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -e '.[dev,system]'
```

The `system` extra installs optional `psutil`. Omit it when testing the
`UNSUPPORTED` resource-monitoring path.

Required or recommended external tools:

- FFmpeg and ffprobe; FFmpeg must expose `stats_mux_pre` (normally FFmpeg 6+).
- Linux: `v4l2-ctl` from `v4l-utils`; required for automatic discovery and
  qualification, but not for an explicit manual FFmpeg benchmark.
- macOS: `system_profiler`, supplied by the operating system.

Use:

```console
camprobe doctor
```

to inspect the active environment once the package is installed.

## Checks

Run the fixture/unit suite:

```console
pytest -m 'not hardware'
```

Run lint and formatting checks:

```console
ruff check .
pyink --check --diff src tests
```

Apply formatting deliberately:

```console
pyink src tests
```

Do not present a check as passing until it has actually run in the active
environment.

## Python style

Source code follows the
[Google Python Style Guide](https://google.github.io/styleguide/pyguide.html).
Pyink is the single formatter, configured for 80 columns. Ruff enforces sorted
absolute imports, annotations, naming, exception hygiene, Google-style
docstrings, and related correctness rules.

The project keeps explicit symbol imports where they make typed module
boundaries clearer; mechanically converting every import to a module import
would add noise without changing ownership. Local imports are allowed only for
documented optional dependencies or to avoid a verified backend cycle.

## Test strategy

Most automated tests must not require a camera. The repository includes
recorded fixtures for:

- V4L2 device lists, query capabilities, discrete/ranged modes, and controls;
- AVFoundation device and partial capability diagnostics;
- macOS `system_profiler` camera and USB JSON;
- timing, packet throughput, raw payload, storage, serialization, and invalid
  input calculations.

Keep parser fixtures close to real tool output, but remove personal paths,
serials, and unrelated devices before committing them. A parser should accept
unknown sections, preserve known evidence, and attach warnings instead of
guessing.

Use fake `CommandRunner` and capture-provider implementations for orchestration
tests. Assertions should inspect exact argv sequences, timeout behavior,
requested-versus-negotiated outcomes, report serialization, and error codes.

Hardware tests must be separately marked and opt-in:

```console
pytest -m hardware
```

They should require explicit device selectors, avoid changing controls by
default, use short durations unless the test says otherwise, and cleanly release
devices after failures. Hardware results are environment-specific and should
not become brittle unit-test expectations.

The GitHub Actions workflow runs the fixture/unit suite, lint, and formatting
checks on Linux and macOS with the oldest and newest explicitly supported Python
versions. It deliberately excludes hardware tests because hosted runners do not
provide representative cameras.

## Repository layout

```text
src/camprobe/
├── cli.py                    command parsing and presentation
├── models.py                 immutable domain models and strict JSON conversion
├── runner.py                 safe, mockable subprocess boundary
├── dependencies.py           external-tool feature checks
├── devices/                  platform backend protocol and adapters
├── parsers/                  V4L2, AVFoundation, and system_profiler parsers
├── capture/                  FFmpeg argv construction, process lifecycle, parsing
├── benchmarking/             single- and multi-camera orchestration
├── qualification/            bounded auto planning and 1-/2-camera trials
├── metrics/                  timing, packet throughput, and storage
├── reporting/                versioned report construction and safe persistence
├── recommend.py              transparent profile recommendations
└── schemas/                  packaged JSON Schema
tests/
├── fixtures/
└── test_*.py
docs/
```

Platform-specific code belongs in `devices`, `parsers`, or capture input
adapters. Generic metrics must not import platform backends.

## Engineering rules

### Evidence before convenience

- Do not turn missing metadata into a default value.
- Do not combine independently advertised properties into a claimed mode.
- Do not mark a request successful when the known negotiated mode differs.
- Use `SUPPORTED`, `UNSUPPORTED`, `UNKNOWN`, and `FAILED` consistently.
- Keep requested, advertised, negotiated, theoretical, and observed values
  separate.

### Subprocess safety

- Pass argv sequences; never compose a shell command.
- Constrain device/path inputs before passing them to native tools.
- Set a deterministic locale for parsable diagnostics.
- Bound every external command with a timeout.
- Drain stdout and stderr when both can produce data.
- Handle Ctrl+C and terminate child process groups in stages.
- Never include unbounded raw diagnostics in a long-running report.

### Measurement correctness

- Use exact rationals for advertised/requested rates where possible.
- Reject non-finite or non-positive metric inputs.
- Do not decode video in Python for packet timing or throughput.
- Do not use FFmpeg `-r`, `fps` filters, or frame synthesis in the telemetry
  path.
- Document timestamp provenance and units beside every new metric.
- Label estimates and heuristics as such.
- Add explicit tests for bytes/bits, seconds/milliseconds, MB/MiB, and GB/GiB.

### Immutability and serialization

Public domain and metric models should be frozen, typed dataclasses.
`to_json_value` is the canonical conversion boundary and rejects NaN/Infinity.
Do not bypass it with ad hoc `default=str` serialization.

Changes that break report consumers require a new schema version. Update the
packaged schema, loader, documentation, fixtures, and migration notes together.

## Adding a parser

1. Capture representative outputs from more than one relevant tool/OS version.
2. Define immutable local models for the evidence the output truly contains.
3. Parse only stable labels or sections; tolerate unrelated output.
4. Preserve ranges instead of generating synthetic discrete values.
5. Return warnings or evidence states for incomplete input.
6. Add fixtures for valid, empty, malformed, permission-denied, and unfamiliar
   sections.
7. Keep execution out of the parser; inject a runner into the backend.

Text emitted by FFmpeg and `v4l2-ctl` is not a versioned API. Narrow parsers and
honest `UNKNOWN` results are safer than permissive guesses.

## Adding a metric

Document before implementing:

- input samples and their clock/source;
- formula;
- unit;
- behavior for zero, one, malformed, and discontinuous samples;
- thresholds and percentile convention;
- whether it is measured, calculated, estimated, or heuristic;
- factors the metric cannot observe.

Implement it as a pure function and add boundary tests. If decoded pixels are
needed, sample only what the metric requires and keep that path optional so it
cannot distort core packet timing.

## Adding a platform backend

Implement `DeviceBackend.list_devices()` and `DeviceBackend.probe()` while
keeping basic probing read-only. Return immutable `DeviceRecord` and
`ProbeResult` objects with field-level evidence.

Device identity needs special care:

- Linux device numbers are unstable and one physical device can expose several
  nodes.
- macOS AVFoundation indices are unique only within a current listing.
- USB names are not guaranteed to match camera API names.

Report correlation evidence and warnings; never select a physical device based
only on a fuzzy name match without exposing that uncertainty.

## Manual camera validation

Before describing a platform path as hardware-tested, record:

- host/OS and architecture;
- Python, FFmpeg, ffprobe, and platform-tool versions;
- camera model, firmware, stable ID, and connection path where available;
- requested and negotiated mode;
- lighting/control state;
- test duration and whether another camera was active;
- all warnings and failures.

Suggested progression:

1. `doctor`;
2. `list`;
3. read-only `probe`;
4. short benchmark of one advertised mode;
5. attempted unsupported mode to verify no silent fallback;
6. longer benchmark;
7. concurrent test with individual baselines;
8. disconnect, busy-device, permission, and Ctrl+C behavior.

Do not commit generated reports containing serial numbers or host-specific paths
without reviewing them.

## Pull requests

Keep changes focused and include:

- the measurement or platform assumption being changed;
- tests or fixtures for normal and failure paths;
- user-facing documentation for changed semantics;
- report-schema impact;
- known hardware/platform limitations.

Avoid large speculative modules. A smaller feature with an auditable metric and
an honest unsupported path is preferable to broad but unreliable coverage.
