"""Tests for versioned price catalog loading, validation, lookup and cost estimation."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from frontierease.usage.events import UsageEvent
from frontierease.usage.prices import estimate_cost, load_catalog


def _entry(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "e1",
        "provider": "anthropic",
        "model_pattern": "claude-sonnet-4*",
        "effective_from": "2026-01-01",
        "effective_to": None,
        "currency": "USD",
        "per_million": {"input": 3.0, "cache_read": 0.3, "cache_write": 3.75, "output": 15.0},
        "source": "https://example.com/pricing",
        "kind": "api_equivalent",
    }
    base.update(overrides)
    return base


def _write_catalog(tmp_path: Path, entries: list[dict[str, Any]], version: int = 1) -> Path:
    path = tmp_path / "prices.json"
    path.write_text(json.dumps({"catalog_version": version, "entries": entries}), encoding="utf-8")
    return path


def _event(**overrides: Any) -> UsageEvent:
    base: dict[str, Any] = {
        "source": "claude_otel",
        "caller": "claude_code",
        "role": "caller",
        "session_id": "s1",
        "request_id": "r1",
        "model": "claude-sonnet-4-6",
        "timestamp": "2026-03-15T10:00:00Z",
        "input_tokens": 1_000_000,
        "output_tokens": 500_000,
    }
    base.update(overrides)
    return UsageEvent(**base)


def test_default_catalog_is_empty() -> None:
    catalog = load_catalog()
    assert catalog.catalog_version == 1
    assert catalog.entries == ()
    assert catalog.find("claude-sonnet-4-6", date(2026, 3, 15)) is None


@pytest.mark.parametrize(
    "bad_payload",
    [
        {"catalog_version": 2, "entries": []},
        {"catalog_version": 1, "entries": [], "extra": 1},
        {"catalog_version": 1, "entries": [_entry(unknown_key=1)]},
        {"catalog_version": 1, "entries": [_entry(currency="EUR")]},
        {"catalog_version": 1, "entries": [_entry(kind="free")]},
        {"catalog_version": 1, "entries": [_entry(effective_from="20260101")]},
        {"catalog_version": 1, "entries": [_entry(effective_from="2026-02-01", effective_to="2026-01-31")]},
        {
            "catalog_version": 1,
            "entries": [_entry(per_million={"input": -1.0, "cache_read": 0.0, "cache_write": 0.0, "output": 1.0})],
        },
        {
            "catalog_version": 1,
            "entries": [_entry(per_million={"input": 1.0, "cache_read": 0.0, "cache_write": 0.0, "output": 1.0, "x": 1})],
        },
    ],
)
def test_catalog_validation_errors(tmp_path: Path, bad_payload: dict[str, Any]) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(bad_payload), encoding="utf-8")
    with pytest.raises(ValueError):
        load_catalog(path)


def test_non_finite_price_rejected(tmp_path: Path) -> None:
    path = tmp_path / "nan.json"
    entry = _entry(per_million={"input": 1.0, "cache_read": 0.0, "cache_write": 0.0, "output": 1.0})
    text = json.dumps({"catalog_version": 1, "entries": [entry]}).replace("1.0", "NaN", 1)
    path.write_text(text, encoding="utf-8")
    with pytest.raises(ValueError):
        load_catalog(path)


def test_overlap_rejection_and_adjacent_dates_allowed(tmp_path: Path) -> None:
    overlapping = _write_catalog(
        tmp_path,
        [
            _entry(id="a", effective_from="2026-01-01", effective_to="2026-02-01"),
            _entry(id="b", effective_from="2026-02-01", effective_to=None),
        ],
    )
    with pytest.raises(ValueError):
        load_catalog(overlapping)

    adjacent = _write_catalog(
        tmp_path,
        [
            _entry(id="a", effective_from="2026-01-01", effective_to="2026-01-31"),
            _entry(id="b", effective_from="2026-02-01", effective_to=None),
        ],
    )
    catalog = load_catalog(adjacent)
    assert catalog.find("claude-sonnet-4-6", date(2026, 1, 31)).id == "a"  # type: ignore[union-attr]
    assert catalog.find("claude-sonnet-4-6", date(2026, 2, 1)).id == "b"  # type: ignore[union-attr]
    assert catalog.find("claude-sonnet-4-6", date(2025, 12, 31)) is None


def test_most_specific_pattern_wins(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        [
            _entry(id="broad", model_pattern="claude-*"),
            _entry(id="specific", model_pattern="claude-sonnet-4-6*"),
        ],
    )
    catalog = load_catalog(path)
    match = catalog.find("claude-sonnet-4-6-20260101", date(2026, 3, 15))
    assert match is not None
    assert match.id == "specific"


def test_estimate_cost_no_double_count_reasoning_and_breakdown(tmp_path: Path) -> None:
    path = _write_catalog(tmp_path, [_entry(id="sonnet", kind="metered")])
    catalog = load_catalog(path)

    ev = _event(
        input_tokens=1_000_000,
        cache_read_tokens=2_000_000,
        cache_write_tokens=None,
        output_tokens=500_000,
        reasoning_tokens=300_000,
    )
    est = estimate_cost(ev, catalog)
    assert est.entry_id == "sonnet"
    assert est.kind == "metered"
    assert est.missing == ()
    assert est.breakdown == pytest.approx({"input": 3.0, "cache_read": 0.6, "output": 7.5})
    assert est.amount_usd == pytest.approx(11.1)


def test_missing_price_or_unknown_tokens_yield_unknown(tmp_path: Path) -> None:
    path = _write_catalog(
        tmp_path,
        [
            _entry(
                id="partial",
                per_million={"input": 3.0, "cache_read": None, "cache_write": 3.75, "output": None},
            )
        ],
    )
    catalog = load_catalog(path)

    est_missing = estimate_cost(_event(cache_read_tokens=100, output_tokens=200), catalog)
    assert est_missing.amount_usd is None
    assert est_missing.kind == "unknown"
    assert est_missing.entry_id == "partial"
    assert est_missing.missing == ("cache_read", "output")

    est_unknown_tokens = estimate_cost(_event(input_tokens=None, output_tokens=None), catalog)
    assert est_unknown_tokens.amount_usd is None
    assert est_unknown_tokens.kind == "unknown"
