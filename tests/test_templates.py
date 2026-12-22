"""Prompt templates: a caller names a package kind and passes short values instead of a written prompt."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from frontierease.cli import AgentResult
from frontierease.config import AppConfig
from frontierease.errors import BackendError
from frontierease.jobs import JobManager
from frontierease.mcp_server import _make_tools
from frontierease.service import WORKER_REPORT_CONTRACT_SUFFIX, Service
from frontierease.telemetry import TelemetryStore
from frontierease.templates import BUILTIN_TEMPLATES, apply_template, render_template, resolve_templates

MODULE_VARS = {"module": "pkg/money.py", "tests": "tests/test_money.py", "spec": "SPEC.md section 1"}


def _service(tmp_path: Path, **extra: Any) -> tuple[Service, Path]:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    data: dict[str, Any] = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "max_parallel": 4,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1", "max_parallel": 4}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
        "agents": {
            "coder": {"backend": "opencode", "locality": "local", "models": ["m"]},
            "second": {"backend": "opencode", "locality": "local", "models": ["m"]},
        },
        **extra,
    }
    return Service(AppConfig.model_validate(data), TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


def test_template_defaults_write_paths_and_verify_args() -> None:
    args = apply_template(
        {"agent": "a", "workspace": "/w", "template": "module", "vars": MODULE_VARS, "verify": {"command": "pytest"}},
        BUILTIN_TEMPLATES,
    )
    assert args["write"] is True
    assert args["paths"] == ["pkg/money.py", "tests/test_money.py"]
    assert args["verify"] == {"command": "pytest", "args": ["tests/test_money.py"]}
    explicit = apply_template(
        {"template": "change", "vars": {"files": "a.py, b.py", "task": "rename x"}, "paths": ["a.py"], "write": False},
        BUILTIN_TEMPLATES,
    )
    assert explicit["paths"] == ["a.py"] and explicit["write"] is False
    assert apply_template({"template": "change", "vars": {"files": "a.py, b.py", "task": "t"}}, BUILTIN_TEMPLATES)[
        "paths"
    ] == ["a.py", "b.py"]
    review = apply_template({"template": "review", "vars": {"files": "a.py"}}, BUILTIN_TEMPLATES)
    assert "write" not in review and "paths" not in review


@pytest.mark.parametrize(
    ("arguments", "detail_key"),
    [
        ({"template": "nope", "vars": {}}, "templates"),
        ({"vars": {"a": "b"}, "prompt": "p"}, "templates"),
        ({}, "templates"),
        ({"template": "module", "vars": {"module": "m.py"}}, "required"),
        ({"template": "module", "vars": {**MODULE_VARS, "private-canary": "x"}}, "required"),
        ({"template": "module", "vars": {**MODULE_VARS, "notes": " "}}, "required"),
        ({"template": "review", "vars": {"files": "a.py"}, "write": True}, "required"),
    ],
)
def test_invalid_template_requests_name_only_configured_values(arguments: dict[str, Any], detail_key: str) -> None:
    with pytest.raises(BackendError) as raised:
        apply_template(arguments, BUILTIN_TEMPLATES)
    assert raised.value.code == "invalid_template" and detail_key in (raised.value.detail or {})
    assert "canary" not in str(raised.value.detail)


def test_rendered_prompt_keeps_fixed_text_first() -> None:
    first = render_template({"template": "module", "vars": MODULE_VARS}, BUILTIN_TEMPLATES, contract="CONTRACT")
    other = {"module": "pkg/fx.py", "tests": "tests/test_fx.py", "spec": "SPEC.md section 7", "notes": "use Decimal"}
    second = render_template({"template": "module", "vars": other, "prompt": "extra"}, BUILTIN_TEMPLATES,
                             contract="CONTRACT")
    head = BUILTIN_TEMPLATES["module"].body + "\n\nCONTRACT\n\n"
    assert first.startswith(head) and second.startswith(head)
    assert first[len(head):] == "module: pkg/money.py\ntests: tests/test_money.py\nspec: SPEC.md section 1"
    assert second.endswith("spec: SPEC.md section 7\nnotes: use Decimal\n\nextra")


async def test_templated_job_reaches_the_worker_with_scope(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)
    prompts: list[tuple[str, bool]] = []

    async def runner(_agent: Any, prompt: str, work_dir: Path, write: bool, *_args: Any, **_kwargs: Any) -> AgentResult:
        prompts.append((prompt, write))
        (work_dir / "pkg").mkdir()
        (work_dir / "pkg" / "money.py").write_text("x = 1\n")
        (work_dir / "other.py").write_text("x\n")
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    jobs = JobManager.for_service(service)
    submitted = await jobs.submit(
        {"agent": "coder", "workspace": str(workspace), "template": "module", "vars": MODULE_VARS}
    )
    result = await jobs.wait(submitted["job_id"], timeout_seconds=10)
    assert result["ok"]
    prompt, write = prompts[0]
    assert write is True and prompt.startswith(BUILTIN_TEMPLATES["module"].body + WORKER_REPORT_CONTRACT_SUFFIX)
    assert prompt.endswith("spec: SPEC.md section 1")
    assert result["outside_paths"] == ["other.py"]  # paths came from the template's file variables


async def test_fallback_worker_gets_the_template_and_the_previous_outcome(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)
    prompts: list[str] = []

    async def runner(_agent: Any, prompt: str, *_args: Any, **_kwargs: Any) -> AgentResult:
        prompts.append(prompt)
        if len(prompts) == 1:
            raise BackendError("cli_failed", failure_source="exit_status")
        return AgentResult("done", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    result = await service.execute(
        "delegate",
        {"agent": "coder", "fallback_agent": "second", "workspace": str(workspace), "template": "docs",
         "vars": {"file": "README.md", "sources": "SPEC.md"}},
    )
    assert result["ok"] and len(prompts) == 2
    assert prompts[1].startswith(BUILTIN_TEMPLATES["docs"].body) and "previous worker" in prompts[1]


def test_operator_templates_extend_and_replace_builtins(tmp_path: Path) -> None:
    custom = {"summary": "port a file", "body": "Port `source` to `target`.", "required": ["source", "target"],
              "path_vars": ["target"]}
    service, _ = _service(tmp_path, prompt_templates={"port": custom, "docs": {**custom, "summary": "own docs"}})
    assert service.templates["port"].path_vars == ("target",)
    assert service.templates["docs"].summary == "own docs" and "module" in service.templates
    with pytest.raises(ValueError):
        AppConfig.model_validate({"prompt_templates": {"x": {**custom, "path_vars": ["nope"]}}})


def test_tool_schema_offers_templates_instead_of_a_prompt() -> None:
    templates = resolve_templates()
    tools = {tool.name: tool for tool in _make_tools(["worker"], ["pytest"], templates=templates)}
    for name in ("delegate", "delegate_async", "delegate_blocking"):
        schema = tools[name].inputSchema
        validator = Draft202012Validator(schema)
        base = {"agent": "worker", "workspace": "/w"}
        assert schema["properties"]["template"]["enum"] == list(templates)
        assert "module(module,tests,spec;uses,accept,notes)" in schema["properties"]["template"]["description"]
        assert validator.is_valid({**base, "template": "module", "vars": MODULE_VARS})
        assert validator.is_valid({**base, "prompt": "p"})
        assert not validator.is_valid(base)
        assert not validator.is_valid({**base, "template": "module"})
        assert not validator.is_valid({**base, "template": "nope", "vars": MODULE_VARS})
    plain = {tool.name: tool for tool in _make_tools(["worker"], ["pytest"])}
    assert "template" not in plain["delegate"].inputSchema["properties"]
    assert plain["delegate"].inputSchema["required"] == ["agent", "workspace", "prompt"]


def test_feature_template_scopes_only_when_files_are_given() -> None:
    whole = apply_template(
        {"template": "feature", "vars": {"spec": "SPEC.md", "tests": "tests"}, "verify": {"command": "pytest"}},
        BUILTIN_TEMPLATES,
    )
    assert whole["write"] is True and "paths" not in whole and whole["verify"]["args"] == ["tests"]
    scoped = apply_template(
        {"template": "feature", "vars": {"spec": "SPEC.md", "tests": "tests", "files": "pkg, tests"}},
        BUILTIN_TEMPLATES,
    )
    assert scoped["paths"] == ["pkg", "tests"]
    spaced = apply_template(
        {"template": "feature", "vars": {"spec": "SPEC.md", "tests": "tests", "files": "pkg/a.py pkg/b.py\ntests/"}},
        BUILTIN_TEMPLATES,
    )
    assert spaced["paths"] == ["pkg/a.py", "pkg/b.py", "tests/"]


def test_explore_is_read_only_and_spec_writes_only_its_file() -> None:
    explore = apply_template({"template": "explore", "vars": {"question": "where is X set?"}}, BUILTIN_TEMPLATES)
    assert not explore.get("write") and "paths" not in explore
    with pytest.raises(BackendError) as raised:
        apply_template({"template": "explore", "vars": {"question": "q"}, "write": True}, BUILTIN_TEMPLATES)
    assert raised.value.code == "invalid_template"
    spec = apply_template({"template": "spec", "vars": {"brief": "b", "file": "SPEC.md"}}, BUILTIN_TEMPLATES)
    assert spec["write"] is True and spec["paths"] == ["SPEC.md"]


async def test_read_only_template_answer_reaches_the_caller_whole(tmp_path: Path, monkeypatch) -> None:
    service, workspace = _service(tmp_path)
    prompts: list[str] = []

    async def runner(_agent: Any, prompt: str, *_args: Any, **_kwargs: Any) -> AgentResult:
        prompts.append(prompt)
        return AgentResult("Q1 config.py:27 DEFAULT_LISTEN = 127.0.0.1:8765\nQ2 not found", "1.0", {})

    monkeypatch.setattr("frontierease.cli.run_agent", runner)
    jobs = JobManager.for_service(service)
    job = await jobs.submit(
        {"agent": "coder", "workspace": str(workspace), "template": "explore", "vars": {"question": "where?"}}
    )
    result = await jobs.wait(job["job_id"], timeout_seconds=10)
    assert "CHANGED:" not in prompts[0]
    assert result["summary"] == "Q1 config.py:27 DEFAULT_LISTEN = 127.0.0.1:8765\nQ2 not found"
