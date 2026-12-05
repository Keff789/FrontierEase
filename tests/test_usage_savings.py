"""Tests for paired-run usage savings evaluation and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from frontierease.usage.events import UsageEvent
from frontierease.usage.ledger import UsageLedger
from frontierease.usage.prices import load_catalog
from frontierease.usage.savings import (
    BASIS_NOTE,
    compute_savings,
    load_manifest,
    main,
    render_text,
    run_savings_cli,
)


def _arm(
    *,
    sessions: list[str] | None = None,
    worker_task_ids: list[str] | None = None,
    verified: bool | None = True,
    wall_s: float | None = 10.0,
    interventions: int | None = 0,
    rework: int | None = 0,
    cache_cold: bool | None = True,
) -> dict[str, Any]:
    return {
        "sessions": [] if sessions is None else sessions,
        "worker_task_ids": [] if worker_task_ids is None else worker_task_ids,
        "verified": verified,
        "wall_s": wall_s,
        "interventions": interventions,
        "rework": rework,
        "cache_cold": cache_cold,
    }


def _manifest(pairs: list[dict[str, Any]]) -> dict[str, Any]:
    return {"version": 1, "pairs": pairs}


def _pair(
    pair_id: str = "p1",
    *,
    caller: str = "claude_code",
    model: str | None = "claude-sonnet-4-5",
    reasoning: str | None = "medium",
    baseline: dict[str, Any] | None = None,
    treatment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "pair_id": pair_id,
        "task": "fix bug",
        "caller": caller,
        "model": model,
        "reasoning": reasoning,
        "arms": {
            "baseline": baseline or _arm(sessions=["b1"]),
            "treatment": treatment or _arm(sessions=["t1"]),
        },
    }


def _ev(
    *,
    session_id: str | None = "b1",
    role: str = "caller",
    caller: str = "claude_code",
    scope: str = "request",
    model: str | None = "claude-sonnet-4-5",
    timestamp: str | None = "2026-06-01T12:00:00Z",
    task_id: str | None = None,
    request_id: str | None = None,
    input_tokens: int | None = 100,
    cache_read_tokens: int | None = 0,
    cache_write_tokens: int | None = 0,
    output_tokens: int | None = 50,
    reasoning_tokens: int | None = 10,
    cost_usd: float | None = None,
    cost_kind: str = "unknown",
) -> UsageEvent:
    return UsageEvent(
        source="frontierease_task" if role == "worker" else "claude_otel",
        caller=caller,  # type: ignore[arg-type]
        role=role,  # type: ignore[arg-type]
        session_id=session_id,
        request_id=request_id,
        model=model,
        timestamp=timestamp,
        scope=scope,  # type: ignore[arg-type]
        task_id=task_id,
        input_tokens=input_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_write_tokens=cache_write_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        cost_usd=cost_usd,
        cost_kind=cost_kind,  # type: ignore[arg-type]
    )


def test_no_baseline_yields_no_verified_claim() -> None:
    manifest = _manifest([_pair("p1")])
    events = [_ev(session_id="t1", input_tokens=40, output_tokens=10)]
    res = compute_savings(manifest, events)

    pair = res["pairs"][0]
    assert pair["status"] == "no_verified_claim"
    assert "baseline_usage_unknown" in pair["reasons"]
    assert res["aggregate"]["status"] == "no_verified_claim"
    assert res["aggregate"]["n_claims"] == 0
    assert res["aggregate"]["n_pairs"] == 1
    assert res["aggregate"]["historical_estimates_excluded"] is True
    assert res["basis"] == BASIS_NOTE


def test_negative_savings_kept_negative() -> None:
    manifest = _manifest([_pair("p1")])
    events = [
        _ev(session_id="b1", input_tokens=100, cache_read_tokens=0, cache_write_tokens=0, output_tokens=50),
        _ev(session_id="t1", input_tokens=200, cache_read_tokens=0, cache_write_tokens=0, output_tokens=100),
    ]
    res = compute_savings(manifest, events)
    pair = res["pairs"][0]
    assert pair["status"] == "verified_savings_measured"
    assert pair["savings"]["premium_total_tokens"]["absolute"] == -150
    assert pair["savings"]["premium_total_tokens"]["relative"] == pytest.approx(-1.0)
    assert pair["savings"]["by_category"]["input"]["absolute"] == -100
    assert pair["savings"]["by_category"]["output"]["absolute"] == -50

    text = render_text(res)
    assert "-150" in text
    assert "-100.0%" in text


def test_unverified_arm_blocks_claim() -> None:
    manifest = _manifest(
        [
            _pair("p_base_unverified", baseline=_arm(sessions=["b1"], verified=False)),
            _pair("p_treat_null", treatment=_arm(sessions=["t2"], verified=None)),
        ]
    )
    events = [
        _ev(session_id="b1"),
        _ev(session_id="t1"),
        _ev(session_id="b2"),
        _ev(session_id="t2"),
    ]
    res = compute_savings(manifest, events)
    assert res["pairs"][0]["status"] == "no_verified_claim"
    assert "baseline_not_verified" in res["pairs"][0]["reasons"]
    assert res["pairs"][1]["status"] == "no_verified_claim"
    assert "treatment_not_verified" in res["pairs"][1]["reasons"]
    assert res["aggregate"]["status"] == "no_verified_claim"


def test_deoverlap_prefers_request_over_turn_over_session() -> None:
    manifest = _manifest([_pair("p1")])
    events = [
        _ev(session_id="b1", scope="session", input_tokens=9999, output_tokens=9999),
        _ev(session_id="b1", scope="turn", input_tokens=500, output_tokens=500),
        _ev(session_id="b1", scope="request", request_id="r1", input_tokens=120, output_tokens=30),
        _ev(session_id="t1", scope="session", input_tokens=9999, output_tokens=9999),
        _ev(session_id="t1", scope="turn", request_id="tu1", input_tokens=60, output_tokens=15),
    ]
    res = compute_savings(manifest, events)
    pair = res["pairs"][0]
    assert pair["arms"]["baseline"]["premium"]["total_tokens"] == 150
    assert pair["arms"]["treatment"]["premium"]["total_tokens"] == 75
    assert pair["savings"]["premium_total_tokens"]["absolute"] == 75


def test_worker_tokens_separated_from_premium() -> None:
    manifest = _manifest(
        [
            _pair(
                "p1",
                baseline=_arm(sessions=["b1"]),
                treatment=_arm(sessions=["t1"], worker_task_ids=["w1"]),
            )
        ]
    )
    events = [
        _ev(session_id="b1", input_tokens=200, cache_read_tokens=0, cache_write_tokens=0, output_tokens=100),
        _ev(session_id="t1", input_tokens=50, cache_read_tokens=0, cache_write_tokens=0, output_tokens=50),
        _ev(
            role="worker",
            caller="other",
            session_id="t1",
            task_id="w1",
            input_tokens=400,
            cache_read_tokens=0,
            cache_write_tokens=0,
            output_tokens=100,
            cost_usd=0.05,
            cost_kind="metered",
        ),
    ]
    res = compute_savings(manifest, events)
    pair = res["pairs"][0]
    assert pair["arms"]["treatment"]["premium"]["total_tokens"] == 100
    assert pair["arms"]["treatment"]["worker"]["total_tokens"] == 500
    assert pair["arms"]["treatment"]["worker"]["metered_cost_usd"] == pytest.approx(0.05)
    assert pair["savings"]["premium_total_tokens"]["absolute"] == 200
    wf = pair["total_observed_workflow_tokens"]
    assert wf["label"] == "premium + worker"
    assert wf["baseline"] == 300
    assert wf["treatment"] == 600
    assert wf["absolute_savings"] == -300


def test_unknown_stays_null_and_missing_prices(tmp_path: Path) -> None:
    cat_path = tmp_path / "prices.json"
    cat_path.write_text(
        json.dumps(
            {
                "catalog_version": 1,
                "entries": [
                    {
                        "id": "sonnet-partial",
                        "provider": "anthropic",
                        "model_pattern": "claude-sonnet-*",
                        "effective_from": "2026-01-01",
                        "effective_to": None,
                        "currency": "USD",
                        "per_million": {
                            "input": 3.0,
                            "cache_read": None,
                            "cache_write": None,
                            "output": 15.0,
                        },
                        "source": "test",
                        "kind": "api_equivalent",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    catalog = load_catalog(cat_path)
    manifest = _manifest([_pair("p1")])
    events = [
        _ev(
            session_id="b1",
            input_tokens=None,
            cache_read_tokens=None,
            cache_write_tokens=None,
            output_tokens=None,
        ),
        _ev(
            session_id="t1",
            input_tokens=100,
            cache_read_tokens=20,
            cache_write_tokens=None,
            output_tokens=50,
        ),
    ]
    res = compute_savings(manifest, events, catalog=catalog)
    pair = res["pairs"][0]
    assert pair["arms"]["baseline"]["premium"]["total_tokens"] is None
    assert pair["arms"]["baseline"]["premium"]["api_equivalent_cost_usd"] is None
    assert pair["arms"]["treatment"]["premium"]["tokens"]["cache_write"] is None
    assert pair["arms"]["treatment"]["premium"]["api_equivalent_cost_usd"] is None
    assert "claude-sonnet-4-5:cache_read" in pair["arms"]["treatment"]["premium"]["api_equivalent_missing_prices"]


def test_aggregate_only_over_verified_claims_and_cache_conditions() -> None:
    manifest = _manifest(
        [
            _pair(
                "p_claimed",
                baseline=_arm(sessions=["b1"], cache_cold=None),
                treatment=_arm(sessions=["t1"], cache_cold=None),
            ),
            _pair(
                "p_unverified",
                baseline=_arm(sessions=["b2"], verified=False),
                treatment=_arm(sessions=["t2"], verified=True),
            ),
            _pair(
                "p_cache_diff",
                baseline=_arm(sessions=["b3"], cache_cold=True),
                treatment=_arm(sessions=["t3"], cache_cold=False),
            ),
        ]
    )
    events = [
        _ev(session_id="b1", input_tokens=100, output_tokens=100),
        _ev(session_id="t1", input_tokens=50, output_tokens=50),
        _ev(session_id="b2", input_tokens=1000, output_tokens=1000),
        _ev(session_id="t2", input_tokens=10, output_tokens=10),
        _ev(session_id="b3", input_tokens=500, output_tokens=500),
        _ev(session_id="t3", input_tokens=100, output_tokens=100),
    ]
    res = compute_savings(manifest, events)
    assert res["pairs"][0]["status"] == "verified_savings_measured"
    assert res["pairs"][0]["caveats"] == ["cache_conditions_unknown"]
    assert res["pairs"][1]["status"] == "no_verified_claim"
    assert res["pairs"][2]["status"] == "no_verified_claim"
    assert "cache_conditions_differ" in res["pairs"][2]["reasons"]

    agg = res["aggregate"]
    assert agg["status"] == "verified_savings_measured"
    assert agg["n_pairs"] == 3
    assert agg["n_claims"] == 1
    assert agg["historical_estimates_excluded"] is True
    assert agg["baseline_premium_total_tokens"] == 200
    assert agg["treatment_premium_total_tokens"] == 100
    assert agg["premium_total_tokens"]["absolute_savings"] == 100
    assert agg["premium_total_tokens"]["relative_savings"] == pytest.approx(0.5)


def test_deterministic_output_and_render_text_limit() -> None:
    manifest = _manifest([_pair("p1"), _pair("p2", baseline=_arm(sessions=["b2"]), treatment=_arm(sessions=["t2"]))])
    events = [
        _ev(session_id="b1", input_tokens=100, output_tokens=50),
        _ev(session_id="t1", input_tokens=50, output_tokens=25),
        _ev(session_id="b2", input_tokens=200, output_tokens=100),
        _ev(session_id="t2", input_tokens=100, output_tokens=50),
    ]
    r1 = json.dumps(compute_savings(manifest, events), sort_keys=True, allow_nan=False)
    r2 = json.dumps(compute_savings(manifest, list(reversed(events))), sort_keys=True, allow_nan=False)
    assert r1 == r2

    text = render_text(json.loads(r1))
    assert len(text.splitlines()) <= 30
    assert "[VERIFIED] p1" in text
    assert "[VERIFIED] p2" in text


@pytest.mark.parametrize(
    "bad_manifest,secret_marker",
    [
        ({"version": 2, "pairs": []}, "2"),
        ({"version": 1, "pairs": [], "extra_secret_key": "SECRET_VAL"}, "SECRET_VAL"),
        (
            {
                "version": 1,
                "pairs": [_pair("dup_secret_pair_id"), _pair("dup_secret_pair_id")],
            },
            "dup_secret_pair_id",
        ),
        (
            {
                "version": 1,
                "pairs": [_pair("p1", baseline=_arm(sessions=["b1"], interventions=-1))],
            },
            "-1",
        ),
        (
            {
                "version": 1,
                "pairs": [_pair("p1", baseline=_arm(sessions=["b1"], worker_task_ids=["secret_task"]))],
            },
            "secret_task",
        ),
    ],
)
def test_manifest_validation_errors_no_value_echo(
    tmp_path: Path, bad_manifest: dict[str, Any], secret_marker: str
) -> None:
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(bad_manifest), encoding="utf-8")
    with pytest.raises(ValueError) as exc_info:
        load_manifest(p)
    if len(secret_marker) > 2:
        assert secret_marker not in str(exc_info.value)


def test_cli_requires_manifest_and_runs_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc_missing = run_savings_cli([])
    assert rc_missing == 2
    assert "manifest" in capsys.readouterr().err.lower()

    ledger_path = tmp_path / "usage.sqlite3"
    ledger = UsageLedger(ledger_path)
    ledger.add(
        [
            _ev(session_id="b1", input_tokens=100, output_tokens=50),
            _ev(session_id="t1", input_tokens=40, output_tokens=10),
        ]
    )

    manifest_path = tmp_path / "pairs.json"
    manifest_path.write_text(json.dumps(_manifest([_pair("p1")])), encoding="utf-8")

    rc_ok = main(["--manifest", str(manifest_path), "--ledger", str(ledger_path), "--json"])
    assert rc_ok == 0
    out = json.loads(capsys.readouterr().out)
    assert out["aggregate"]["status"] == "verified_savings_measured"
    assert out["aggregate"]["premium_total_tokens"]["absolute_savings"] == 100
