"""pi worker backend: private one-model config, file tools only, failures classified without transcript text."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.pi_backend import PI_PROVIDER, parse_pi_output, pi_arguments, pi_models_config

USAGE = {"input": 2032, "output": 292, "cacheRead": 0, "cacheWrite": 0, "reasoning": 0, "totalTokens": 2324}


def assistant(reason: str, text: str | None = None, usage: dict[str, int] | None = None) -> dict[str, Any]:
    content: list[dict[str, Any]] = [{"type": "thinking", "thinking": "private-canary"}]
    if text is not None:
        content.append({"type": "text", "text": text})
    message = {"role": "assistant", "content": content, "usage": usage or USAGE, "stopReason": reason}
    return {"type": "message_end", "message": message}


def tool(call: str, name: str, path: str, *, error: bool = False) -> list[dict[str, Any]]:
    return [
        {"type": "tool_execution_start", "toolCallId": call, "toolName": name, "args": {"path": path}},
        {"type": "tool_execution_end", "toolCallId": call, "toolName": name, "isError": error,
         "result": {"content": [{"type": "text", "text": "private-canary"}]}},
    ]


def stream(*events: dict[str, Any], settled: bool = True, aborted: bool = False) -> str:
    records = [{"type": "session", "version": 3, "id": "x"}, *events]
    if settled:
        records.append({"type": "agent_settled", "aborted": aborted})
    return "\n".join(json.dumps(record) for record in records) + "\n"


def test_clean_run_returns_final_text_and_summed_usage() -> None:
    second = {"input": 31, "output": 53, "cacheRead": 2324, "reasoning": 5, "totalTokens": 2408}
    out = stream(
        assistant("toolUse"),
        *tool("c1", "write", "slug.py"),
        {"type": "message_end", "message": {"role": "toolResult", "content": []}},
        assistant("stop", "CHANGED: slug.py", second),
    )
    answer, metrics = parse_pi_output(out, 0)
    assert answer == "CHANGED: slug.py"
    assert metrics == {"input_tokens": 2063, "output_tokens": 345, "cache_read_tokens": 2324, "reasoning_tokens": 5,
                       "total_tokens": 4732}


def test_failed_write_fails_the_run_unless_a_later_write_recovers_it() -> None:
    failed = stream(assistant("toolUse"), *tool("c1", "edit", "a.py", error=True), assistant("stop", "done"))
    with pytest.raises(BackendError) as raised:
        parse_pi_output(failed, 0)
    assert raised.value.code == "cli_failed" and raised.value.detail == {"failed_tools": ["edit"]}
    assert raised.value.metrics is not None and raised.value.metrics.output_tokens == 584
    assert "canary" not in json.dumps(raised.value.detail)
    recovered = stream(
        assistant("toolUse"), *tool("c1", "edit", "a.py", error=True), *tool("c2", "edit", "a.py"),
        *tool("c3", "read", "missing.py", error=True), assistant("stop", "done"),
    )
    assert parse_pi_output(recovered, 0)[0] == "done"


@pytest.mark.parametrize(
    ("out", "exit_code", "error"),
    [
        (stream(assistant("length", "partial")), 0, "output_limit"),
        (stream(assistant("error")), 0, "cli_failed"),
        (stream(assistant("stop", "done"), aborted=True), 0, "cli_failed"),
        (stream(assistant("stop", "done")), 1, "cli_failed"),
        (stream(assistant("stop", "done"), settled=False), 0, "cli_protocol_error"),
        (stream(assistant("stop")), 0, "cli_protocol_error"),
        (stream(assistant("stop", "done")) + "not json\n", 0, "cli_protocol_error"),
        ("", 0, "cli_protocol_error"),
    ],
)
def test_unclean_runs_are_classified(out: str, exit_code: int, error: str) -> None:
    with pytest.raises(BackendError) as raised:
        parse_pi_output(out, exit_code)
    assert raised.value.code == error


def test_config_names_one_relay_model_and_no_inline_secret() -> None:
    config = pi_models_config(
        "m-1", "https://example.invalid/base/v1", 18761, api_key=True, context_window=1000, max_output_tokens=200,
        reasoning=True,
    )
    provider = config["providers"][PI_PROVIDER]
    assert list(config["providers"]) == [PI_PROVIDER]
    assert provider["baseUrl"] == "http://127.0.0.1:18761/base/v1" and provider["apiKey"].startswith("$")
    assert provider["models"] == [{"id": "m-1", "reasoning": True, "contextWindow": 1000, "maxTokens": 200,
                                   "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}}]
    assert "example.invalid" not in json.dumps(config)


def test_arguments_never_enable_a_shell_or_project_resources() -> None:
    write = pi_arguments("m-1", write=True, thinking="low")
    read = pi_arguments("m-1", write=False, thinking="bogus")
    assert write[write.index("--tools") + 1] == "read,grep,find,ls,edit,write"
    assert read[read.index("--tools") + 1] == "read,grep,find,ls" and "--thinking" not in read
    for flag in ("--print", "--no-session", "--offline", "--no-extensions", "--no-skills", "--no-context-files",
                 "--no-mcp", "--no-approve"):
        assert flag in write and flag in read
    assert "bash" not in ",".join(write) and write[-2:] == ["--thinking", "low"]


def test_profile_requires_node_and_package_for_pi_only(tmp_path: Path) -> None:
    def config(agent: dict[str, Any]) -> dict[str, Any]:
        return {
            "providers": {"local": {"protocol": "openai-compatible"}},
            "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1"}},
            "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
            "agents": {"worker": {"locality": "local", "models": ["m"], **agent}},
        }

    ok = AppConfig.model_validate(
        config({"backend": "pi", "executable": "/usr/bin/node", "pi_package": str(tmp_path)})
    )
    assert ok.agents["worker"].pi_package == tmp_path
    for bad in (
        {"backend": "pi", "executable": "/usr/bin/node"},
        {"backend": "pi", "pi_package": str(tmp_path)},
        {"backend": "pi", "executable": "/usr/bin/node", "pi_package": "relative"},
        {"backend": "opencode", "pi_package": str(tmp_path)},
    ):
        with pytest.raises(ValueError):
            AppConfig.model_validate(config(bad))


def test_stream_filter_keeps_only_what_the_parser_needs() -> None:
    from frontierease.pi_backend import PiStreamFilter

    big = "x" * 50_000
    records = [
        {"type": "session", "id": "s"},
        {"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "delta": big}},
        {"type": "tool_execution_start", "toolCallId": "c1", "toolName": "write", "args": {"path": "a.py",
                                                                                         "content": big}},
        {"type": "tool_execution_end", "toolCallId": "c1", "toolName": "write", "isError": False, "result": big},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop", "usage": USAGE, "content": [
            {"type": "thinking", "thinking": big}, {"type": "text", "text": "done"}]}},
        {"type": "turn_end", "message": {"content": big}},
        {"type": "agent_end", "messages": [big]},
        {"type": "agent_settled", "aborted": False},
    ]
    raw = ("\n".join(json.dumps(record) for record in records) + "\n").encode()
    reduce = PiStreamFilter()
    reduced = b"".join(reduce(raw[i : i + 7001]) for i in range(0, len(raw), 7001)) + reduce.flush()
    assert len(raw) > 300_000 and len(reduced) < 1000
    assert parse_pi_output(reduced.decode(), 0) == ("done", {
        "input_tokens": 2032, "output_tokens": 292, "cache_read_tokens": 0, "reasoning_tokens": 0,
        "total_tokens": 2324})
    broken = PiStreamFilter()
    with pytest.raises(BackendError):
        parse_pi_output((broken(raw + b"not json " + big.encode()) + broken.flush()).decode(), 0)
