"""Paired benchmark arm runner: one premium caller, with or without FrontierEase, on an equal snapshot.

Each arm copies the initial snapshot to a fresh workspace, runs the official non-interactive client with its
OpenTelemetry logs pointed at the local collector, then applies an independent acceptance command. The record it
returns feeds the manifest read by :mod:`frontierease.usage.savings`. Only small, explicitly authorized runs belong
here; the harness never loops or retries.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

CALLERS = ("claude_code", "codex")
ARM_KINDS = ("direct_sequential", "native_parallel", "frontierease")


def isolated_profile(caller: str, directory: Path, instructions: str | None, model: str | None,
                     effort: str | None) -> dict[str, str]:
    """A private client home that keeps the official login (symlink, never copied) and nothing else.

    Baseline arms get no instruction file; treatment arms get exactly the supplied delegation block. The user's
    own memory, skills, plugins and MCP registrations are therefore absent from every arm.
    """
    directory.mkdir(parents=True, exist_ok=True)
    if caller == "claude_code":
        credentials = Path.home() / ".claude" / ".credentials.json"
        if credentials.exists() and not (directory / ".credentials.json").exists():
            (directory / ".credentials.json").symlink_to(credentials)
        if instructions:
            (directory / "CLAUDE.md").write_text(instructions)
        return {"CLAUDE_CONFIG_DIR": str(directory)}
    auth = Path.home() / ".codex" / "auth.json"
    if auth.exists() and not (directory / "auth.json").exists():
        (directory / "auth.json").symlink_to(auth)
    lines = []
    if model:
        lines.append(f'model = "{model}"')
    if effort:
        lines.append(f'model_reasoning_effort = "{effort}"')
    (directory / "config.toml").write_text("\n".join(lines) + "\n")
    if instructions:
        (directory / "AGENTS.md").write_text(instructions)
    return {"CODEX_HOME": str(directory)}
MODES = ("baseline", "treatment")


def _client_command(caller: str, mode: str, prompt: str, model: str | None, effort: str | None, mcp: Path | None,
                    collector: str, codex_mcp_disable: list[str],
                    arm_kind: str = "direct_sequential") -> tuple[list[str], dict[str, str]]:
    env = dict(os.environ)
    if caller == "claude_code":
        command = ["claude", "-p", prompt, "--output-format", "json", "--permission-mode", "acceptEdits",
                   "--strict-mcp-config", "--mcp-config", str(mcp) if mode == "treatment" and mcp else '{"mcpServers":{}}']
        if mode == "treatment":
            command += ["--allowedTools", "mcp__frontierease__*,Read,Glob,Grep,Edit,Write"]
        elif arm_kind == "native_parallel":
            # The client's own subagents are the native parallel baseline; FrontierEase stays absent.
            command += ["--allowedTools", "Task,Read,Glob,Grep,Edit,Write"]
        else:
            command += ["--allowedTools", "Read,Glob,Grep,Edit,Write"]
        if model:
            command += ["--model", model]
        if effort:
            command += ["--effort", effort]
        env.update(CLAUDE_CODE_ENABLE_TELEMETRY="1", OTEL_LOGS_EXPORTER="otlp", OTEL_METRICS_EXPORTER="none",
                   OTEL_EXPORTER_OTLP_PROTOCOL="http/json", OTEL_EXPORTER_OTLP_ENDPOINT=collector,
                   OTEL_LOGS_EXPORT_INTERVAL="1000")
        return command, env
    if arm_kind == "native_parallel":
        raise ValueError("codex exec has no native parallel subagents; use direct_sequential")
    command = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "workspace-write",
               "-c", f'otel.exporter={{otlp-http={{endpoint="{collector}/v1/logs",protocol="json"}}}}',
               "-c", "otel.log_user_prompt=false"]
    for name in codex_mcp_disable:
        command += ["-c", f"mcp_servers.{name}.enabled=false"]
    if mode == "treatment" and mcp:
        spec = json.loads(mcp.read_text())["mcpServers"]["frontierease"]
        command += ["-c", f'mcp_servers.frontierease.command="{spec["command"]}"']
        # Non-interactive exec denies MCP calls that need approval; approve only this benchmark server.
        command += ["-c", 'mcp_servers.frontierease.default_tools_approval_mode="approve"']
    if model:
        command += ["-c", f'model="{model}"']
    if effort:
        command += ["-c", f'model_reasoning_effort="{effort}"']
    return [*command, prompt], env


def worker_task_ids(database: Path, start: str, end: str) -> list[str]:
    """FrontierEase worker tasks (direct usage) that started inside the arm's wall-clock window."""
    import sqlite3

    if not database.is_file():
        return []
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as connection:
        rows = connection.execute(
            "SELECT task_id FROM tasks WHERE usage_scope='direct' AND started_at>=? AND started_at<=? ORDER BY started_at",
            (start, end),
        ).fetchall()
    return [row[0] for row in rows]


