"""Deterministic OpenCode reasoning and CLI failure parsing tests."""

from __future__ import annotations

import json

import pytest

from infersplice import cli
from infersplice.config import ModelConfig, ResolvedEndpoint
from infersplice.errors import BackendError


def _jsonl(*events: dict[str, object]) -> str:
    return "\n".join(json.dumps(event) for event in events)


def _definition(tmp_path, **values):
    model = ModelConfig(name="served-id", provider="local", **values)
    endpoint = ResolvedEndpoint("local", "http://127.0.0.1:19000/v1", None, "local", 2)
    return cli._opencode_config(model, endpoint, tmp_path, False)["provider"]["infersplice"]["models"]["served-id"]


def test_reasoning_effort_is_a_native_model_option(tmp_path):
    definition = _definition(tmp_path, reasoning_effort="high")
    assert definition["options"] == {"reasoningEffort": "high"}
    assert "reasoning" not in definition and "interleaved" not in definition


def test_reasoning_effort_merges_with_thinking_option(tmp_path):
    definition = _definition(tmp_path, reasoning_effort="medium", thinking="enabled")
    assert definition["options"] == {"thinking": {"type": "enabled"}, "reasoningEffort": "medium"}
    assert definition["reasoning"] is True
    assert definition["interleaved"] == {"field": "reasoning_content"}


def test_reasoning_effort_omission_preserves_existing_options(tmp_path):
    assert _definition(tmp_path) == {"name": "served-id"}
    assert _definition(tmp_path, thinking="disabled")["options"] == {"thinking": {"type": "disabled"}}


def test_rejected_unavailable_tool_attempt_stays_fatal_even_with_a_final_answer():
    # A rejected attempt cannot be told apart from a rejected edit whose success is merely claimed afterwards.
    stdout = _jsonl(
        {"type": "step_start"},
        {
            "type": "tool_use",
            "part": {
                "tool": "bash",
                "state": {"status": "error", "error": "Model tried to call unavailable tool 'invalid'."},
            },
        },
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {"input": 1, "output": 1, "total": 2}}},
        {"type": "step_start"},
        {"type": "text", "part": {"text": "claimed answer"}},
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 2, "output": 3, "total": 5}}},
    )
    with pytest.raises(BackendError) as raised:
        cli._parse_cli_output(stdout, "opencode", 0)
    assert raised.value.code == "cli_failed" and raised.value.failure_source == "tool_event"


def test_unrecovered_tool_error_remains_fatal():
    stdout = _jsonl(
        {
            "type": "tool_use",
            "part": {"tool": "bash", "state": {"status": "error", "error": "synthetic denied bash"}},
        },
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {"input": 1, "output": 2, "total": 3}}},
    )
    with pytest.raises(BackendError) as raised:
        cli._parse_cli_output(stdout, "opencode", 0)
    assert raised.value.code == "cli_failed"
    assert raised.value.failure_source == "tool_event"
    assert raised.value.metrics.input_tokens == 1


def test_output_length_without_final_answer_is_output_limit():
    stdout = _jsonl(
        {"type": "step_start"},
        {"type": "step_finish", "part": {"reason": "length", "tokens": {"input": 2, "output": 1, "total": 3}}},
    )
    with pytest.raises(BackendError) as raised:
        cli._parse_cli_output(stdout, "opencode", 0)
    assert raised.value.code == "output_limit"
    assert raised.value.failure_source == "protocol"
    assert raised.value.metrics.input_tokens == 2


def test_output_length_before_a_later_final_answer_is_recovered():
    stdout = _jsonl(
        {"type": "step_start"},
        {"type": "step_finish", "part": {"reason": "length", "tokens": {"input": 1, "output": 2, "total": 3}}},
        {"type": "step_start"},
        {"type": "text", "part": {"text": "retried answer"}},
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 2, "output": 4, "total": 6}}},
    )
    result = cli._parse_cli_output(stdout, "opencode", 0)
    assert result.text == "retried answer"
    assert result.metrics["input_tokens"] == 3
    assert result.metrics["output_tokens"] == 6
    assert result.metrics["total_tokens"] == 9


def test_real_tool_error_stays_fatal_even_with_a_normal_final_answer():
    stdout = _jsonl(
        {"type": "tool_use", "part": {"tool": "write", "state": {"status": "error", "error": "synthetic failure"}}},
        {"type": "text", "part": {"text": "claimed success"}},
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 1, "output": 1, "total": 2}}},
    )
    with pytest.raises(BackendError) as raised:
        cli._parse_cli_output(stdout, "opencode", 0)
    assert raised.value.code == "cli_failed" and raised.value.failure_source == "tool_event"


def _write_guard_events(*, recover: bool):
    err = "Error: You must read file /w/a.py before overwriting it."
    events = [
        {"type": "tool_use", "part": {"tool": "write", "state": {"status": "error", "error": err}}},
        {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {"input": 1, "output": 1, "total": 2}}},
    ]
    if recover:
        events += [
            {"type": "tool_use", "part": {"tool": "read", "state": {"status": "completed"}}},
            {"type": "tool_use", "part": {"tool": "write", "state": {"status": "completed"}}},
            {"type": "step_finish", "part": {"reason": "tool-calls", "tokens": {"input": 1, "output": 1, "total": 2}}},
        ]
    events += [
        {"type": "text", "part": {"text": "done"}},
        {"type": "step_finish", "part": {"reason": "stop", "tokens": {"input": 2, "output": 3, "total": 5}}},
    ]
    return _jsonl(*events)


def test_recovered_read_before_write_guard_is_not_fatal():
    result = cli._parse_cli_output(_write_guard_events(recover=True), "opencode", 0)
    assert result.text == "done"


def test_unrecovered_read_before_write_guard_stays_fatal():
    with pytest.raises(BackendError) as raised:
        cli._parse_cli_output(_write_guard_events(recover=False), "opencode", 0)
    assert raised.value.code == "cli_failed"
