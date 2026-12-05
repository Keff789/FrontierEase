"""Versioned price catalog and token cost estimation."""

from __future__ import annotations

import fnmatch
import json
import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

from frontierease.usage.events import UsageEvent

PriceKind = Literal["api_equivalent", "metered"]
_CATALOG_KEYS = frozenset({"catalog_version", "entries"})
_ENTRY_KEYS = frozenset(
    {"id", "provider", "model_pattern", "effective_from", "effective_to", "currency", "per_million", "source", "kind"}
)
_PRICE_CATEGORIES = ("input", "cache_read", "cache_write", "output")
_PRICE_KEYS = frozenset(_PRICE_CATEGORIES)
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TOKEN_CATEGORY_FIELDS = (
    ("input", "input_tokens"),
    ("cache_read", "cache_read_tokens"),
    ("cache_write", "cache_write_tokens"),
    ("output", "output_tokens"),
)


@dataclass(frozen=True)
class PriceEntry:
    """One effective-dated pricing rule for a provider and model pattern."""

    id: str
    provider: str
    model_pattern: str
    effective_from: date
    effective_to: date | None
    currency: str
    per_million: dict[str, float | None]
    source: str
    kind: PriceKind


@dataclass(frozen=True)
class CostEstimate:
    """Estimated cost for a UsageEvent against a PriceEntry."""

    amount_usd: float | None
    kind: str
    entry_id: str | None
    missing: tuple[str, ...]
    breakdown: dict[str, float] = field(default_factory=dict)


@dataclass(frozen=True)
class Catalog:
    """Validated price catalog."""

    catalog_version: int
    entries: tuple[PriceEntry, ...]

    def find(self, model: str, on: date) -> PriceEntry | None:
        """Return the most specific (longest pattern) active entry for model on date."""
        matches = [
            entry
            for entry in self.entries
            if fnmatch.fnmatchcase(model, entry.model_pattern)
            and entry.effective_from <= on
            and (entry.effective_to is None or on <= entry.effective_to)
        ]
        if not matches:
            return None
        return max(matches, key=lambda entry: len(entry.model_pattern))


def _require_nonempty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _parse_strict_date(value: Any, name: str) -> date:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise ValueError(f"{name} must be YYYY-MM-DD, got {value!r}")
    return date.fromisoformat(value)


def _parse_price(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"per_million.{name} must be a number or null, got {value!r}")
    price = float(value)
    if not math.isfinite(price) or price < 0:
        raise ValueError(f"per_million.{name} must be finite and >= 0, got {value!r}")
    return price


