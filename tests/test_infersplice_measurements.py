"""Deterministic source, scope, accounting and missing-data contracts."""

import json
import math
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from infersplice.api import _usage_metrics
from infersplice.measurements import (
    Correlation,
    MetricSample,
    UsageMapping,
    counter_delta,
    inference_http_measurements,
    local_timing,
    normalize_usage,
    task_measurements,
    with_freshness,
)
from infersplice.telemetry import TaskMetrics, TelemetryStore

START = "2026-12-03T00:00:00+00:00"
SECOND = "2026-12-03T00:00:01+00:00"
LATER = "2026-12-03T00:00:10+00:00"


def counter(value=10, **changes):
    sample = MetricSample(
        "completed_requests",
        value,
        "count",
        "monitoring",
        "monitor-a",
        "server",
        "counter",
        "completed_inference_requests",
        START,
        scope_id="server-a",
    )
    return replace(sample, **changes)


class MeasurementTests(unittest.TestCase):
    def test_standard_usage_retains_reported_totals_and_subset_semantics(self):
        usage = {
            "prompt_tokens": 9,
            "completion_tokens": 4,
            "total_tokens": 13,
            "prompt_tokens_details": {"cached_tokens": 3},
            "completion_tokens_details": {"reasoning_tokens": 2},
            "prompt": "never-copy-private-content",
        }
        samples = normalize_usage(
            usage,
            source_id="inference-api",
            observed_at=START,
            correlation=Correlation(task_id="task-a", request_id="request-a"),
        )
        by_name = {sample.metric: sample for sample in samples}
        self.assertEqual(by_name["total_tokens"].value, 13)
        self.assertEqual(by_name["cache_read_tokens"].value, 3)
        self.assertEqual(by_name["reasoning_tokens"].value, 2)
        self.assertEqual(by_name["cache_read_tokens"].semantics, "reported_prompt_cache_token_subset")
        self.assertTrue(all(sample.scope == "request" and sample.source_kind == "api_usage" for sample in samples))
        self.assertNotIn("never-copy-private-content", json.dumps([sample.to_dict() for sample in samples]))
        self.assertNotIn("uncached_input_tokens", by_name)

    def test_missing_telemetry_degrades_to_missing_without_invented_zero_or_total(self):
        for usage in (None, {}, [], "unsupported"):
            with self.subTest(usage=usage):
                samples = normalize_usage(usage, source_id="api", observed_at=START)
                self.assertEqual(len(samples), 5)
                self.assertTrue(all(sample.value is None and sample.quality == "missing" for sample in samples))
        samples = normalize_usage({"prompt_tokens": 2, "completion_tokens": 3}, source_id="api", observed_at=START)
        self.assertIsNone(next(sample for sample in samples if sample.metric == "total_tokens").value)

    def test_product_api_uses_the_same_normalization_and_signed_64bit_bounds(self):
        usage = {
            "prompt_tokens": 2**63 - 1,
            "completion_tokens": 0,
            "total_tokens": 10**400,
            "prompt_tokens_details": {"cached_tokens": 0},
            "completion_tokens_details": {"reasoning_tokens": True},
        }
        self.assertEqual(_usage_metrics(usage), {"input_tokens": 2**63 - 1, "output_tokens": 0, "cache_read_tokens": 0})
        self.assertEqual(_usage_metrics({"nonstandard_usage": {"tokens": 2}}), {})

    def test_usage_invalid_values_and_zero_are_distinct(self):
        for value in (True, -1, 1.5, "4", float("nan"), float("inf"), 2**63, 10**400):
            with self.subTest(value=value):
                sample = normalize_usage({"prompt_tokens": value}, source_id="api", observed_at=START)[0]
                self.assertIsNone(sample.value)
                self.assertEqual(sample.quality, "invalid")
        zero = normalize_usage({"prompt_tokens": 0}, source_id="api", observed_at=START)[0]
        self.assertEqual((zero.value, zero.quality), (0, "measured"))

    def test_explicit_nonstandard_mapping_preserves_incompatible_cache_meanings(self):
        mappings = (
            UsageMapping("input_tokens", ("billing", "input_count"), "reported_input_count"),
            UsageMapping(
                "prompt_cache_hit_ratio",
                ("cache", "prompt_fraction"),
                "prompt_token_cache_fraction",
                unit="ratio",
                semantic_type="ratio",
            ),
            UsageMapping(
                "expert_cache_hit_ratio",
                ("cache", "expert_fraction"),
                "expert_cache_fraction",
                unit="ratio",
                semantic_type="ratio",
            ),
            UsageMapping(
                "prefill_ms",
                ("timings", "prefill_seconds"),
                "backend_reported_prefill_duration",
                unit="milliseconds",
                semantic_type="duration",
                scale=1000,
            ),
        )
        samples = normalize_usage(
            {
                "billing": {"input_count": 11},
                "cache": {"prompt_fraction": 0.2, "expert_fraction": 0.8},
                "timings": {"prefill_seconds": 0.125},
            },
            source_id="extension-a",
            observed_at=START,
            mappings=mappings,
        )
        self.assertEqual([sample.value for sample in samples], [11, 0.2, 0.8, 125])
        self.assertTrue(all(sample.source_kind == "extension" for sample in samples))
        self.assertNotEqual(samples[1].semantics, samples[2].semantics)
        for bad in (1.01, -0.1, "0.5"):
            sample = normalize_usage(
                {"cache": {"prompt_fraction": bad}}, source_id="extension-a", observed_at=START, mappings=mappings
            )[1]
            self.assertEqual((sample.value, sample.quality), (None, "invalid"))

    def test_mapping_is_bounded_and_duplicate_output_names_fail(self):
        with self.assertRaises(ValueError):
            UsageMapping("input_tokens", ("usage", "private/key"), "reported_tokens")
        mapping = UsageMapping("input_tokens", ("count",), "reported_tokens")
        with self.assertRaises(ValueError):
            normalize_usage({}, source_id="api", observed_at=START, mappings=(mapping, mapping))
        for scale in (0, -1, math.inf, math.nan, True, 10**400):
            with self.subTest(scale=scale), self.assertRaises(ValueError):
                UsageMapping("input_tokens", ("count",), "reported_tokens", scale=scale)

    def test_scalar_sample_rejects_nonfinite_and_text_values_and_private_identifiers(self):
        for value in (True, "private-text", math.inf, math.nan, 10**400):
            with self.subTest(value=value), self.assertRaises(ValueError):
                counter(value)
        for changes in (
            {"source_id": "https://private.invalid"},
            {"scope_id": "secret=private"},
            {"observed_at": "2026-12-03T00:00:00"},
            {"unit": "unspecified"},
            {"quality": "missing"},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                counter(**changes)
        with self.assertRaises(ValueError):
            Correlation(task_id="private task prompt")

    def test_server_scope_is_not_rewritten_by_task_correlation(self):
        sample = counter(correlation=Correlation(task_id="task-a"))
        self.assertEqual(sample.scope, "server")
        self.assertEqual(sample.scope_id, "server-a")
        self.assertEqual(sample.to_dict()["correlation"]["task_id"], "task-a")
        self.assertNotIn("task_energy_joules", sample.to_dict())

    def test_counter_delta_detects_reset_and_never_charges_negative_consumption(self):
        previous, current = counter(), counter(14, observed_at=SECOND)
        delta = counter_delta(previous, current, max_gap_seconds=2)
        self.assertEqual((delta.value, delta.quality, delta.semantic_type), (4, "measured", "delta"))
        self.assertEqual((delta.window_start, delta.window_end), (START, SECOND))
        reset = counter_delta(previous, replace(current, value=2), max_gap_seconds=2)
        self.assertEqual((reset.value, reset.quality), (None, "reset"))
        explicit_reset = counter_delta(previous, replace(current, value=None, quality="reset"), max_gap_seconds=2)
        self.assertEqual((explicit_reset.value, explicit_reset.quality), (None, "reset"))

    def test_counter_delta_requires_one_series_and_usable_time_window(self):
        previous, current = counter(), counter(14, observed_at=SECOND)
        for changed in (
            replace(current, unit="tokens"),
            replace(current, source_id="monitor-b"),
            replace(current, scope_id="other-server"),
            replace(current, semantics="unrelated_counter"),
            replace(current, correlation=Correlation(request_id="other-request")),
        ):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                counter_delta(previous, changed, max_gap_seconds=2)
        gap = counter_delta(previous, replace(current, observed_at=LATER), max_gap_seconds=2)
        self.assertEqual((gap.value, gap.quality), (None, "stale"))
        duplicate = counter_delta(previous, replace(current, observed_at=START), max_gap_seconds=2)
        self.assertEqual((duplicate.value, duplicate.quality), (None, "invalid"))
        absent = counter_delta(previous, replace(current, value=None, quality="missing"), max_gap_seconds=2)
        self.assertEqual((absent.value, absent.quality), (None, "missing"))

    def test_freshness_preserves_timestamp_and_exposes_stale_or_future_clock(self):
        sample = counter()
        stale = with_freshness(sample, now=LATER, max_age_seconds=2)
        self.assertEqual((stale.value, stale.quality, stale.observed_at), (10, "stale", START))
        self.assertEqual(sample.quality, "measured")
        future = with_freshness(replace(sample, observed_at=LATER), now=START, max_age_seconds=2)
        self.assertEqual((future.value, future.quality), (None, "invalid"))
        self.assertEqual(with_freshness(sample, now=SECOND, max_age_seconds=1).quality, "measured")

    def test_timing_boundaries_are_explicit_and_unavailable_does_not_become_zero(self):
        sample = local_timing(
            "backend_roundtrip_ms",
            elapsed_ms=12.5,
            source_id="http_adapter",
            observed_at=START,
            semantics="http_roundtrip_including_transport",
            scope="request",
            correlation=Correlation(task_id="task-a"),
        )
        self.assertEqual((sample.value, sample.source_kind, sample.unit), (12.5, "local", "milliseconds"))
        self.assertNotIn("pure_inference", sample.semantics)
        missing = local_timing(
            "queue_ms", elapsed_ms=None, source_id="scheduler", observed_at=START, semantics="queue_wait", scope="task"
        )
        self.assertEqual((missing.value, missing.quality), (None, "missing"))

    def test_timezone_and_window_validation_are_explicit(self):
        normalized = counter(observed_at="2026-12-03T01:00:00+01:00")
        self.assertEqual(normalized.observed_at, START)
        with self.assertRaises(ValueError):
            counter(window_start=START)
        with self.assertRaises(ValueError):
            counter(window_start=LATER, window_end=START)

    def test_journal_projection_does_not_invent_historical_sources(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = TelemetryStore(Path(temporary) / "state.sqlite3")
            task = store.start_task(backend="private-backend-name", usage_scope="aggregate")
            ended = store.finish_task(task.task_id, status="failed", metrics=TaskMetrics(input_tokens=7, retries=0))
            samples = task_measurements(ended)
        by_name = {sample.metric: sample for sample in samples}
        self.assertEqual(
            (by_name["input_tokens"].source_kind, by_name["input_tokens"].quality), ("unknown", "unclassified")
        )
        self.assertEqual(by_name["input_tokens"].semantics, "journal_aggregate_input_tokens")
        self.assertEqual((by_name["duration_ms"].source_kind, by_name["duration_ms"].quality), ("local", "measured"))
        self.assertEqual((by_name["energy_joules"].value, by_name["energy_joules"].quality), (None, "missing"))
        self.assertEqual((by_name["retries"].value, by_name["retries"].quality), (0, "unclassified"))
        self.assertNotIn("private-backend-name", json.dumps([sample.to_dict() for sample in samples]))

    def test_task_owned_inference_http_phases_preserve_zero_and_missing(self):
        samples = inference_http_measurements(
            {"attempts": 2, "headers": 1, "completed": 0}, observed_at=START, task_id="task-a"
        )
        self.assertEqual([sample.value for sample in samples], [2, 1, 0])
        self.assertTrue(all(sample.scope == "task" and sample.scope_id == "task-a" for sample in samples))
        self.assertTrue(all(sample.source_kind == "local" for sample in samples))
        missing = inference_http_measurements(None, observed_at=START, task_id="task-a")
        self.assertTrue(all(sample.value is None and sample.quality == "missing" for sample in missing))
        invalid = inference_http_measurements({"attempts": True, "headers": -1}, observed_at=START, task_id="task-a")
        self.assertEqual([sample.quality for sample in invalid], ["invalid", "invalid", "missing"])


if __name__ == "__main__":
    unittest.main()
