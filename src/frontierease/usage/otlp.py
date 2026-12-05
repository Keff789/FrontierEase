"""Decode OTLP/JSON log exports into flat records (allowlisted attributes only, no I/O)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def _value(raw: Any) -> Any:
    if not isinstance(raw, dict) or len(raw) != 1:
        return None
    kind, value = next(iter(raw.items()))
    if kind == "intValue":
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    if kind == "doubleValue":
        return float(value) if type(value) in (int, float) else None
    if kind == "stringValue":
        return value if isinstance(value, str) else None
    if kind == "boolValue":
        return value if isinstance(value, bool) else None
    return None


def count(value: Any) -> int | None:
    """A nonnegative integer count from an int or numeric string; anything else is unknown (None)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = int(value)
        except ValueError:
            return None
    return value if isinstance(value, int) and 0 <= value <= 2**63 - 1 else None


def number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    return float(value) if isinstance(value, (int, float)) and 0 <= value < 1e308 else None


def iso_from_nanos(raw: Any) -> str | None:
    try:
        if int(raw) <= 0:
            return None
        return datetime.fromtimestamp(int(raw) / 1e9, UTC).isoformat()
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def log_records(payload: dict[str, Any] | list[Any], keep: frozenset[str]) -> list[dict[str, Any]]:
    """Flatten resourceLogs->scopeLogs->logRecords into dicts of kept attributes plus '_time'."""
    out: list[dict[str, Any]] = []
    for item in payload if isinstance(payload, list) else [payload]:
        if not isinstance(item, dict):
            continue
        for resource in item.get("resourceLogs") or []:
            for scope in (resource or {}).get("scopeLogs") or []:
                for record in (scope or {}).get("logRecords") or []:
                    attributes = {}
                    for attribute in (record or {}).get("attributes") or []:
                        key = attribute.get("key") if isinstance(attribute, dict) else None
                        if key in keep:
                            attributes[key] = _value(attribute.get("value"))
                    attributes["_time"] = iso_from_nanos(record.get("timeUnixNano")) or iso_from_nanos(
                        record.get("observedTimeUnixNano")
                    )
                    out.append(attributes)
    return out
