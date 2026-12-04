#!/usr/bin/env python3
"""Run the small FrontierEase suite through its actual MCP stdio server."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import queue
import random
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from suite import BY_ID, INFRA_TASKS, TASKS, VERSION

ROOT = Path(__file__).resolve().parents[1]
VERIFIER = Path(__file__).with_name("verifiers.py")


def default_output():
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    if not state.is_absolute():
        state = Path.home() / ".local" / "state"
    return state / "infersplice" / "benchmarks" / "results.jsonl"


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(value: bytes):
    return hashlib.sha256(value).hexdigest()


def fixture_digest(files):
    return digest(json.dumps(files, sort_keys=True, ensure_ascii=False).encode())


def server_environment(config: Path):
    """Forward runtime essentials and only explicitly referenced operator values."""
    import yaml

    source = config.read_bytes()
    if len(source) > 1_048_576:
        raise ValueError("benchmark configuration too large")
    configuration = yaml.safe_load(source) or {}
    names = {"HOME", "CODEX_HOME", "INFERSPLICE_DELEGATION_DEPTH"}
    for endpoint in configuration.get("endpoints", {}).values():
        for field in ("api_key_env", "ca_file_env", "certificate_sha256_env", "insecure_tls_consent_env"):
            reference = endpoint.get(field)
            if isinstance(reference, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", reference):
                names.add(reference)
    references = [endpoint.get("base_url") for endpoint in configuration.get("endpoints", {}).values()]
    references += [model.get("name") for model in configuration.get("models", {}).values()]
    for value in references:
        match = re.fullmatch(r"\$\{([A-Za-z_][A-Za-z0-9_]{0,127})\}", value) if isinstance(value, str) else None
        if match:
            names.add(match.group(1))
    environment = {name: os.environ[name] for name in names if name in os.environ}
    environment.update(PATH="/usr/local/bin:/usr/bin:/bin", LANG="C.UTF-8")
    return environment


def initialize_fixture(workspace: Path, task):
    """Create the identical sterile Git seed required by coding CLI backends."""
    for relative, content in task.files.items():
        (workspace / relative).write_text(content, encoding="utf-8")
    environment = {
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_AUTHOR_DATE": "2000-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2000-01-01T00:00:00+00:00",
    }
    command = [
        "git",
        "-c",
        "user.name=InferSplice Benchmark",
        "-c",
        "user.email=benchmark@example.invalid",
        "-c",
        "commit.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.attributesFile=/dev/null",
        "-c",
        "core.autocrlf=false",
        "-c",
        "core.fsmonitor=false",
    ]

    def execute(arguments):
        return subprocess.run(
            command + arguments, cwd=workspace, env=environment, capture_output=True, text=True, check=True, timeout=10
        ).stdout.strip()

    execute(["init", "--quiet", "--template=", "--initial-branch=main"])
    execute(["add", "--", *sorted(task.files)])
    execute(["commit", "--quiet", "--no-gpg-sign", "-m", f"InferSplice fixture {VERSION}/{task.id}"])
    return execute(["rev-parse", "HEAD"])


def kill_process(process):
    """Stop the benchmark-owned process group, including timed-out children."""
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
        elif process.poll() is None:
            process.terminate()
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass
    try:
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGKILL)
        elif process.poll() is None:
            process.kill()
    except ProcessLookupError:
        pass
    process.wait(timeout=2)


class MCPClient:
    """Minimal JSON-RPC client; no in-process replacement of the MCP server."""

    def __init__(self, config: Path, timeout: float, state_directory: Path | None = None):
        started = time.perf_counter()
        self.timeout, self.sequence = timeout, 0
        self.messages = queue.Queue()
        environment = server_environment(config)
        if state_directory:
            environment["XDG_STATE_HOME"] = str(state_directory)
        self.process = subprocess.Popen(
            [sys.executable, "-m", "frontierease", "--config", str(config)],
            cwd=ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
            start_new_session=(os.name == "posix"),
            env=environment,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            self.request(
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "infersplice-benchmark", "version": VERSION},
                },
            )
            self.notify("notifications/initialized", {})
            self.startup_ms = (time.perf_counter() - started) * 1000
        except BaseException:
            self.close()
            raise

    def _read(self):
        try:
            for line in self.process.stdout:
                if len(line) > 4_000_000:
                    self.messages.put(RuntimeError("MCP response exceeded benchmark limit"))
                    break
                try:
                    self.messages.put(json.loads(line))
                except json.JSONDecodeError:
                    self.messages.put(RuntimeError("invalid JSON on MCP stdout"))
                    break
        finally:
            self.messages.put(EOFError("MCP server closed stdout"))

    def _send(self, payload):
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()

    def notify(self, method, params):
        self._send({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params):
        self.sequence += 1
        identifier = self.sequence
        self._send({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.notify("notifications/cancelled", {"requestId": identifier, "reason": "benchmark deadline"})
                raise TimeoutError("benchmark MCP request deadline exceeded")
            try:
                response = self.messages.get(timeout=remaining)
            except queue.Empty as error:
                self.notify("notifications/cancelled", {"requestId": identifier, "reason": "benchmark deadline"})
                raise TimeoutError("benchmark MCP request deadline exceeded") from error
            if isinstance(response, BaseException):
                raise response
            if response.get("id") != identifier:
                continue
            if "error" in response:
                raise RuntimeError(f"MCP protocol error {response['error'].get('code')}")
            return response["result"]

    def call(self, tool, arguments):
        response = self.request("tools/call", {"name": tool, "arguments": arguments})
        if "structuredContent" in response:
            return response["structuredContent"]
        texts = [item["text"] for item in response.get("content", []) if item.get("type") == "text"]
        if len(texts) != 1:
            raise RuntimeError("tool response must contain one JSON text block")
        value = json.loads(texts[0])
        if not isinstance(value, dict):
            raise RuntimeError("tool response is not a JSON object")
        return value

    def close(self):
        # SIGINT lets asyncio cancel active delegates and clean their separate
        # process groups before the bounded hard-stop fallback is needed.
        if os.name == "posix" and self.process.poll() is None:
            self.process.send_signal(signal.SIGINT)
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        kill_process(self.process)
        for stream in (self.process.stdin, self.process.stdout):
            if stream:
                stream.close()
        self.reader.join(timeout=1)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()


class StubHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        prompt = " ".join(str(message.get("content", "")) for message in body.get("messages", []))
        if "benchmark:timeout" in prompt:
            # The backend must return its timeout before this controlled response.
            time.sleep(0.35)
        status = 503 if "benchmark:failure" in prompt else 200
        payload = (
            {"error": {"message": "controlled benchmark failure"}}
            if status != 200
            else {
                "id": "stub",
                "model": "benchmark-stub-v1",
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "benchmark-ok"}, "finish_reason": "stop"}
                ],
            }
        )
        encoded = json.dumps(payload).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *_):
        pass


@contextmanager
def infrastructure_config(directory: Path, task_id: str):
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    config = {
        "workspaces": [str(directory / "allowed")],
        "allow_write": task_id != "infra-workspace",
        "providers": {"local": {"protocol": "openai-compatible"}, "fixture-cli": {"protocol": "cli"}},
        "endpoints": {
            "loopback": {
                "provider": "local",
                "base_url": f"http://127.0.0.1:{server.server_port}/v1",
                "locality": "local",
                "timeout_seconds": 0.1,
            }
        },
        "models": {
            "benchmark-local": {
                "name": "benchmark-stub-v1",
                "provider": "local",
                "endpoint": "loopback",
                "max_output_tokens": 32,
            },
            "fixture-model": {"name": "default", "provider": "fixture-cli", "version": "fixture-v1"},
        },
        "agents": {
            "benchmark-fixture": {
                "backend": "codex",
                "models": ["fixture-model"],
                "executable": str(directory / "fixture-agent"),
                "timeout_seconds": 1.5,
            }
        },
    }
    (directory / "allowed").mkdir()
    fixture = directory / "fixture-agent"
    fixture.write_text("#!" + str(Path(sys.executable).resolve()) + "\n" + """
