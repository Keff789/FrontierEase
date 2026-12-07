"""Deterministic tests for the local, content-free task journal."""

import csv
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from infersplice.feedback import ENUM_VALUES, Feedback
from infersplice.telemetry import TaskMetrics, TelemetryStore, default_database_path


class TestTelemetry(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.store = TelemetryStore(self.directory / "state" / "telemetry.sqlite3")

    def test_default_path_uses_xdg_state_and_falls_back_to_home(self):
        with patch.dict(os.environ, {"XDG_STATE_HOME": str(self.directory)}):
            self.assertEqual(default_database_path(), self.directory / "frontierease" / "telemetry.sqlite3")
        with (
            patch.dict(os.environ, {"XDG_STATE_HOME": ""}),
            patch("infersplice.telemetry.Path.home", return_value=self.directory),
        ):
            self.assertEqual(
                default_database_path(), self.directory / ".local" / "state" / "frontierease" / "telemetry.sqlite3"
            )

    def test_parent_relationship_survives_reopening_and_records_depth(self):
        root = self.store.start_task(backend="orchestrator", agent_version="0.1.0")
        child = self.store.start_task(backend="ollama", model="qwen3:8b", parent_task_id=root.task_id)
        grandchild = self.store.start_task(backend="codex", parent_task_id=child.task_id)
        reopened = TelemetryStore(self.store.path)
        self.assertEqual(reopened.get_task(grandchild.task_id).root_task_id, root.task_id)
        self.assertEqual(grandchild.parent_task_id, child.task_id)
        self.assertEqual(grandchild.delegation_depth, 2)
        self.assertEqual(len(reopened.list_tasks(root_task_id=root.task_id)), 3)
        self.assertEqual(root.root_task_id, root.task_id)
        self.assertIsNone(root.parent_task_id)

    def test_completed_metrics_preserve_null_and_zero_without_guessing_totals(self):
        task = self.store.start_task(backend="ollama", model="qwen3:8b")
        completed = self.store.finish_task(
            task.task_id,
            status="completed",
            metrics=TaskMetrics(input_tokens=12, output_tokens=0, cache_read_tokens=5, inference_ms=2.5),
        )
        self.assertEqual(completed.status, "completed")
        self.assertIsNotNone(completed.ended_at)
        self.assertGreaterEqual(completed.duration_ms, 0)
        self.assertEqual(completed.metrics.output_tokens, 0)
        self.assertIsNone(completed.metrics.total_tokens)
        self.assertIsNone(completed.metrics.cost_usd)
        self.assertIsNone(completed.metrics.energy_joules)
        self.assertEqual(self.store.get_task(task.task_id).metrics, completed.metrics)

    def test_failure_status_and_error_code_are_saved_without_exception_content(self):
        for status in ("failed", "timed_out", "cancelled"):
            task = self.store.start_task(backend="codex")
            failed = self.store.finish_task(task.task_id, status=status, error_class="backend_unavailable")
            self.assertEqual(failed.status, status)
            self.assertEqual(failed.error_class, "backend_unavailable")
            self.assertIsNone(failed.metrics.input_tokens)

    def test_verified_agent_version_and_roundtrip_do_not_invent_pure_inference(self):
        task = self.store.start_task(backend="codex")
        completed = self.store.finish_task(
            task.task_id,
            status="completed",
            agent_version="0.114.0",
            metrics=TaskMetrics(backend_roundtrip_ms=100.5),
        )
        self.assertEqual(completed.agent_version, "0.114.0")
        self.assertEqual(completed.metrics.backend_roundtrip_ms, 100.5)
        self.assertIsNone(completed.metrics.inference_ms)
        self.assertIsNone(completed.metrics.cli_start_ms)
        unchanged = self.store.start_task(backend="codex", agent_version="0.115.0")
        self.assertEqual(self.store.finish_task(unchanged.task_id, status="completed").agent_version, "0.115.0")

    def test_raw_text_and_invalid_metadata_are_rejected_before_persistence(self):
        secret = "secret prompt\npassword=do-not-persist"
        for field in ("backend", "model", "model_version", "agent_version"):
            parameters = {"backend": "codex", field: secret}
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.store.start_task(**parameters)
        with self.assertRaises(ValueError):
            self.store.start_task(backend="codex", agent_version="x" * 257)
        with self.assertRaises(TypeError):
            self.store.start_task(backend="codex", prompt=secret)
        task = self.store.start_task(backend="codex")
        with self.assertRaises(ValueError):
            self.store.finish_task(task.task_id, status="failed", error_class=secret)
        with self.assertRaises(ValueError):
            self.store.finish_task(task.task_id, status="failed", agent_version=secret)
        with self.assertRaises(TypeError):
            TaskMetrics(prompt=secret)
        self.assertNotIn(secret, self.store.path.read_bytes().decode("utf-8", errors="ignore"))
        self.assertEqual(self.store.get_task(task.task_id).status, "running")

    def test_invalid_metrics_are_rejected(self):
        invalid = (
            {"input_tokens": -1},
            {"input_tokens": 1.5},
            {"input_tokens": True},
            {"cost_usd": float("nan")},
            {"energy_joules": float("inf")},
            {"inference_ms": -0.1},
            {"cpu_seconds": "42"},
        )
        for metrics in invalid:
            with self.subTest(metrics=metrics), self.assertRaises(ValueError):
                TaskMetrics(**metrics)

    def test_export_jsonl_and_csv_preserve_ids_status_and_unknown_metrics(self):
        task = self.store.start_task(backend="ollama", model="qwen3:8b")
        completed = self.store.finish_task(task.task_id, status="completed", metrics=TaskMetrics(output_tokens=9))
        jsonl_path = self.directory / "exports" / "tasks.jsonl"
        csv_path = self.directory / "exports" / "tasks.csv"
        self.assertEqual(self.store.export_jsonl(jsonl_path), 1)
        self.assertEqual(self.store.export_csv(csv_path), 1)
        exported = json.loads(jsonl_path.read_text(encoding="utf-8"))
        self.assertEqual(exported, completed.to_dict())
        self.assertIsNone(exported["metrics"]["input_tokens"])
        with csv_path.open(encoding="utf-8", newline="") as handle:
            rows = list(csv.DictReader(handle))
        self.assertEqual(rows[0]["task_id"], task.task_id)
        self.assertEqual(rows[0]["output_tokens"], "9")
        self.assertEqual(rows[0]["input_tokens"], "")
        self.assertNotIn("prompt", exported)

    def test_export_cannot_overwrite_the_database(self):
        task = self.store.start_task(backend="codex")
        with self.assertRaises(ValueError):
            self.store.export_jsonl(self.store.path)
        self.assertEqual(self.store.get_task(task.task_id).status, "running")

    def test_usage_scope_and_export_filter_keep_aggregate_and_direct_usage_distinct(self):
        root = self.store.start_task(backend="orchestrator", usage_scope="aggregate")
        child = self.store.start_task(backend="mock", parent_task_id=root.task_id)
        unrelated = self.store.start_task(backend="mock")
        self.store.finish_task(child.task_id, status="completed", metrics=TaskMetrics(total_tokens=5))
        self.store.finish_task(root.task_id, status="completed", metrics=TaskMetrics(total_tokens=5))
        output = self.directory / "filtered.jsonl"
        self.assertEqual(self.store.export_jsonl(output, root_task_id=root.task_id), 2)
        records = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
        direct_tokens = sum(row["metrics"]["total_tokens"] for row in records if row["usage_scope"] == "direct")
        self.assertEqual(direct_tokens, 5)
        self.assertNotIn(unrelated.task_id, {row["task_id"] for row in records})

    def test_module_export_command_runs_without_backend_or_network(self):
        self.store.start_task(backend="mock")
        output = self.directory / "cli.jsonl"
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "infersplice.telemetry",
                "export",
                "--database",
                str(self.store.path),
                "--format",
                "jsonl",
                "--output",
                str(output),
            ],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["backend"], "mock")
        self.assertIn("Exported 1 task records", result.stdout)

    def test_completion_and_parent_validation_do_not_corrupt_records(self):
        with self.assertRaises(KeyError):
            self.store.start_task(backend="codex", parent_task_id="0" * 32)
        task = self.store.start_task(backend="codex")
        with self.assertRaises(ValueError):
            self.store.finish_task(task.task_id, status="unknown")
        completed = self.store.finish_task(task.task_id, status="completed")
        with self.assertRaises(ValueError):
            self.store.finish_task(task.task_id, status="failed")
        with self.assertRaises(ValueError):
            self.store.start_task(backend="codex", parent_task_id=task.task_id)
        self.assertEqual(self.store.get_task(task.task_id), completed)

    def test_concurrent_writers_keep_unique_tasks_and_parent_links(self):
        root = self.store.start_task(backend="orchestrator")

        def finish_child(index):
            child = self.store.start_task(backend="mock", parent_task_id=root.task_id)
            return self.store.finish_task(
                child.task_id, status="completed", metrics=TaskMetrics(output_tokens=index)
            ).task_id

        with ThreadPoolExecutor(max_workers=4) as executor:
            ids = list(executor.map(finish_child, range(16)))
        self.assertEqual(len(set(ids)), 16)
        records = self.store.list_tasks(root_task_id=root.task_id)
        self.assertEqual(len(records), 17)
        self.assertEqual(sum(record.status == "completed" for record in records), 16)

    def test_feedback_is_task_linked_persistent_and_exact_duplicates_are_idempotent(self):
        root = self.store.start_task(backend="orchestrator")
        task = self.store.start_task(backend="mock", parent_task_id=root.task_id)
        self.store.finish_task(task.task_id, status="failed", error_class="invalid_response")
        observations = (
            Feedback("verifier_verdict", "failed"),
            Feedback("failure_category", "api_incompatibility"),
            Feedback("api_compatibility", "incompatible"),
            Feedback("improvement_area", "verification"),
            Feedback("retries", 2),
            Feedback("rework", 0),
        )
        recorded = [self.store.attach_feedback(task.task_id, feedback) for feedback in observations]
        reopened = TelemetryStore(self.store.path)
        for feedback, record in zip(observations, recorded):
            self.assertEqual(reopened.attach_feedback(task.task_id, feedback), record)
            self.assertEqual(record.root_task_id, root.task_id)
        self.assertEqual(len(reopened.list_feedback(root_task_id=root.task_id)), len(observations))
        with self.assertRaises(ValueError):
            reopened.attach_feedback(task.task_id, Feedback("verifier_verdict", "passed"))
        self.assertEqual(reopened.get_task(task.task_id).status, "failed")

    def test_feedback_requires_an_existing_finished_task(self):
        feedback = Feedback("verifier_verdict", "passed")
        with self.assertRaises(KeyError):
            self.store.attach_feedback("0" * 32, feedback)
        with self.assertRaises(ValueError):
            self.store.attach_feedback("https://private.invalid/secret", feedback)
        running = self.store.start_task(backend="mock")
        with self.assertRaises(ValueError):
            self.store.attach_feedback(running.task_id, feedback)
        self.assertEqual(self.store.list_feedback(), [])

    def test_feedback_rejects_sensitive_text_unknown_dimensions_and_invalid_count_types(self):
        secret = "private-prompt-token"
        invalid = (
            ("prompt", secret),
            ("model", secret),
            ("server_url", "https://private.invalid/secret"),
            ("verifier_verdict", secret),
            ("failure_category", "password=private"),
            ("improvement_area", "private source code"),
            ("retries", -1),
            ("retries", True),
            ("retries", 1.5),
            ("retries", "1"),
            ("retries", 2**63),
            ("rework", None),
            ("api_compatibility", 0),
        )
        for dimension, value in invalid:
            with self.subTest(dimension=dimension, value=value), self.assertRaises(ValueError):
                Feedback(dimension, value)
        with self.assertRaises(TypeError):
            Feedback("rework", 1, prompt=secret)
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="completed")
        forged = Feedback("verifier_verdict", "passed")
        object.__setattr__(forged, "value", secret)
        with self.assertRaises(ValueError):
            self.store.attach_feedback(task.task_id, forged)
        with self.assertRaises(TypeError):
            self.store.attach_feedback(task.task_id, {"verifier_verdict": secret})
        self.assertEqual(self.store.list_feedback(), [])
        for path in self.store.path.parent.glob("telemetry.sqlite3*"):
            self.assertNotIn(secret.encode(), path.read_bytes())

    def test_feedback_counts_preserve_zero_and_maximum_integer(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="cancelled")
        self.store.attach_feedback(task.task_id, Feedback("retries", 0))
        self.store.attach_feedback(task.task_id, Feedback("rework", 2**63 - 1))
        counters = self.store.feedback_report()["direct"]["counters"]
        self.assertEqual(counters["retries"], {"total": 0, "observed_tasks": 1})
        self.assertEqual(counters["rework"], {"total": 2**63 - 1, "observed_tasks": 1})

    def test_every_allowlisted_enum_is_accepted_by_the_persistent_schema(self):
        observations = []
        for dimension, values in ENUM_VALUES.items():
            for value in values:
                task = self.store.start_task(backend="mock")
                self.store.finish_task(task.task_id, status="completed")
                observations.append(self.store.attach_feedback(task.task_id, Feedback(dimension, value)))
        reopened = TelemetryStore(self.store.path)
        self.assertEqual(
            {(row.task_id, row.value) for row in reopened.list_feedback()},
            {(row.task_id, row.value) for row in observations},
        )

    def test_schema_one_migration_preserves_existing_tasks_and_is_repeatable(self):
        task = self.store.start_task(backend="mock")
        completed = self.store.finish_task(task.task_id, status="failed", metrics=TaskMetrics(retries=1))
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("DROP TABLE task_feedback")
            connection.execute("DROP TABLE task_diagnostics")
            connection.execute("DROP TABLE IF EXISTS task_execution_diagnostics")
            connection.execute("DROP TABLE IF EXISTS task_issues")
            connection.execute("PRAGMA user_version=1")
        reopened = TelemetryStore(self.store.path)
        self.assertEqual(reopened.get_task(task.task_id), completed)
        record = reopened.attach_feedback(task.task_id, Feedback("failure_category", "execution_failure"))
        self.assertEqual(TelemetryStore(self.store.path).list_feedback(), [record])
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 6)

    def test_schema_two_migration_preserves_feedback_and_adds_caller_evaluation(self):
        task = self.store.start_task(backend="mock")
        completed = self.store.finish_task(task.task_id, status="completed")
        original_time = "2026-01-01T00:00:00+00:00"
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("DROP TABLE task_feedback")
            connection.execute("DROP TABLE task_diagnostics")
            # A schema-2 table enforces the old dimension set, including its value/type constraints.
            connection.execute("""CREATE TABLE task_feedback (
                task_id TEXT NOT NULL REFERENCES tasks(task_id),
                dimension TEXT NOT NULL,
                count_value INTEGER,
                enum_value TEXT,
                recorded_at TEXT NOT NULL,
                PRIMARY KEY(task_id, dimension),
                CHECK (
                    (dimension IN ('retries','rework') AND typeof(count_value)='integer'
                        AND count_value >= 0 AND enum_value IS NULL)
                    OR (count_value IS NULL AND enum_value IS NOT NULL AND (
                        (dimension='verifier_verdict' AND enum_value IN ('passed','failed','inconclusive','not_run'))
                        OR (dimension='failure_category' AND enum_value IN (
                            'none','timeout','cancelled','permission_denied','backend_unavailable',
                            'api_incompatibility','invalid_response','execution_failure','incorrect_result','unknown'))
                        OR (dimension='api_compatibility' AND enum_value IN ('compatible','incompatible','not_checked'))
                        OR (dimension='improvement_area' AND enum_value IN (
                            'reasoning','instruction_following','tool_use','implementation','verification',
                            'api_compatibility','reliability','performance','resource_efficiency','permissions','configuration'))
                    ))
                )
            )""")
            connection.execute(
                "INSERT INTO task_feedback VALUES (?,?,?,?,?)",
                (task.task_id, "verifier_verdict", None, "failed", original_time),
            )
            connection.execute("DROP TABLE IF EXISTS task_execution_diagnostics")
            connection.execute("DROP TABLE IF EXISTS task_issues")
            connection.execute("PRAGMA user_version=2")
        reopened = TelemetryStore(self.store.path)
        self.assertEqual(reopened.get_task(task.task_id), completed)
        preserved = reopened.list_feedback()[0]
        self.assertEqual(
            (preserved.dimension, preserved.value, preserved.recorded_at), ("verifier_verdict", "failed", original_time)
        )
        reopened.attach_feedback(task.task_id, Feedback("caller_evaluation", "partially_accepted"))
        self.assertEqual(
            TelemetryStore(self.store.path).feedback_report()["direct"]["enums"]["caller_evaluation"],
            {"partially_accepted": 1},
        )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertIsNone(
                connection.execute("SELECT name FROM sqlite_master WHERE name='task_feedback_v2'").fetchone()
            )

    def test_caller_evaluation_is_independent_of_completion_and_verification(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="completed")
        self.store.attach_feedback(task.task_id, Feedback("caller_evaluation", "rejected"))
        self.store.attach_feedback(task.task_id, Feedback("verifier_verdict", "passed"))
        untouched = self.store.start_task(backend="mock")
        self.store.finish_task(untouched.task_id, status="completed")
        report = self.store.feedback_report()["direct"]
        self.assertEqual(report["statuses"], {"completed": 2})
        self.assertEqual(report["enums"]["caller_evaluation"], {"rejected": 1})
        self.assertEqual(report["enums"]["verifier_verdict"], {"passed": 1})
        self.assertEqual(len(self.store.list_feedback()), 2)

    def test_failed_schema_two_feedback_copy_rolls_back_table_rename_and_records(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="completed")
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("DROP TABLE task_diagnostics")
            # Simulate corrupt historical data: migration must reject it without losing evidence.
            connection.execute("PRAGMA ignore_check_constraints=ON")
            connection.execute(
                "INSERT INTO task_feedback VALUES (?,?,?,?,?)",
                (task.task_id, "caller_evaluation", None, "passed", "2026-01-01T00:00:00+00:00"),
            )
            connection.execute("DROP TABLE IF EXISTS task_execution_diagnostics")
            connection.execute("DROP TABLE IF EXISTS task_issues")
            connection.execute("PRAGMA user_version=2")
        with self.assertRaises(sqlite3.IntegrityError):
            TelemetryStore(self.store.path)
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT enum_value FROM task_feedback").fetchone()[0], "passed")
            self.assertIsNone(
                connection.execute("SELECT name FROM sqlite_master WHERE name='task_feedback_v2'").fetchone()
            )
            self.assertIsNone(
                connection.execute("SELECT name FROM sqlite_master WHERE name='task_diagnostics'").fetchone()
            )

    def test_schema_three_feedback_survives_diagnostics_migration(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="completed")
        original = self.store.attach_feedback(task.task_id, Feedback("caller_evaluation", "accepted"))
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("DROP TABLE task_diagnostics")
            connection.execute("DROP TABLE IF EXISTS task_execution_diagnostics")
            connection.execute("DROP TABLE IF EXISTS task_issues")
            connection.execute("PRAGMA user_version=3")
        reopened = TelemetryStore(self.store.path)
        self.assertEqual(reopened.list_feedback(), [original])
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertIsNotNone(
                connection.execute("SELECT name FROM sqlite_master WHERE name='task_diagnostics'").fetchone()
            )

    def test_failed_migration_rolls_back_schema_changes_and_rejects_unknown_versions(self):
        task = self.store.start_task(backend="mock")
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("DROP TABLE task_feedback")
            connection.execute("DROP TABLE task_diagnostics")
            connection.execute("DROP INDEX tasks_root")
            connection.execute("CREATE INDEX task_feedback ON tasks(status)")
            connection.execute("DROP TABLE IF EXISTS task_execution_diagnostics")
            connection.execute("DROP TABLE IF EXISTS task_issues")
            connection.execute("PRAGMA user_version=1")
        with self.assertRaises(sqlite3.OperationalError):
            TelemetryStore(self.store.path)
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT task_id FROM tasks").fetchone()[0], task.task_id)
            self.assertIsNone(connection.execute("SELECT name FROM sqlite_master WHERE name='tasks_root'").fetchone())
            connection.execute("PRAGMA user_version=99")
        with self.assertRaises(ValueError):
            TelemetryStore(self.store.path)
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 99)

    def test_database_enforces_feedback_allowlists_and_task_foreign_keys(self):
        task = self.store.start_task(backend="mock")
        invalid = (
            (task.task_id, "prompt", None, "private-text"),
            (task.task_id, "caller_evaluation", None, "passed"),
            (task.task_id, "caller_evaluation", 1, "accepted"),
            (task.task_id, "verifier_verdict", None, "private-text"),
            (task.task_id, "verifier_verdict", None, None),
            (task.task_id, "verifier_verdict", 1, "passed"),
            (task.task_id, "rework", -1, None),
            (task.task_id, "rework", 1.5, None),
            ("0" * 32, "rework", 1, None),
        )
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("PRAGMA foreign_keys=ON")
            for values in invalid:
                with self.subTest(values=values), self.assertRaises(sqlite3.IntegrityError):
                    connection.execute(
                        "INSERT INTO task_feedback(task_id,dimension,count_value,enum_value,recorded_at) "
                        "VALUES (?,?,?,?,?)",
                        (*values, "2026-01-01T00:00:00+00:00"),
                    )
        self.assertEqual(self.store.list_feedback(), [])

    def test_concurrent_feedback_duplicates_are_counted_once(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="failed")

        def attach(_):
            return self.store.attach_feedback(task.task_id, Feedback("rework", 1))

        with ThreadPoolExecutor(max_workers=4) as executor:
            records = list(executor.map(attach, range(16)))
        self.assertTrue(all(record == records[0] for record in records))
        self.assertEqual(len(self.store.list_feedback()), 1)
        self.assertEqual(self.store.feedback_report()["direct"]["counters"]["rework"]["total"], 1)

    def test_feedback_report_keeps_failures_and_separates_aggregate_counts(self):
        root = self.store.start_task(backend="private-backend", model="private-model", usage_scope="aggregate")
        children = []
        for status, retries in (("completed", 2), ("failed", 1), ("timed_out", None), ("cancelled", None)):
            task = self.store.start_task(backend="mock", parent_task_id=root.task_id)
            self.store.finish_task(task.task_id, status=status, metrics=TaskMetrics(retries=retries))
            children.append(task)
        self.store.attach_feedback(children[1].task_id, Feedback("retries", 3))
        self.store.attach_feedback(children[1].task_id, Feedback("verifier_verdict", "failed"))
        self.store.attach_feedback(children[1].task_id, Feedback("api_compatibility", "incompatible"))
        self.store.attach_feedback(children[2].task_id, Feedback("retries", 2))
        self.store.attach_feedback(children[2].task_id, Feedback("rework", 1))
        self.store.finish_task(root.task_id, status="completed", metrics=TaskMetrics(retries=99))
        self.store.attach_feedback(root.task_id, Feedback("rework", 99))
        self.store.start_task(backend="unrelated")
        report = self.store.feedback_report(root_task_id=root.task_id)
        self.assertEqual(report["direct"]["tasks"], 4)
        self.assertEqual(report["direct"]["statuses"], {"completed": 1, "failed": 1, "timed_out": 1, "cancelled": 1})
        self.assertEqual(report["direct"]["counters"]["retries"], {"total": 7, "observed_tasks": 3})
        self.assertEqual(report["direct"]["counters"]["rework"], {"total": 1, "observed_tasks": 1})
        self.assertEqual(report["direct"]["enums"]["verifier_verdict"], {"failed": 1})
        self.assertEqual(report["direct"]["enums"]["api_compatibility"], {"incompatible": 1})
        self.assertEqual(report["aggregate"]["counters"]["retries"]["total"], 99)
        self.assertEqual(report["aggregate"]["counters"]["rework"]["total"], 99)
        self.assertNotIn("private-backend", json.dumps(report))
        self.assertNotIn("private-model", json.dumps(report))
        empty = self.store.feedback_report(root_task_id="0" * 32)
        self.assertEqual(empty["direct"]["counters"]["retries"], {"total": None, "observed_tasks": 0})

    def test_feedback_exports_filter_task_identity_without_backend_inventory(self):
        root = self.store.start_task(backend="private-backend", model="private-model")
        self.store.finish_task(root.task_id, status="completed")
        record = self.store.attach_feedback(root.task_id, Feedback("verifier_verdict", "passed"))
        other = self.store.start_task(backend="mock")
        self.store.finish_task(other.task_id, status="failed")
        self.store.attach_feedback(other.task_id, Feedback("verifier_verdict", "failed"))
        jsonl_path, csv_path = self.directory / "feedback.jsonl", self.directory / "feedback.csv"
        self.assertEqual(self.store.export_feedback_jsonl(jsonl_path, root_task_id=root.task_id), 1)
        self.assertEqual(self.store.export_feedback_csv(csv_path, root_task_id=root.task_id), 1)
        self.assertEqual(json.loads(jsonl_path.read_text()), record.to_dict())
        with csv_path.open(newline="") as source:
            row = next(csv.DictReader(source))
        self.assertEqual(row["value"], "passed")
        self.assertEqual(row["task_id"], root.task_id)
        for output in (jsonl_path, csv_path):
            self.assertNotIn("private-backend", output.read_text())
            self.assertNotIn("private-model", output.read_text())
        for export in (
            self.store.export_feedback_jsonl,
            self.store.export_feedback_csv,
            self.store.export_feedback_report,
        ):
            for protected in (
                self.store.path,
                Path(str(self.store.path) + "-wal"),
                Path(str(self.store.path) + "-shm"),
            ):
                with self.subTest(export=export.__name__, protected=protected), self.assertRaises(ValueError):
                    export(protected)

    def _feedback_cli(self, *arguments):
        return subprocess.run(
            [sys.executable, "-m", "infersplice.telemetry", "feedback", *arguments, "--database", str(self.store.path)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=10,
        )

    def test_feedback_cli_attach_export_and_report_work_without_backend(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="failed")
        for options in (("verifier_verdict", "--value", "failed"), ("rework", "--count", "1")):
            result = self._feedback_cli("attach", "--task-id", task.task_id, "--dimension", *options)
            self.assertEqual(result.returncode, 0, result.stderr)
        output = self.directory / "cli-feedback.jsonl"
        result = self._feedback_cli("export", "--format", "jsonl", "--output", str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(output.read_text().splitlines()), 2)
        result = self._feedback_cli("report")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["direct"]["statuses"], {"failed": 1})
        output = self.directory / "cli-feedback-report.json"
        result = self._feedback_cli("report", "--output", str(output))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.read_text())["direct"]["counters"]["rework"]["total"], 1)
        if os.name == "posix":
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_caller_evaluation_cli_retains_verifier_and_technical_status(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="completed")
        for dimension, value in (("caller_evaluation", "partially_accepted"), ("verifier_verdict", "failed")):
            result = self._feedback_cli("attach", "--task-id", task.task_id, "--dimension", dimension, "--value", value)
            self.assertEqual(result.returncode, 0, result.stderr)
        result = self._feedback_cli("report")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)["direct"]
        self.assertEqual(report["statuses"], {"completed": 1})
        self.assertEqual(report["enums"]["caller_evaluation"], {"partially_accepted": 1})
        self.assertEqual(report["enums"]["verifier_verdict"], {"failed": 1})

    def test_feedback_cli_rejections_do_not_echo_sensitive_values_or_create_feedback(self):
        task = self.store.start_task(backend="mock")
        self.store.finish_task(task.task_id, status="failed")
        secret = "private-prompt-token"
        cases = (
            ("--dimension", "verifier_verdict", "--value", secret),
            ("--dimension", secret, "--value", "failed"),
            ("--dimension", "rework", "--count", secret),
            ("--dimension", "rework", "--count", "1", "--prompt", secret),
        )
        for options in cases:
            result = self._feedback_cli("attach", "--task-id", task.task_id, *options)
            self.assertEqual(result.returncode, 2)
            self.assertNotIn(secret, result.stdout + result.stderr)
        result = self._feedback_cli("attach", "--task-id", "0" * 32, "--dimension", "rework", "--count", "1")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.store.list_feedback(), [])

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_database_and_export_are_private_by_default(self):
        self.store.start_task(backend="mock")
        output = self.directory / "tasks.jsonl"
        self.store.export_jsonl(output)
        self.assertEqual(self.store.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(output.stat().st_mode & 0o777, 0o600)

    def test_schema_five_migration_preserves_feedback_and_adds_quality_dimensions(self):
        task = self.store.start_task(backend="mock")
        completed = self.store.finish_task(task.task_id, status="completed")
        original_time = "2026-01-01T00:00:00+00:00"
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            connection.execute("DROP TABLE task_feedback")
            connection.execute("""CREATE TABLE task_feedback (
                task_id TEXT NOT NULL REFERENCES tasks(task_id),
                dimension TEXT NOT NULL,
                count_value INTEGER,
                enum_value TEXT,
                recorded_at TEXT NOT NULL,
                PRIMARY KEY(task_id, dimension),
                CHECK (
                    (dimension IN ('retries','rework') AND typeof(count_value)='integer'
                        AND count_value >= 0 AND enum_value IS NULL)
                    OR (count_value IS NULL AND enum_value IS NOT NULL AND (
                        (dimension='caller_evaluation' AND enum_value IN (
                            'accepted','partially_accepted','rejected','not_evaluated'))
                        OR (dimension='verifier_verdict' AND enum_value IN ('passed','failed','inconclusive','not_run'))
                        OR (dimension='failure_category' AND enum_value IN (
                            'none','timeout','cancelled','permission_denied','backend_unavailable',
                            'api_incompatibility','invalid_response','execution_failure','incorrect_result','unknown'))
                        OR (dimension='api_compatibility' AND enum_value IN ('compatible','incompatible','not_checked'))
                        OR (dimension='improvement_area' AND enum_value IN (
                            'reasoning','instruction_following','tool_use','implementation','verification',
                            'api_compatibility','reliability','performance','resource_efficiency',
                            'permissions','configuration'))
                    ))
                )
            )""")
            connection.execute(
                "INSERT INTO task_feedback VALUES (?,?,?,?,?)",
                (task.task_id, "caller_evaluation", None, "partially_accepted", original_time),
            )
            connection.execute("PRAGMA user_version=5")
        reopened = TelemetryStore(self.store.path)
        self.assertEqual(reopened.get_task(task.task_id), completed)
        preserved = reopened.list_feedback()[0]
        self.assertEqual(
            (preserved.dimension, preserved.value, preserved.recorded_at),
            ("caller_evaluation", "partially_accepted", original_time),
        )
        reopened.attach_feedback_batch(
            task.task_id,
            [
                Feedback("requirement_completeness", "partial"),
                Feedback("independent_tests", "passed"),
                Feedback("corrective_actor", "primary_agent"),
                Feedback("final_quality", "accepted"),
            ],
        )
        enums = TelemetryStore(self.store.path).feedback_report()["direct"]["enums"]
        self.assertEqual(enums["requirement_completeness"], {"partial": 1})
        self.assertEqual(enums["independent_tests"], {"passed": 1})
        self.assertEqual(enums["corrective_actor"], {"primary_agent": 1})
        self.assertEqual(enums["final_quality"], {"accepted": 1})
        with closing(sqlite3.connect(self.store.path)) as connection, connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 6)
            self.assertIsNone(
                connection.execute("SELECT name FROM sqlite_master WHERE name='task_feedback_v5'").fetchone()
            )

    def test_feedback_batch_is_atomic_and_enforces_owner(self):
        owner = "a" * 64
        other_owner = "b" * 64
        task = self.store.start_task(backend="mock", owner_id=owner)
        self.store.finish_task(task.task_id, status="completed")
        self.store.attach_feedback(task.task_id, Feedback("caller_evaluation", "accepted"), owner_id=owner)
        with self.assertRaises(KeyError):
            self.store.attach_feedback_batch(
                task.task_id, [Feedback("final_quality", "accepted")], owner_id=other_owner
            )
        with self.assertRaises(ValueError):
            self.store.attach_feedback_batch(
                task.task_id,
                [Feedback("final_quality", "rejected"), Feedback("caller_evaluation", "rejected")],
                owner_id=owner,
            )
        recorded = self.store.list_feedback()
        self.assertEqual(len(recorded), 1)
        self.assertEqual(recorded[0].dimension, "caller_evaluation")
        self.assertEqual(recorded[0].value, "accepted")


if __name__ == "__main__":
    unittest.main()
