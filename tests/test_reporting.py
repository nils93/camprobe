from __future__ import annotations

import json
from pathlib import Path

import pytest

from camprobe.errors import ReportError
from camprobe.reporting import json_report
from camprobe.reporting.json_report import (
    SCHEMA_VERSION,
    build_report,
    load_report,
    write_report,
)


def valid_report(monkeypatch: pytest.MonkeyPatch) -> dict[str, object]:
    monkeypatch.setattr(
        json_report, "check_dependencies", lambda runner=None: []
    )
    return build_report(command="test")


def test_report_write_is_exclusive_and_never_overwrites(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = valid_report(monkeypatch)
    destination = tmp_path / "report.json"

    written = write_report(report, destination)
    original = destination.read_bytes()

    assert written == destination.resolve()
    with pytest.raises(ReportError, match="Refusing to overwrite"):
        write_report(report, destination)
    assert destination.read_bytes() == original


def test_report_writer_rejects_nested_nan_before_creating_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = valid_report(monkeypatch)
    report["system"]["bad_metric"] = float("nan")
    destination = tmp_path / "nan.json"

    with pytest.raises(ValueError, match="non-finite"):
        write_report(report, destination)

    assert not destination.exists()


def test_report_version_is_checked_on_write_and_load(tmp_path: Path) -> None:
    destination = tmp_path / "wrong-version.json"
    wrong_version = {"schema_version": "999.0.0"}

    with pytest.raises(ReportError, match="Unsupported schema_version"):
        write_report(wrong_version, destination)

    destination.write_text(json.dumps(wrong_version), encoding="utf-8")
    with pytest.raises(ReportError, match="Unsupported schema_version"):
        load_report(destination)


def test_correct_version_does_not_bypass_required_report_schema(
    tmp_path: Path,
) -> None:
    incomplete = {"schema_version": SCHEMA_VERSION}

    with pytest.raises(ReportError, match=r"schema|required|missing"):
        write_report(incomplete, tmp_path / "incomplete.json")


def test_report_loader_rejects_nonstandard_nan_as_report_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = valid_report(monkeypatch)
    text = json.dumps(report).replace(
        '"architecture":',
        '"bad_metric": NaN, "architecture":',
        1,
    )
    source = tmp_path / "nan.json"
    source.write_text(text, encoding="utf-8")

    with pytest.raises(ReportError, match=r"JSON|non-finite|NaN"):
        load_report(source)


def test_bundled_schema_version_and_required_envelope_match_builder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = valid_report(monkeypatch)
    schema_path = (
        Path(json_report.__file__).parents[1]
        / "schemas"
        / "report-v1.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))

    assert schema["properties"]["schema_version"]["const"] == SCHEMA_VERSION
    assert set(schema["required"]) <= set(report)
    assert report["schema_version"] == SCHEMA_VERSION
