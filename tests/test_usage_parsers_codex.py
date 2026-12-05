"""Tests for Codex OTLP log and exec-JSONL usage parsers."""

from __future__ import annotations

import json
from pathlib import Path

from frontierease.usage.otlp import iso_from_nanos
from frontierease.usage.parsers_codex import parse_codex_exec_jsonl, parse_codex_otlp_logs

FIXTURES = Path(__file__).parent / "fixtures" / "usage"


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text())


def _lines(name: str) -> list[str]:
    return (FIXTURES / name).read_text().splitlines()


def _attr(key: str, value: object) -> dict[str, object]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": value}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": value}}


def _record(
    event: str = "codex.sse_event", kind: str = "response.completed", nanos: str = "0", **attrs: object
) -> dict[str, object]:
    attributes = [_attr("event.name", event), _attr("event.kind", kind), *(_attr(k, v) for k, v in attrs.items())]
    return {"timeUnixNano": nanos, "attributes": attributes}


def _payload(*records: dict[str, object]) -> list[dict[str, object]]:
    return [{"resourceLogs": [{"scopeLogs": [{"logRecords": list(records)}]}]}]


def test_otlp_fixture_exact_values() -> None:
    events = parse_codex_otlp_logs(_load("codex_otlp_logs.json"))
    assert len(events) == 2
    e = events[1]
    assert e.source == "codex_otel" and e.scope == "request"
    assert e.caller == "codex" and e.role == "caller"
    assert e.session_id == "01a2479e-9d3a-7a63-b432-0b158b80f1d4"
    assert e.request_id is None
    assert e.model == "gpt-6.2-sol"
    assert e.timestamp == "2026-12-05T19:11:50.558088+00:00"
    assert e.input_tokens == 4476
    assert e.cache_read_tokens == 13696
    assert e.cache_write_tokens == 0
    assert e.output_tokens == 5
    assert e.reasoning_tokens == 0


def test_exec_fixture_exact_values() -> None:
    events = parse_codex_exec_jsonl(_lines("codex_exec.jsonl"), project_id="proj-1")
    assert len(events) == 1
    e = events[0]
    assert e.source == "codex_json" and e.scope == "turn"
    assert e.session_id == "01a2479e-9d3a-7a63-b432-0b158b80f1d4"
    assert e.request_id == "01a2479e-9d3a-7a63-b432-0b158b80f1d4:turn1"
    assert e.model is None and e.timestamp is None
    assert e.project_id == "proj-1"
    assert e.input_tokens == 4476
    assert e.cache_read_tokens == 13696
    assert e.cache_write_tokens == 0
    assert e.output_tokens == 5
    assert e.reasoning_tokens == 0


def test_otlp_string_counts_are_parsed() -> None:
    event = parse_codex_otlp_logs(
        _payload(_record(input_token_count="10", cached_token_count="2", output_token_count="3"))
    )[0]
    assert event.input_tokens == 8
    assert event.cache_read_tokens == 2
    assert event.output_tokens == 3


def test_missing_cached_input_is_unknown() -> None:
    event = parse_codex_otlp_logs(_payload(_record(input_token_count="10", output_token_count="1")))[0]
    assert event.input_tokens is None
    assert event.cache_read_tokens is None


def test_garbage_is_ignored() -> None:
    payload = _payload(
        _record(input_token_count="abc", cached_token_count="2", output_token_count="1"),
        _record(input_token_count="abc", cached_token_count="x", output_token_count=1.5),
        _record(event="codex.other"),
        _record(kind="response.output"),
    )
    events = parse_codex_otlp_logs(payload)
    assert len(events) == 1
    assert events[0].input_tokens is None and events[0].cache_read_tokens == 2 and events[0].output_tokens == 1
    assert parse_codex_exec_jsonl(["not-json{", "[]", "null"]) == []


def test_two_turns_distinct_and_reparse_equal_keys() -> None:
    lines = [
        json.dumps({"type": "thread.started", "thread_id": "t"}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 2}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 20, "cached_input_tokens": 5}}),
    ]
    first = parse_codex_exec_jsonl(lines)
    assert [e.request_id for e in first] == ["t:turn1", "t:turn2"]
    assert first[0].dedupe_key() != first[1].dedupe_key()
    again = parse_codex_exec_jsonl(lines)
    assert [e.dedupe_key() for e in first] == [e.dedupe_key() for e in again]
