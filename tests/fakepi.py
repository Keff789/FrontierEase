"""Stand-ins for pi and pytest: FrontierEase starts, sandboxes and parses them as usual, only the model is missing.

Tests that replace `cli.run_agent` cannot notice what gets lost between a worker process and the caller.
"""

from __future__ import annotations

import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from frontierease.config import AppConfig
from frontierease.jobs import JobManager
from frontierease.pi_backend import PI_CLI, SUPPORTED_PI_VERSION
from frontierease.service import Service
from frontierease.telemetry import TelemetryStore

needs_sandbox = pytest.mark.skipif(
    sys.platform != "linux" or not Path("/usr/bin/bwrap").exists() or not Path("/usr/bin/python3").exists(),
    reason="needs Linux bubblewrap and a system Python",
)

_PI = """
import json, sys, time
from pathlib import Path
if "--version" in sys.argv:
    print("@VERSION@"); raise SystemExit
prompt = sys.stdin.read()
def emit(**event):
    sys.stdout.write(json.dumps(event) + "\\n"); sys.stdout.flush()
def tool(name, text="", error=False, **args):
    emit(type="tool_execution_start", toolCallId="c", toolName=name, args=args)
    emit(type="tool_execution_end", toolCallId="c", toolName=name, isError=error,
         result={"content": [{"type": "text", "text": text}]})
def reply(text="done", stop="stop"):
    emit(type="message_end", message={"role": "assistant", "content": [{"type": "text", "text": text}],
         "usage": {"input": 5, "output": 3, "totalTokens": 8}, "stopReason": stop})
    emit(type="agent_settled")
emit(type="session", id="0b9f5a3e-1111-4222-8333-444455556666")
"""

# Runs the test functions of the named files and reports like `pytest -q`. `unittest.SkipTest` skips, as in pytest.
_PYTEST = """
import os, sys, traceback, unittest
from pathlib import Path
named = [Path(item) for item in sys.argv[1:] if not item.startswith("-")] or [Path("tests")]
files = [path for item in named for path in (sorted(item.glob("test_*.py")) if item.is_dir() else [item])]
missing = [path for path in files if not path.exists()]
if missing:
    print(f"ERROR: file or directory not found: {missing[0]}\\n\\nno tests ran in 0.00s"); raise SystemExit(4)
sys.path.insert(0, ".")
failed, reasons, passed, letters, spaces = [], [], 0, "", {}
skipped = []
for path in files:
    spaces[path] = {}
    try:
        exec(compile(path.read_text(), str(path), "exec"), spaces[path])
    except unittest.SkipTest as exc:  # a whole file has no letter
        skipped.append(f"SKIPPED [1] {path}:1: {exc}"); del spaces[path]
    except Exception as exc:
        print(f"=== short test summary info ===\\nERROR {path} - {type(exc).__name__}: {exc}\\n1 error in 0.01s")
        raise SystemExit(2)
for path, space in spaces.items():
    for name in [name for name in space if name.startswith("test_")]:
        try:
            space[name](); passed += 1; letters += "."
        except unittest.SkipTest as exc:
            skipped.append(f"SKIPPED [1] {path}:1: {exc}"); letters += "s"
        except Exception as exc:
            reasons.append(traceback.format_exc()); failed.append(f"FAILED {path}::{name} - {type(exc).__name__}: {exc}")
            letters += "F"
print(letters, "[100%]\\n=== FAILURES ===\\n" + "\\n".join(reasons))
explained = skipped if "s" in os.environ.get("PYTEST_ADDOPTS", "").partition(" -r")[2] else []
print("=== short test summary info ===", *explained, *failed, sep="\\n")
if sys.argv.count("-q") < 2:  # like pytest, no counts when asked to be quiet twice
    counts = {"failed": len(failed), "passed": passed, "skipped": len(skipped)}
    print(", ".join(f"{number} {name}" for name, number in counts.items() if number) or "no tests ran", "in 0.01s")
if not letters:
    raise SystemExit(5)
raise SystemExit(1 if failed else 0)
"""


def pi_service(tmp_path: Path, body: str, *, timeout: float = 30, **agent: Any) -> tuple[Service, Path]:
    """A service whose worker `coder` is a pi that runs `body`, with the acceptance check `check`."""
    workspace = tmp_path / "ws"
    (workspace / "tests").mkdir(parents=True)
    script = tmp_path / "pi" / PI_CLI
    script.parent.mkdir(parents=True)
    script.write_text(_PI.replace("@VERSION@", SUPPORTED_PI_VERSION) + textwrap.dedent(body), encoding="utf-8")
    checker = tmp_path / "checker" / "pytest.py"
    checker.parent.mkdir()
    checker.write_text(_PYTEST, encoding="utf-8")
    python = str(Path("/usr/bin/python3").resolve())
    config = {
        "workspaces": [str(workspace)],
        "allow_write": True,
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:9/v1"}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback", "allowed_tasks": ["delegate"]}},
        "agents": {
            "coder": {
                "backend": "pi",
                "locality": "local",
                "executable": python,
                "pi_package": str(tmp_path / "pi"),
                "pi_shell": True,
                "models": ["m"],
                "timeout_seconds": timeout,
                **agent,
            }
        },
        "verification_commands": {
            "check": {
                "argv": [python, "-B", str(checker), "-q"],  # no bytecode: these files change within a second
                "allow_args": True,
                "allowed_flags": ["-q"],
                "read_only_paths": [str(checker.parent)],
            }
        },
    }
    return Service(AppConfig.model_validate(config), TelemetryStore(tmp_path / "telemetry.sqlite3")), workspace


async def run(service: Service, workspace: Path, *, verbose: bool = False, **arguments: Any) -> dict[str, Any]:
    """Delegate one write package and return what the caller sees; `verbose` adds the whole response."""
    jobs = JobManager.for_service(service)
    if "template" not in arguments:
        arguments.setdefault("prompt", "do it")
    job = await jobs.submit({"agent": "coder", "workspace": str(workspace), "write": True, **arguments})
    result = await jobs.wait(job["job_id"], timeout_seconds=60)
    if verbose:
        result = await jobs.result(job["job_id"], verbose=True)
    await jobs.close()
    return result