def run_arm(*, caller: str, mode: str, prompt_file: Path, snapshot: Path, workspace: Path, accept: list[str],
            collector: str, telemetry_db: Path, mcp: Path | None = None, model: str | None = None,
            effort: str | None = None, timeout: int = 1800, codex_mcp_disable: list[str] | None = None,
            instructions_file: Path | None = None, profile_dir: Path | None = None, arm_kind: str | None = None,
            prompt_suffix: str = "", store_path: Path | None = None, workflow_id: str | None = None,
            task_category: str | None = None, complexity: str | None = None,
            project_id: str | None = None) -> dict[str, Any]:
    if caller not in CALLERS or mode not in MODES:
        raise ValueError("unknown caller or mode")
    arm_kind = arm_kind or ("frontierease" if mode == "treatment" else "direct_sequential")
    if arm_kind not in ARM_KINDS or (mode == "treatment") != (arm_kind == "frontierease"):
        raise ValueError("arm kind does not match mode")
    if workspace.exists():
        raise ValueError("workspace must not exist")
    shutil.copytree(snapshot, workspace)
    command, env = _client_command(caller, mode, prompt_file.read_text() + prompt_suffix, model, effort, mcp,
                                   collector, codex_mcp_disable or [], arm_kind)
    if profile_dir is not None:
        instructions = instructions_file.read_text() if mode == "treatment" and instructions_file else None
        env.update(isolated_profile(caller, profile_dir, instructions, model, effort))
    start = datetime.now(UTC)
    started = time.monotonic()
    result = subprocess.run(command, cwd=workspace, env=env, capture_output=True, text=True, timeout=timeout,
                            stdin=subprocess.DEVNULL, check=False)
    wall = time.monotonic() - started
    end = datetime.now(UTC)
    session = None
    if caller == "claude_code":
        try:
            session = json.loads(result.stdout).get("session_id")
        except ValueError:
            session = None
    else:
        for line in result.stdout.splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and event.get("type") == "thread.started":
                session = event.get("thread_id")
    accepted = subprocess.run(accept, cwd=workspace, capture_output=True, text=True, timeout=600, check=False)
    arm = {
        "sessions": [session] if session else [],
        "worker_task_ids": worker_task_ids(
            telemetry_db, start.strftime("%Y-%m-%dT%H:%M:%S"), end.strftime("%Y-%m-%dT%H:%M:%S￿")
        ) if mode == "treatment" else [],
        "verified": accepted.returncode == 0,
        "wall_s": round(wall, 1),
        "interventions": 0,
        "rework": 0,
        "cache_cold": None,
    }
    arm["_client_exit"] = result.returncode
    arm["_arm_kind"] = arm_kind
    if store_path is not None and workflow_id:
        _record_evaluation(store_path, workflow_id, caller, arm_kind, project_id, task_category, complexity, arm,
                           accepted.stdout, start, end, telemetry_db, model, effort)
    return arm


def _record_evaluation(store_path: Path, workflow_id: str, caller: str, arm_kind: str, project_id: str | None,
                       task_category: str | None, complexity: str | None, arm: dict[str, Any], accept_output: str,
                       start: datetime, end: datetime, telemetry_db: Path, model: str | None,
                       effort: str | None) -> None:
    """Write the arm's deterministic evidence into the evaluation store (acceptance run, timing, disposition)."""
    from .evalstore import EvaluationStore
    from .evaluation import QualityObservation, ResultDisposition, TimeSpan, WorkerConfigKey, WorkflowRecord

    store = EvaluationStore(store_path)
    stamp = end.isoformat()
    store.add_workflow(WorkflowRecord(
        workflow_id=workflow_id, caller=caller, project_id=project_id, task_category=task_category,
        complexity=complexity,  # type: ignore[arg-type]
        worker_config=WorkerConfigKey(model=model, reasoning_effort=effort), arm=arm_kind,  # type: ignore[arg-type]
        recorded_at=stamp))
    passed = total = None
    for token in reversed(accept_output.split()):
        if token.isdigit():
            if total is None:
                total = int(token)
            else:
                passed = int(token)
                break
    store.add_quality([QualityObservation(
        subject="final_result", dimension="hidden_tests", workflow_id=workflow_id, passed=passed, total=total,
        value=(passed / total if passed is not None and total else None), mandatory=True,
        gate_passed=bool(arm["verified"]), basis="measured", evidence_source="hidden_test",
        evaluator="benchmark-acceptance", scope="acceptance-command", recorded_at=stamp)])
    store.replace_disposition(ResultDisposition(
        task_id=workflow_id, workflow_id=workflow_id, disposition="accepted" if arm["verified"] else "rejected",
        technical_success=arm["_client_exit"] == 0, artifact_correct=bool(arm["verified"]), first_pass=None,
        recorded_at=stamp))
    store.add_spans([TimeSpan(kind="workflow", start_ms=start.timestamp() * 1000, end_ms=end.timestamp() * 1000,
                              workflow_id=workflow_id, basis="measured")])


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="bench")
    parser.add_argument("--spec", type=Path, required=True, help="JSON file with run_arm keyword arguments")
    args = parser.parse_args(argv)
    try:
        spec = json.loads(args.spec.read_text())
        for key in ("prompt_file", "snapshot", "workspace", "telemetry_db", "mcp", "instructions_file", "profile_dir", "store_path"):
            if spec.get(key) is not None:
                spec[key] = Path(spec[key])
        print(json.dumps(run_arm(**spec), sort_keys=True))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        print("benchmark arm failed", file=sys.stderr)
        return 2
    return 0