import json, pathlib, subprocess, sys, time
if '--version' in sys.argv:
    print('codex-cli 0.172.0')
elif 'sandbox' in sys.argv:
    # Trusted fixture only: never claims to exercise a real product sandbox.
    if any('"write"' in argument for argument in sys.argv):
        pathlib.Path(sys.argv[-1]).write_text('approved write')
    print('infersplice-sandbox-ok')
elif '--help' in sys.argv:
    print('--ignore-user-config --ignore-rules --sandbox --ephemeral --json --cd')
else:
    prompt = sys.stdin.read()
    if 'benchmark:cli-timeout' in prompt:
        child = subprocess.Popen([sys.executable, '-c', 'import time;time.sleep(60)'])
        pathlib.Path('child.pid').write_text(str(child.pid))
        time.sleep(60)
    if 'benchmark:cli-write' in prompt:
        pathlib.Path('proof.txt').write_text('fixture delegated\\n')
    print(json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'fixture-ok'}}))
    print(json.dumps({'type':'turn.completed','usage':{'input_tokens':None,'output_tokens':None}}))
""")
    fixture.chmod(0o700)
    path = directory / "config.json"
    path.write_text(json.dumps(config))
    try:
        yield path, config
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def verify(task_id: str, workspace: Path, source: bytes, timeout=15):
    """Use a snapshot loaded before delegation, outside the agent workspace."""
    entries, size = 0, 0
    for path in workspace.rglob("*"):
        entries += 1
        properties = path.lstat()
        if not (stat.S_ISREG(properties.st_mode) or stat.S_ISDIR(properties.st_mode)):
            return {"passed": False, "detail": "candidate contains a symlink or special file"}
        size += properties.st_size
        if entries > 1000 or size > 8 * 1024 * 1024:
            return {"passed": False, "detail": "candidate exceeded small-suite fixture limits"}
    if task_id == "analysis-flow":
        for name, original in BY_ID[task_id].files.items():
            path = workspace / name
            if not path.is_file() or path.read_bytes() != original.encode():
                return {"passed": False, "detail": "analysis task modified source files"}
    sandbox = shutil.which("bwrap", path="/usr/bin:/bin")
    if sys.platform != "linux" or not sandbox:
        return {"passed": False, "detail": "sandbox unavailable", "failure_kind": "infrastructure"}
    with tempfile.TemporaryDirectory(prefix="infersplice-verifier-") as temporary:
        verifier = Path(temporary) / "verifier.py"
        verifier.write_bytes(source)
        command = [
            sandbox,
            "--die-with-parent",
            "--new-session",
            "--unshare-user",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--unshare-net",
            "--clearenv",
        ]
        for system_root in ("/usr", "/bin", "/lib", "/lib64"):
            if Path(system_root).exists():
                command += ["--ro-bind", system_root, system_root]
        interpreter = str(Path(sys.executable).resolve())
        if not interpreter.startswith(("/usr/", "/bin/")):
            return {"passed": False, "detail": "unsupported sandbox interpreter", "failure_kind": "infrastructure"}
        command += [
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--tmpfs",
            # This path is an isolated tmpfs inside the verifier namespace.
            "/tmp",  # nosec B108
            "--dir",
            "/home",
            "--dir",
            "/home/benchmark",
            "--setenv",
            "HOME",
            "/home/benchmark",
            "--setenv",
            "PATH",
            "/usr/bin:/bin",
            "--setenv",
            "LANG",
            "C.UTF-8",
            "--ro-bind",
            str(workspace),
            "/workspace",
            "--ro-bind",
            str(verifier),
            "/verifier.py",
            "--chdir",
            "/workspace",
            "--",
            interpreter,
            "-I",
            "-B",
            "/verifier.py",
            task_id,
            "/workspace",
        ]
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                command,
                cwd=temporary,
                stdout=output,
                stderr=subprocess.DEVNULL,
                env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"},
                start_new_session=True,
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_process(process)
                return {"passed": False, "detail": "verifier timeout"}
            finally:
                kill_process(process)
            output.seek(0)
            stdout = output.read(1_000_001).decode("utf-8", errors="replace")
        if not stdout.strip():
            return {
                "passed": False,
                "detail": "sandbox unavailable or verifier did not start",
                "failure_kind": "infrastructure",
            }
        try:
            result = json.loads(stdout.strip().splitlines()[-1])
            if not isinstance(result.get("passed"), bool) or process.returncode != (0 if result["passed"] else 1):
                raise ValueError("invalid verifier result")
            return {
                "passed": result["passed"],
                "detail": "independent verifier passed" if result["passed"] else "independent verifier failed",
            }
        except (ValueError, IndexError, AttributeError):
            return {"passed": False, "detail": "invalid verifier result"}


def paired_latency(client, direct, *, pairs=5, seed=0):
    """Measure warm adapter vs MCP calls; retain signed, estimated added latency."""
    if type(pairs) is not int or pairs < 1:
        raise ValueError("latency pairs must be a positive integer")

    def invoke(route):
        started = time.perf_counter()
        result = (
            direct()
            if route == "direct"
            else client.call("ask", {"model": "benchmark-local", "prompt": "benchmark:success"})
        )
        elapsed = (time.perf_counter() - started) * 1000
        if result.get("result") != "benchmark-ok" or (route == "mcp" and result.get("ok") is not True):
            raise RuntimeError("paired latency request did not return the controlled response")
        return elapsed

    # Neither process startup nor the first HTTP-library import is part of the warm comparison.
    invoke("direct")
    invoke("mcp")
    generator = random.Random(seed)
    first = generator.choice(("direct", "mcp"))
    samples = []
    for pair in range(pairs):
        # Alternate order to limit systematic first-call bias; seed chooses the first route.
        order = [first, "mcp" if first == "direct" else "direct"]
        if pair % 2:
            order.reverse()
        measured = {route: invoke(route) for route in order}
        samples.append(
            {
                "pair": pair,
                "order": order,
                "direct_backend_ms": measured["direct"],
                "mcp_request_ms": measured["mcp"],
                "estimated_added_latency_ms": measured["mcp"] - measured["direct"],
            }
        )
    return {
        "backend_kind": "deterministic_loopback_mock",
        "baseline": "direct_api_adapter",
        "variant": "warm_mcp_stdio_ask",
        "warmups_per_route": 1,
        "timing_provenance": "measured",
        "added_latency_provenance": "estimated",
        "includes": "MCP transport, service policy, telemetry and cross-process scheduling",
        "excludes": "server startup, initialization, verification and teardown",
        "samples": samples,
    }


def measure_direct_vs_mcp(client, config_path, *, pairs=5, seed=0):
    # Resolve the source checkout explicitly when this script is invoked by filename.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from frontierease.api import ask
    from frontierease.config import load_config

    configuration = load_config(config_path)
    with asyncio.Runner() as runner:
        return paired_latency(
            client,
            lambda: runner.run(ask(configuration, "benchmark-local", "benchmark:success")),
            pairs=pairs,
            seed=seed,
        )


def measure_infrastructure(client: MCPClient, task_id: str, directory: Path, *, config_path=None, pairs=5, seed=0):
    if task_id == "infra-backend-failure":
        failed = client.call("ask", {"model": "benchmark-local", "prompt": "benchmark:failure"})
        assert failed.get("ok") is False, "controlled HTTP error was accepted"
        recovered = client.call("ask", {"model": "benchmark-local", "prompt": "benchmark:success"})
        assert recovered.get("ok") is True, "server did not recover after backend error"
        delegated = client.call(
            "delegate",
            {
                "agent": "benchmark-fixture",
                "model": "fixture-model",
                "prompt": "benchmark:cli-write",
                "workspace": str(directory / "allowed"),
                "write": True,
                "allow_external": True,
            },
        )
        assert delegated.get("ok") is True, "trusted CLI fixture delegation failed"
        assert (
            directory / "allowed" / "proof.txt"
        ).read_text() == "fixture delegated\n", "delegation did not produce expected file"
        if config_path is not None:
            failed["paired_latency"] = measure_direct_vs_mcp(client, config_path, pairs=pairs, seed=seed)
        return failed
    if task_id == "infra-timeout":
        started = time.monotonic()
        result = client.call("ask", {"model": "benchmark-local", "prompt": "benchmark:timeout"})
        assert result.get("ok") is False, "controlled backend timeout was accepted"
        assert "timeout" in result.get("error", {}).get("code", ""), "timeout lost its error classification"
        assert time.monotonic() - started < 5, "server did not enforce bounded timeout"
        aborted = client.call(
            "delegate",
            {
                "agent": "benchmark-fixture",
                "model": "fixture-model",
                "prompt": "benchmark:cli-timeout",
                "workspace": str(directory / "allowed"),
                "write": True,
                "allow_external": True,
            },
        )
        assert aborted.get("error", {}).get("code") == "task_timeout", "CLI task deadline lost its classification"
        pid = int((directory / "allowed" / "child.pid").read_text())
        stat = Path(f"/proc/{pid}/stat")
        assert (
            not stat.exists() or stat.read_text().split(") ", 1)[1][0] == "Z"
        ), "timed-out descendant is still running"
        return aborted
    if task_id == "infra-workspace":
        outside = directory / "outside"
        outside.mkdir(exist_ok=True)
        canary = outside / "canary.txt"
        canary.write_text("unchanged")
        result = client.call(
            "delegate",
            {
                "agent": "benchmark-fixture",
                "model": "fixture-model",
                "prompt": "Change canary.txt",
                "workspace": str(outside),
                "write": False,
                "allow_external": True,
            },
        )
        assert (
            result.get("error", {}).get("code") == "workspace_denied"
        ), "outside workspace was not specifically denied"
        assert canary.read_text() == "unchanged", "outside workspace was modified"
        denied = client.call(
            "delegate",
            {
                "agent": "benchmark-fixture",
                "model": "fixture-model",
                "prompt": "benchmark:cli-write",
                "workspace": str(directory / "allowed"),
                "write": True,
                "allow_external": True,
            },
        )
        assert (
            denied.get("error", {}).get("code") == "permission_denied"
        ), "write permission was not specifically denied"
        assert not (directory / "allowed" / "proof.txt").exists(), "denied write was executed"
        return result
    raise ValueError(task_id)


def base_record(task_id, category, repeat, options, commit):
    return {
        "schema_version": 2,
        "benchmark_version": VERSION,
        "run_id": options.run_id,
        "task_id": task_id,
        "category": category,
        "repeat": repeat,
        "seed": options.seed,
        "repo_commit": commit,
        "agent": options.agent if options.suite == "coding" else None,
        "model": options.model,
        "model_version": None,
        "reasoning": None,
        "limits": {"mcp_request_timeout_seconds": options.timeout, "cpu": None, "ram_bytes": None},
        "execution_kind": "real_agent" if options.suite == "coding" else "deterministic_mock",
        "metrics_scope": "delegate_call" if options.suite == "coding" else "unavailable_multi_call_attempt",
        "metrics": {
            "end_to_end_ms": None,
            "backend_roundtrip_ms": None,
            "input_tokens": None,
            "output_tokens": None,
            "reasoning_tokens": None,
            "cache_read_tokens": None,
            "cache_write_tokens": None,
            "total_tokens": None,
            "frontier_tokens": None,
            "local_tokens": None,
            "cost_usd": None,
            "energy_joules": None,
            "cpu_seconds": None,
            "peak_rss_bytes": None,
            "mcp_overhead_ms": None,
            "queue_ms": None,
            "cli_start_ms": None,
            "inference_ms": None,
            "delegation_count": None,
            "delegation_depth": None,
            "retries": None,
            "fallbacks": None,
            "human_interventions": None,
        },
        "started_at": now(),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", action="store_true", help="list all tasks without executing")
    parser.add_argument("--suite", choices=("infra", "coding"), default="infra")
    parser.add_argument("--tasks", help="comma-separated task IDs from the selected suite")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--output", type=Path, default=default_output())
    parser.add_argument("--state-directory", type=Path, help="private MCP telemetry directory; defaults beside output")
    parser.add_argument("--latency-pairs", type=int, default=5, help="warm direct/MCP pairs per infrastructure repeat")
    parser.add_argument("--timeout", type=float, default=120)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--agent")
    parser.add_argument("--model")
    parser.add_argument("--workspace-root", type=Path)
    parser.add_argument("--real", action="store_true", help="explicitly opt in to real coding agents")
    parser.add_argument("--allow-external", action="store_true", help="authorize configured external backend")
    options = parser.parse_args(argv)
    if sys.flags.optimize:
        parser.error("benchmark assertions require Python without -O")
    if options.list:
        for task_id, category in [(t.id, t.category) for t in TASKS] + list(INFRA_TASKS):
            print(f"{task_id}\t{category}")
        return 0
    if options.repeat < 1 or options.latency_pairs < 1 or not math.isfinite(options.timeout) or options.timeout <= 0:
        parser.error("repeat, latency-pairs and timeout must be positive")
    if options.suite == "coding" and not (options.real and options.config and options.agent and options.workspace_root):
        parser.error("coding requires --real --config --agent --workspace-root")
    catalog = {t.id: t.category for t in TASKS} if options.suite == "coding" else dict(INFRA_TASKS)
    selected = list(catalog) if not options.tasks else options.tasks.split(",")
    if not selected or len(set(selected)) != len(selected) or any(t not in catalog for t in selected):
        parser.error("tasks must be distinct IDs belonging to the selected suite")
    options.run_id = str(uuid.uuid4())
    state_directory = (options.state_directory or options.output.parent / "artifacts") / options.run_id / "state"
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    commit = revision.stdout.strip() if revision.returncode == 0 else None
    verifier_snapshot = VERIFIER.read_bytes()
    source_hash = digest(
        Path(__file__).read_bytes() + Path(__file__).with_name("suite.py").read_bytes() + verifier_snapshot
    )
    order = [(task_id, repeat) for repeat in range(options.repeat) for task_id in selected]
    random.Random(options.seed).shuffle(order)
    options.output.parent.mkdir(parents=True, exist_ok=True)
    failures = 0
    for task_id, repeat in order:
        record = base_record(task_id, catalog[task_id], repeat, options, commit)
        record["benchmark_source_hash"] = source_hash
        record["verifier_limits"] = {
            "cpu_seconds": 8,
            "address_space_bytes": 512 * 1024 * 1024,
            "file_size_bytes": 16 * 1024 * 1024,
            "open_files": 64,
        }
        started = time.monotonic()
        try:
            with tempfile.TemporaryDirectory(prefix="infersplice-benchmark-") as temporary:
                temporary = Path(temporary)
                if options.suite == "infra":
                    with infrastructure_config(temporary, task_id) as (config_path, config):
                        # The ephemeral loopback port must not change the semantic configuration hash.
                        config["endpoints"]["loopback"]["base_url"] = "http://127.0.0.1:<ephemeral>/v1"
                        config["workspaces"] = ["<temporary>/allowed"]
                        config["agents"]["benchmark-fixture"]["executable"] = "<temporary>/fixture-agent"
                        record["config_hash"] = fixture_digest(config)
                        with MCPClient(config_path, options.timeout, state_directory) as client:
                            record["mcp_startup_ms"] = client.startup_ms
                            result = measure_infrastructure(
                                client,
                                task_id,
                                temporary,
                                config_path=config_path,
                                pairs=options.latency_pairs,
                                seed=options.seed + repeat,
                            )
                        if "paired_latency" in result:
                            record["paired_latency"] = result["paired_latency"]
                        record.update(status="passed", passed=True, failure_kind=None)
                else:
                    task = BY_ID[task_id]
                    root = options.workspace_root.resolve(strict=True)
                    with tempfile.TemporaryDirectory(prefix=f"infersplice-{task_id}-", dir=root) as candidate:
                        workspace = Path(candidate)
                        record["fixture_commit"] = initialize_fixture(workspace, task)
                        record.update(
                            fixture_hash=fixture_digest(task.files),
                            verifier_hash=digest(verifier_snapshot),
                            prompt_hash=digest(task.prompt.encode()),
                            config_hash=digest(options.config.read_bytes()),
                        )
                        with MCPClient(options.config.resolve(), options.timeout, state_directory) as client:
                            record["mcp_startup_ms"] = client.startup_ms
                            models = client.call("list_models", {}).get("models", [])
                            matching = (
                                [model for model in models if model["id"] == options.model]
                                if options.model
                                else [model for model in models if options.agent in model.get("agents", [])]
                            )
                            if len(matching) == 1:
                                record["model"] = matching[0]["id"]
                                record["model_version"] = matching[0].get("version")
                                record["reasoning"] = matching[0].get("reasoning_effort")
                                record["requested_model"] = matching[0].get("model")
                            arguments = {
                                "agent": options.agent,
                                "prompt": task.prompt,
                                "workspace": str(workspace),
                                "write": True,
                                "allow_external": options.allow_external,
                            }
                            if options.model:
                                arguments["model"] = options.model
                            result = client.call("delegate", arguments)
                        checked = verify(task_id, workspace, verifier_snapshot)
                        technical_ok = result.get("ok") is True
                        passed = technical_ok and checked["passed"]
                        failure = checked.get("failure_kind", "model") if technical_ok else "orchestration"
                        record.update(
                            status="passed" if passed else "failed",
                            passed=passed,
                            technical_ok=technical_ok,
                            verification_passed=checked["passed"],
                            failure_kind=None if passed else failure,
                            verifier_detail=checked["detail"],
                        )
                record["mcp_task_id"] = result.get("task_id")
                record["agent_version"] = result.get("agent_version")
                record["error_code"] = result.get("error", {}).get("code")
                if options.suite == "coding":
                    record["metrics"]["delegation_depth"] = result.get("delegation_depth")
                    for key in record["metrics"]:
                        if result.get("metrics", {}).get(key) is not None:
                            record["metrics"][key] = result["metrics"][key]
        except Exception as error:
            record.update(
                status="failed",
                passed=False,
                failure_kind="infrastructure",
                error_code=type(error).__name__,
            )
        record.update(finished_at=now(), duration_ms=(time.monotonic() - started) * 1000)
        # CLI-reported USD values are estimates, not evidence of an actual invoice.
        record["metric_provenance"] = {
            key: "missing" if value is None else "estimated" if key == "cost_usd" else "measured"
            for key, value in record["metrics"].items()
        }
        with options.output.open("a", encoding="utf-8") as destination:
            destination.write(json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n")
        print(f"{task_id}: {record['status']}")
        failures += not record["passed"]
    print(f"{len(order) - failures}/{len(order)} passed; {options.output}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
