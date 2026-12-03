import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import analyze  # noqa: E402


def row(task, repeat, passed, cost=None, frontier=None):
    return {
        "task_id": task,
        "repeat": repeat,
        "passed": passed,
        "duration_ms": 10,
        "benchmark_version": "test",
        "seed": 0,
        "metrics": {"cost_usd": cost, "frontier_tokens": frontier},
    }


class AnalysisTests(unittest.TestCase):
    def test_failed_attempt_resources_count_towards_resolved_cost(self):
        result = analyze.summarize([row("a", 0, False, 8, 100), row("b", 0, True, 2, 20)])
        self.assertEqual(result["resolution_rate"], 0.5)
        self.assertEqual(result["resources_per_resolved"]["cost_usd"], 10)
        self.assertEqual(result["resources_per_resolved"]["frontier_tokens"], 120)
        self.assertIsNone(result["resolution_ci95"])

    def test_missing_measurement_and_no_resolved_denominator_remain_null(self):
        result = analyze.summarize([row("a", 0, False, 0), row("b", 0, False)])
        self.assertEqual(result["resource_totals"]["cost_usd"]["observed"], 1)
        self.assertIsNone(result["resource_totals"]["cost_usd"]["value"])
        self.assertIsNone(result["resources_per_resolved"]["cost_usd"])

    def test_estimates_and_legacy_values_do_not_become_measured(self):
        measured, estimated, legacy = (row("a", i, True, 2) for i in range(3))
        measured["metric_provenance"] = {"cost_usd": "measured"}
        estimated["metric_provenance"] = {"cost_usd": "estimated"}
        result = analyze.total([measured, estimated, legacy], "cost_usd")
        self.assertEqual(result["value"], 6)
        self.assertEqual(result["provenance"], "mixed")
        self.assertEqual(result["provenance_counts"], {"measured": 1, "estimated": 1, "unclassified": 1, "missing": 0})
        self.assertIsNone(analyze.total([], "cost_usd")["value"])

    def test_all_attempt_wall_time_counts_but_partial_times_remain_missing(self):
        first, second = row("a", 0, False), row("b", 0, True)
        result = analyze.summarize([first, second])
        self.assertEqual(result["resources_per_resolved"]["wall_time_ms"], 20)
        second["duration_ms"] = None
        self.assertIsNone(analyze.summarize([first, second])["resources_per_resolved"]["wall_time_ms"])

    def test_schema_two_requires_matching_metric_provenance(self):
        record = {
            **row("a", 0, True, 2),
            "schema_version": 2,
            "run_id": "test-run",
            "metric_provenance": {"cost_usd": "estimated", "frontier_tokens": "missing"},
        }
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "results.jsonl"
            path.write_text(json.dumps(record) + "\n")
            self.assertEqual(analyze.load([path]), [record])
            record["metric_provenance"]["cost_usd"] = "missing"
            path.write_text(json.dumps(record) + "\n")
            with self.assertRaises(ValueError):
                analyze.load([path])

    def test_warm_latency_estimate_is_signed_and_separate_from_attempt_latency(self):
        record = row("infra-backend-failure", 0, True)
        record["paired_latency"] = {
            "samples": [
                {"direct_backend_ms": 4, "mcp_request_ms": 2, "estimated_added_latency_ms": -2},
            ]
        }
        result = analyze.summarize([record])
        self.assertEqual(result["paired_latency"]["estimated_added_latency_mean_ms"], -2)
        self.assertEqual(result["latency_ms"]["mean"], 10)
        self.assertIsNone(result["paired_latency"]["ci95"])

    def test_pairing_rejects_missing_or_different_task_versions(self):
        with self.assertRaises(ValueError):
            analyze.paired_comparison([row("a", 0, True)], [row("b", 0, True)])
        second = row("a", 0, True)
        second["fixture_hash"] = "different"
        with self.assertRaises(ValueError):
            analyze.paired_comparison([row("a", 0, True)], [second])
        second = row("a", 0, True)
        second["limits"] = {"task_timeout_seconds": 999}
        with self.assertRaises(ValueError):
            analyze.paired_comparison([row("a", 0, True)], [second])

    def test_paired_gain_and_cluster_ci_are_reproducible(self):
        baseline = [row(str(task), repeat, False) for task in range(5) for repeat in range(2)]
        variant = [row(str(task), repeat, True) for task in range(5) for repeat in range(2)]
        result = analyze.paired_comparison(baseline, variant, seed=42)
        self.assertEqual(result["absolute_gain_percentage_points"], 100)
        self.assertEqual(result["paired_gain_ci95_percentage_points"], [100, 100])
        self.assertIsNone(result["orchestration_gain_relative"])
        self.assertEqual(result, analyze.paired_comparison(baseline, variant, seed=42))


if __name__ == "__main__":
    unittest.main()
