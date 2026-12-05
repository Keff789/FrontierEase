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
MODES = ("baseline", "treatment")


def _client_command(caller: str, mode: str, prompt: str, model: str | None, effort: str | None, mcp: Path | None,
                    collector: str, codex_mcp_disable: list[str]) -> tuple[list[str], dict[str, str]]:
    env = dict(os.environ)
    if caller == "claude_code":
        command = ["claude", "-p", prompt, "--output-format", "json", "--permission-mode", "acceptEdits",
                   "--strict-mcp-config", "--mcp-config", str(mcp) if mode == "treatment" and mcp else '{"mcpServers":{}}']
        if mode == "treatment":
            command += ["--allowedTools", "mcp__frontierease__*,Read,Glob,Grep,Edit,Write"]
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
            effort: str | None = None, timeout: int = 1800, codex_mcp_disable: list[str] | None = None) -> dict[str, Any]:
    if caller not in CALLERS or mode not in MODES:
        raise ValueError("unknown caller or mode")
    if workspace.exists():
        raise ValueError("workspace must not exist")
    shutil.copytree(snapshot, workspace)
    command, env = _client_command(caller, mode, prompt_file.read_text(), model, effort, mcp, collector,
                                   codex_mcp_disable or [])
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
    return arm


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="bench")
    parser.add_argument("--spec", type=Path, required=True, help="JSON file with run_arm keyword arguments")
    args = parser.parse_args(argv)
    try:
        spec = json.loads(args.spec.read_text())
        for key in ("prompt_file", "snapshot", "workspace", "telemetry_db", "mcp"):
            if spec.get(key) is not None:
                spec[key] = Path(spec[key])
        print(json.dumps(run_arm(**spec), sort_keys=True))
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        print("benchmark arm failed", file=sys.stderr)
        return 2
    return 0
