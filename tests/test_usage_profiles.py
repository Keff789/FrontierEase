import csv
import json
from dataclasses import replace
from io import StringIO
from math import isclose

from frontierease.usage.evaluation import WorkerConfigKey
from frontierease.usage.profiles import ProfileObservation, build_profiles, pareto_front, profile_table


_OBSERVATION = ProfileObservation(
    workflow_id="workflow-1",
    config=WorkerConfigKey(provider="example", model="worker", model_version="v1"),
    task_category="implementation",
    complexity="S",
    technical_success=None,
    verified_success=None,
    first_pass=None,
    requirement_completeness=None,
    quality={},
    interventions=None,
    retries=None,
    premium_tokens=None,
    worker_tokens=None,
    cost_usd=None,
    cost_basis=None,
    duration_s=None,
    energy_j=None,
    observed_at=None,
)


def test_wilson_intervals_use_only_known_values() -> None:
    observations = [
        replace(_OBSERVATION, technical_success=True, verified_success=False, first_pass=True),
        replace(_OBSERVATION, technical_success=False, verified_success=False, first_pass=True),
        _OBSERVATION,
    ]
    metrics = build_profiles(observations)["profiles"][0]["metrics"]
    technical = metrics["technical_success"]
    assert (technical["k"], technical["n"], technical["rate"]) == (1, 2, 0.5)
    assert (technical["n_known"], technical["n_unknown"], technical["coverage"]) == (2, 1, 2 / 3)
    assert isclose(technical["wilson95_low"], 0.09453120573423074)
    assert isclose(technical["wilson95_high"], 0.9054687942657693)
    assert metrics["verified_success"]["wilson95_low"] == 0
    assert isclose(metrics["verified_success"]["wilson95_high"], 0.6576197724933469)
    assert isclose(metrics["first_pass"]["wilson95_low"], 0.3423802275066531)
    assert metrics["first_pass"]["wilson95_high"] == 1


def test_config_is_always_part_of_the_key() -> None:
    second = replace(_OBSERVATION, config=replace(_OBSERVATION.config, model_version="v2"))
    third = replace(second, config=replace(second.config, endpoint="private"))
    for group_by in (("config", "task_category", "complexity"), ("task_category",), ()):
        profiles = build_profiles([_OBSERVATION, second, third], group_by=group_by)["profiles"]
        assert [profile["n_observations"] for profile in profiles] == [1, 1, 1]
        assert {profile["key"]["config"]["model_version"] for profile in profiles} == {"v1", "v2"}


def test_explicit_config_aggregation_records_dropped_fields() -> None:
    second = replace(_OBSERVATION, config=replace(_OBSERVATION.config, model_version="v2"))
    third = replace(second, config=replace(second.config, endpoint="private"))
    result = build_profiles([_OBSERVATION, second, third], ignore_config_fields=("model_version",), min_n=2)
    assert result["aggregation"] == {"dropped_config_fields": ["model_version"]}
    one, two = sorted(result["profiles"], key=lambda profile: profile["n_observations"])
    assert one["n_observations"] == 1
    assert two["n_observations"] == 2
    assert two["sufficient"] is True
    assert "model_version" not in two["key"]["config"]


def test_single_observation_caveats_and_unknown_metrics() -> None:
    observation = replace(_OBSERVATION, technical_success=True, quality={"correctness": None})
    profile = build_profiles([observation])["profiles"][0]
    assert profile["sufficient"] is False
    assert profile["caveats"][:2] == ["small_sample", "single_observation"]
    assert "partial_coverage:technical_success" not in profile["caveats"]
    assert "partial_coverage:quality.correctness" in profile["caveats"]
    assert profile["measurement_period"] == {"first": None, "last": None}
    metrics = profile["metrics"]
    assert metrics["verified_success"] == {
        "n_known": 0, "n_unknown": 1, "coverage": 0, "k": 0, "n": 0,
        "rate": None, "wilson95_low": None, "wilson95_high": None,
    }
    assert metrics["quality"]["correctness"]["mean"] is None
    assert metrics["requirement_completeness"]["min"] is None
    assert metrics["interventions"]["total"] is None
    assert metrics["duration_s"]["p90"] is None
    assert metrics["energy_j"]["total"] is None


