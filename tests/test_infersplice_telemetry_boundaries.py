"""Durable telemetry/export boundaries keep scope, unknowns and evidence intact."""

import csv
import json
import stat

import pytest

from infersplice.diagnostics import capture_timeouts, record_inference_http, record_timeout
from infersplice.feedback import Issue
from infersplice.telemetry import TaskMetrics, TelemetryStore, main


def journal(tmp_path):
    store = TelemetryStore(tmp_path / "private-state" / "journal.sqlite3")
    selected = store.start_task(backend="synthetic", model="selected")
    with capture_timeouts() as trace:
        record_inference_http("attempt")
        record_inference_http("headers")
        record_timeout("api", "read", 0.1)
        store.finish_task(
            selected.task_id,
            status="failed",
            error_class="read_timeout",
            metrics=TaskMetrics(input_tokens=3, output_tokens=0, backend_roundtrip_ms=100),
            diagnostics=trace,
        )
    unrelated = store.start_task(backend="synthetic", model="unrelated")
    store.finish_task(unrelated.task_id, status="completed")
    return store, selected, unrelated


@pytest.mark.parametrize("format", ["jsonl", "csv"])
def test_sourced_measurement_exports_keep_task_filtering_null_zero_and_private_permissions(tmp_path, format):
    store, selected, unrelated = journal(tmp_path)
    expected = store.measurement_records(root_task_id=selected.task_id)
    output = tmp_path / "private-exports" / f"measurements.{format}"
    assert store.export_measurements(output, format=format, root_task_id=selected.task_id) == len(expected)
    if format == "jsonl":
        rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        assert rows == expected
    else:
        with output.open(encoding="utf-8", newline="") as source:
            rows = list(csv.DictReader(source))
        assert len(rows) == len(expected)
        assert all(json.loads(row["correlation"])["task_id"] == selected.task_id for row in rows)
    by_name = {row["metric"]: row for row in rows}
    assert by_name["output_tokens"]["value"] == (0 if format == "jsonl" else "0")
    assert by_name["total_tokens"]["value"] is None if format == "jsonl" else by_name["total_tokens"]["value"] == ""
    assert by_name["input_tokens"]["quality"] == "unclassified"
    assert by_name["inference_http_headers"]["quality"] == "measured"
    assert by_name["inference_http_completed"]["value"] == (0 if format == "jsonl" else "0")
    assert unrelated.task_id not in output.read_text(encoding="utf-8")
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert stat.S_IMODE(output.parent.stat().st_mode) == 0o700


def test_measurement_export_failure_preserves_existing_file_database_and_removes_temporary_file(tmp_path, monkeypatch):
    store, selected, _ = journal(tmp_path)
    output = tmp_path / "export.jsonl"
    output.write_text("previous complete export", encoding="utf-8")

    def failed_replace(source, destination):
        raise OSError("synthetic private filesystem diagnostic")

    monkeypatch.setattr("infersplice.telemetry.os.replace", failed_replace)
    with pytest.raises(OSError):
        store.export_measurements(output, root_task_id=selected.task_id)
    assert output.read_text(encoding="utf-8") == "previous complete export"
    assert list(tmp_path.glob(".telemetry-*")) == []
    assert store.get_task(selected.task_id).status == "failed"


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
def test_measurement_export_cannot_overwrite_database_or_sqlite_sidecars(tmp_path, suffix):
    store, selected, _ = journal(tmp_path)
    with pytest.raises(ValueError, match="must not overwrite"):
        store.export_measurements(type(store.path)(str(store.path) + suffix))
    assert store.get_task(selected.task_id).error_class == "read_timeout"


def test_measurement_cli_and_empty_exports_do_not_invent_task_scope_or_print_private_paths(tmp_path, capsys):
    store, selected, unrelated = journal(tmp_path)
    assert main(["measurements", "--database", str(store.path), "--root-task-id", selected.task_id]) == 0
    output = capsys.readouterr()
    rows = [json.loads(line) for line in output.out.splitlines()]
    assert rows and all(row["correlation"]["task_id"] == selected.task_id for row in rows)
    assert unrelated.task_id not in output.out and str(store.path) not in output.out + output.err
    assert (
        main(
            [
                "measurements",
                "--database",
                str(store.path),
                "--root-task-id",
                selected.task_id,
                "--format",
                "csv",
                "--output",
                str(tmp_path / "measurements.csv"),
            ]
        )
        == 0
    )
    assert "measurements" in capsys.readouterr().out
    for format in ("csv", "jsonl"):
        path = tmp_path / f"empty.{format}"
        assert store.export_measurements(path, format=format, root_task_id="f" * 32) == 0
        assert path.read_text(encoding="utf-8") == ""


def test_reported_recovery_is_idempotent_and_does_not_rewrite_technical_failure(tmp_path):
    store, selected, unrelated = journal(tmp_path)
    issue = Issue("transport_failure", "hypothesis", "recovered", "adapter")
    attached = store.attach_issue(selected.task_id, issue)
    assert store.attach_issue(selected.task_id, issue) == attached
    report = store.diagnostics_report(task_id=selected.task_id)
    assert report["statuses"] == {"failed": 1}
    assert report["failure_classes"] == {"read_timeout": 1}
    assert report["reported_issues"] == [
        {
            "category": "transport_failure",
            "basis": "hypothesis",
            "state": "recovered",
            "component": "adapter",
            "tasks": 1,
        }
    ]
    with pytest.raises(ValueError, match="already recorded"):
        store.attach_issue(selected.task_id, Issue("transport_failure", "hypothesis", "unresolved", "adapter"))
    assert store.get_task(selected.task_id).status == "failed"
    assert store.diagnostics_report(task_id=unrelated.task_id)["reported_issues"] == []