def _check_keys(obj: Any, expected: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError(f"{label} must be an object")
    keys = set(obj.keys())
    unknown = keys - expected
    missing = expected - keys
    if unknown:
        raise ValueError(f"{label} has unknown keys: {sorted(unknown)}")
    if missing:
        raise ValueError(f"{label} missing keys: {sorted(missing)}")
    return obj


def _intervals_overlap(a_from: date, a_to: date | None, b_from: date, b_to: date | None) -> bool:
    if a_to is not None and a_to < b_from:
        return False
    if b_to is not None and b_to < a_from:
        return False
    return True


def load_catalog(path: Path | None = None) -> Catalog:
    """Load and strictly validate a price catalog JSON file."""
    target = Path(__file__).with_name("prices.default.json") if path is None else Path(path)
    raw = json.loads(target.read_text(encoding="utf-8"))
    root = _check_keys(raw, _CATALOG_KEYS, "catalog")
    version = root["catalog_version"]
    if isinstance(version, bool) or version != 1:
        raise ValueError(f"unsupported catalog_version: {version!r}")
    raw_entries = root["entries"]
    if not isinstance(raw_entries, list):
        raise ValueError("entries must be a list")

    entries: list[PriceEntry] = []
    seen_ids: set[str] = set()
    by_key: dict[tuple[str, str], list[PriceEntry]] = {}

    for idx, item in enumerate(raw_entries):
        obj = _check_keys(item, _ENTRY_KEYS, f"entries[{idx}]")
        entry_id = _require_nonempty_str(obj["id"], f"entries[{idx}].id")
        if entry_id in seen_ids:
            raise ValueError(f"duplicate entry id: {entry_id!r}")
        seen_ids.add(entry_id)

        provider = _require_nonempty_str(obj["provider"], f"entries[{idx}].provider")
        model_pattern = _require_nonempty_str(obj["model_pattern"], f"entries[{idx}].model_pattern")
        source = _require_nonempty_str(obj["source"], f"entries[{idx}].source")
        if obj["currency"] != "USD":
            raise ValueError(f"entries[{idx}].currency must be 'USD', got {obj['currency']!r}")
        kind = obj["kind"]
        if kind not in ("api_equivalent", "metered"):
            raise ValueError(f"entries[{idx}].kind invalid: {kind!r}")

        eff_from = _parse_strict_date(obj["effective_from"], f"entries[{idx}].effective_from")
        eff_to = None if obj["effective_to"] is None else _parse_strict_date(obj["effective_to"], "effective_to")
        if eff_to is not None and eff_to < eff_from:
            raise ValueError(f"entries[{idx}] effective_to {eff_to} precedes effective_from {eff_from}")

        pm_raw = _check_keys(obj["per_million"], _PRICE_KEYS, f"entries[{idx}].per_million")
        per_million = {cat: _parse_price(pm_raw[cat], cat) for cat in _PRICE_CATEGORIES}

        entry = PriceEntry(
            id=entry_id,
            provider=provider,
            model_pattern=model_pattern,
            effective_from=eff_from,
            effective_to=eff_to,
            currency="USD",
            per_million=per_million,
            source=source,
            kind=kind,
        )
        group = by_key.setdefault((provider, model_pattern), [])
        for existing in group:
            if _intervals_overlap(existing.effective_from, existing.effective_to, eff_from, eff_to):
                raise ValueError(f"overlapping validity for ({provider!r}, {model_pattern!r}): {existing.id} and {entry_id}")
        group.append(entry)
        entries.append(entry)

    return Catalog(catalog_version=1, entries=tuple(entries))


def _event_date(timestamp: str) -> date | None:
    try:
        return datetime.fromisoformat(timestamp.replace("Z", "+00:00")).date()
    except ValueError:
        return None


def estimate_cost(event: UsageEvent, catalog: Catalog) -> CostEstimate:
    """Estimate USD cost for event using catalog; unknown tokens or missing prices yield None."""
    if event.model is None or event.timestamp is None:
        return CostEstimate(amount_usd=None, kind="unknown", entry_id=None, missing=())
    on_date = _event_date(event.timestamp)
    if on_date is None:
        return CostEstimate(amount_usd=None, kind="unknown", entry_id=None, missing=())

    entry = catalog.find(event.model, on_date)
    if entry is None:
        return CostEstimate(amount_usd=None, kind="unknown", entry_id=None, missing=())

    non_none = [(cat, getattr(event, attr)) for cat, attr in _TOKEN_CATEGORY_FIELDS if getattr(event, attr) is not None]
    if not non_none:
        return CostEstimate(amount_usd=None, kind="unknown", entry_id=entry.id, missing=())

    missing = tuple(cat for cat, _ in non_none if entry.per_million[cat] is None)
    if missing:
        return CostEstimate(amount_usd=None, kind="unknown", entry_id=entry.id, missing=missing)

    breakdown = {cat: (tokens * float(entry.per_million[cat] or 0.0)) / 1_000_000.0 for cat, tokens in non_none}
    return CostEstimate(
        amount_usd=sum(breakdown.values()),
        kind=entry.kind,
        entry_id=entry.id,
        missing=(),
        breakdown=breakdown,
    )