def test_cost_bases_are_kept_separate() -> None:
    observations = [
        replace(_OBSERVATION, cost_basis="measured", cost_usd=1.0),
        replace(_OBSERVATION, cost_basis="measured", cost_usd=2.0),
        replace(_OBSERVATION, cost_basis="estimated", cost_usd=10.0),
        replace(_OBSERVATION, cost_basis="estimated"),
        replace(_OBSERVATION, cost_usd=20.0),
    ]
    profile = build_profiles(observations)["profiles"][0]
    cost = profile["metrics"]["cost_usd"]
    assert "total" not in cost
    assert cost["coverage"] == 4 / 5
    by_basis = {entry["cost_basis"]: entry for entry in cost["by_basis"]}
    assert {basis: stats["total"] for basis, stats in by_basis.items()} == {
        None: 20.0, "estimated": 10.0, "measured": 3.0,
    }
    assert by_basis["estimated"]["coverage"] == 0.5
    assert by_basis["measured"]["median"] == 1.5
    assert "partial_coverage:cost_usd" in profile["caveats"]


def test_numeric_summaries_and_measurement_period() -> None:
    observations = [
        replace(
            _OBSERVATION, observed_at="2026-02-02", quality={"correctness": 1.0}, requirement_completeness=1.0,
            interventions=0, retries=2, premium_tokens=100, worker_tokens=10, duration_s=5.0, energy_j=2.0,
        ),
        replace(_OBSERVATION, observed_at="2026-01-30", requirement_completeness=0.0, premium_tokens=200),
        _OBSERVATION,
    ]
    profile = build_profiles(observations)["profiles"][0]
    assert profile["measurement_period"] == {"first": "2026-01-30", "last": "2026-02-02"}
    metrics = profile["metrics"]
    assert isclose(metrics["requirement_completeness"]["stdev"], 0.7071067811865476)
    assert metrics["requirement_completeness"]["mean"] == 0.5
    assert metrics["quality"]["correctness"] == {
        "n_known": 1, "n_unknown": 2, "coverage": 1 / 3, "mean": 1.0, "stdev": None, "min": 1.0, "max": 1.0,
    }
    assert metrics["interventions"]["total"] == 0
    assert metrics["retries"]["mean"] == 2
    assert metrics["premium_tokens"]["median"] == 150
    assert metrics["premium_tokens"]["p90"] == 190
    assert metrics["worker_tokens"]["mean"] == 10
    assert metrics["duration_s"]["p90"] == 5
    assert metrics["energy_j"]["total"] == 2


def test_pareto_excludes_failed_gates_and_reports_unknown_objectives() -> None:
    passed = {"acceptance_passed": True, "security_passed": True}
    points = [
        dict(passed, cost=1, quality=0.8),
        dict(passed, cost=2, quality=1),
        dict(passed, cost=3, quality=0.8),
        dict(passed, cost=0, quality=1, acceptance_passed=False),
        dict(passed, cost=0, quality=1, security_passed=1),
        dict(passed, cost=None, quality=1),
        dict(passed, cost=1),
        dict(passed, cost=1, quality=0.8),
        {"acceptance_passed": True, "cost": None, "quality": 1},
    ]
    assert pareto_front(points, {"cost": "min", "quality": "max"}, list(passed)) == ([0, 1, 7], [5, 6])


def test_results_and_csv_columns_are_deterministic() -> None:
    observations = [
        replace(_OBSERVATION, task_category=None, quality={"a": 1.0}, cost_usd=0, cost_basis="measured"),
        replace(_OBSERVATION, quality={"b": 1.0}, cost_usd=1.0, cost_basis="estimated"),
        replace(_OBSERVATION, quality={"a": 0.0, "b": 0.5}),
    ]
    profiles = build_profiles(observations, ignore_config_fields=("model_version", "environment"))
    reversed_profiles = build_profiles(reversed(observations), ignore_config_fields=("environment", "model_version"))
    assert json.dumps(profiles, allow_nan=False) == json.dumps(reversed_profiles, allow_nan=False)
    rows = profile_table(profiles)
    assert rows == profile_table(reversed_profiles)
    assert len(rows) == 2
    assert list(rows[0]) == list(rows[1]) == sorted(rows[0])
    assert all(not isinstance(value, (dict, list)) for row in rows for value in row.values())
    assert {row['cost_usd.by_basis."estimated".total'] for row in rows} == {None, 1.0}
    csv.DictWriter(StringIO(), fieldnames=list(rows[0])).writerows(rows)
    assert profile_table(build_profiles([])) == []
