"""Tests for Claude Code OTLP log and result-JSON usage parsers."""

from __future__ import annotations

import json
from pathlib import Path

from frontierease.usage.otlp import iso_from_nanos
from frontierease.usage.parsers_claude import parse_claude_otlp_logs, parse_claude_result

FIXTURES = Path(__file__).parent / "fixtures" / "usage"


def _load(name: str) -> object:
    return json.loads((FIXTURES / name).read_text())


def _attr(key: str, value: object) -> dict[str, object]:
    if isinstance(value, bool):
        return {"key": key, "value": {"boolValue": value}}
    if isinstance(value, int):
        return {"key": key, "value": {"intValue": value}}
    if isinstance(value, float):
        return {"key": key, "value": {"doubleValue": value}}
    return {"key": key, "value": {"stringValue": value}}


def _record(event: str, nanos: str = "1796497891161000000", **attrs: object) -> dict[str, object]:
    attributes = [_attr("event.name", event), *(_attr(k, v) for k, v in attrs.items())]
    return {"timeUnixNano": nanos, "attributes": attributes}


def _payload(*records: dict[str, object]) -> list[dict[str, object]]:
    return [{"resourceLogs": [{"scopeLogs": [{"logRecords": list(records)}]}]}]


def test_otlp_fixture_exact_values() -> None:
    events = parse_claude_otlp_logs(_load("claude_otlp_logs.json"))
    assert len(events) == 1
    e = events[0]
    assert e.source == "claude_otel" and e.scope == "request"
    assert e.session_id == "bc0acdc6-662a-4cb4-89c1-88d32913dc6c"
    assert e.prompt_id == "f82faf9a-3253-4bed-aebe-5047a6953159"
    assert e.request_id == "req_011Chj7GbFrnCLkLQdAtrDbf"
    assert e.model == "claude-haiku-5-5"
    assert e.timestamp == iso_from_nanos("1796497891161000000")
    assert e.input_tokens == 2
    assert e.cache_read_tokens == 9444
    assert e.cache_write_tokens == 13528
    assert e.output_tokens == 4
    assert e.ttft_ms == 894.0
    assert e.duration_ms == 908.0
    assert e.cost_usd == 0.00280224
    assert e.cost_kind == "client_estimate"
    assert e.attributes == {"speed": "normal"}


def test_result_fixture_exact_values() -> None:
    events = parse_claude_result(_load("claude_result.json"), project_id="proj-1")
    assert len(events) == 1
    e = events[0]
    assert e.source == "claude_json" and e.scope == "turn"
    assert e.caller == "claude_code" and e.role == "caller"
    assert e.session_id == "bc0acdc6-662a-4cb4-89c1-88d32913dc6c"
    assert e.project_id == "proj-1"
    assert e.model == "claude-haiku-5-5"
    assert e.input_tokens == 2
    assert e.cache_read_tokens == 9444
    assert e.cache_write_tokens == 13528
    assert e.output_tokens == 4
    assert e.reasoning_tokens == 0
    assert e.duration_ms == 910.0
    assert e.cost_usd == 0.00280224
    assert e.cost_kind == "client_estimate"


def test_string_counts_are_parsed() -> None:
    event = parse_claude_otlp_logs(
        _payload(_record("api_request", input_tokens="2", output_tokens="4", cache_read_tokens="9444"))
    )[0]
    assert event.input_tokens == 2
    assert event.output_tokens == 4
    assert event.cache_read_tokens == 9444


def test_garbage_values_become_none() -> None:
    event = parse_claude_otlp_logs(
        _payload(_record("api_request", input_tokens="abc", output_tokens=1.5, cost_usd="x", ttft_ms="y"))
    )[0]
    assert event.input_tokens is None
    assert event.output_tokens is None
    assert event.cost_usd is None
    assert event.cost_kind == "unknown"
    assert event.ttft_ms is None


def test_ignored_events() -> None:
    payload = _payload(_record("user_prompt"), _record("assistant_response"))
    assert parse_claude_otlp_logs(payload) == []


def test_duplicate_record_equal_dedupe_key() -> None:
    record = _record("api_request", request_id="req_1")
    first = parse_claude_otlp_logs(_payload(record))[0]
    second = parse_claude_otlp_logs(_payload(record))[0]
    assert first.dedupe_key() == second.dedupe_key()


def test_result_missing_usage_and_non_dict() -> None:
    assert parse_claude_result({"session_id": "s"}) == []
    assert parse_claude_result(["not", "a", "dict"]) == []
    assert parse_claude_result({"usage": "not-a-dict"}) == []


def test_result_model_only_when_single() -> None:
    obj = {"usage": {}, "modelUsage": {"a": {}, "b": {}}}
    assert parse_claude_result(obj)[0].model is None
    obj["modelUsage"] = {"only": {}}
    assert parse_claude_result(obj)[0].model == "only"
