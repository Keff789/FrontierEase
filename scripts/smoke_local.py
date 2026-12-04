"""Opt-in MCP smoke against one operator-selected loopback model; no discovery."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any, NoReturn

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from frontierease.cli import SAFE_PATH, validate_workspace
from frontierease.config import AppConfig, load_config, resolve_endpoint, resolve_model_name
from frontierease.errors import BackendError
from frontierease.tls import endpoint_ssl_context

_MARKER = "INFERSPLICE_LOCAL_SMOKE_OK"
_PROMPT = f"Reply with exactly {_MARKER}. Do not use tools or change files."


class _RedactedArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.exit(2, '{"error": "invalid_arguments", "ok": false}\n')


def prepare_config(
    path: Path,
    model_id: str,
    *,
    agent_id: str | None = None,
    workspace: Path | None = None,
    timeout: float = 60,
) -> tuple[AppConfig, dict[str, str]]:
    """Resolve only the chosen local route, without network or CLI operations."""
    if not path.is_absolute():
        raise BackendError("absolute_config_required")
    if not 0 < timeout <= 3600:
        raise BackendError("invalid_timeout")
    config = load_config(path)
    model = config.models.get(model_id)
    if model is None or model.endpoint is None:
        raise BackendError("api_model_required")
    endpoint = config.endpoints[model.endpoint]
    if endpoint.locality != "local":
        raise BackendError("local_endpoint_required")
    if "ask" not in model.allowed_tasks:
        raise BackendError("task_not_allowed")
    resolved = resolve_endpoint(config, model_id)
    endpoint_ssl_context(resolved)  # Validate the selected TLS policy before dispatch.
    child_env = {}
    credential_reference = None
    if resolved.api_key is not None:
        credential_reference = "INFERSPLICE_SMOKE_ENDPOINT_KEY"
        child_env[credential_reference] = resolved.api_key
    trust_references: dict[str, str | None] = {
        "ca_file_env": None,
        "certificate_sha256_env": None,
        "insecure_tls_consent_env": None,
    }
    for source, target, value in (
        ("ca_file_env", "INFERSPLICE_SMOKE_CA_FILE", str(resolved.ca_file) if resolved.ca_file else None),
        ("certificate_sha256_env", "INFERSPLICE_SMOKE_CERTIFICATE_PIN", resolved.certificate_sha256),
        (
            "insecure_tls_consent_env",
            "INFERSPLICE_SMOKE_INSECURE_TLS_CONSENT",
            "true" if resolved.insecure_tls_consent else None,
        ),
    ):
        if value is not None:
            trust_references[source] = target
            child_env[target] = value
    endpoints = {
        model.endpoint: endpoint.model_copy(
            update={
                "base_url": resolved.base_url,
                "api_key_env": credential_reference,
                **trust_references,
                "timeout_seconds": min(timeout, endpoint.timeout_seconds),
            }
        )
    }
    models = {
        model_id: model.model_copy(
            update={"name": resolve_model_name(model), "max_output_tokens": min(model.max_output_tokens, 64)}
        )
    }
    agents = {}
    workspaces = []
    if agent_id is not None:
        agent = config.agents.get(agent_id)
        if agent is None or not agent.enabled or agent.backend != "opencode" or agent.locality != "local":
            raise BackendError("local_opencode_required")
        if model_id not in agent.models:
            raise BackendError("model_not_allowed")
        if "delegate" not in model.allowed_tasks or "delegate" not in agent.allowed_tasks:
            raise BackendError("task_not_allowed")
        if workspace is None:
            raise BackendError("workspace_required")
        approved = validate_workspace(str(workspace), tuple(config.workspaces))
        workspaces = [approved]
        agents[agent_id] = agent.model_copy(
            update={"models": [model_id], "timeout_seconds": min(timeout, agent.timeout_seconds)}
        )
    elif workspace is not None:
        raise BackendError("agent_required")
    # Keep unrelated models, external routes and write permissions out of the
    # smoke server, even when they exist in the operator's selected config.
    return (
        AppConfig(
            providers={model.provider: config.providers[model.provider]},
            endpoints=endpoints,
            models=models,
            agents=agents,
            workspaces=workspaces,
            allow_write=False,
            max_parallel=1,
            timeout_seconds=min(timeout, config.timeout_seconds),
        ),
        child_env,
    )


def summarize_result(name: str, response: Any) -> dict[str, Any]:
    """Never print model responses, endpoint details, prompts or raw errors."""
    try:
        payload = json.loads(response.content[0].text)
        error = payload.get("error", {}).get("code", "backend_error")
        if not isinstance(error, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", error):
            error = "backend_error"
        if response.isError or payload.get("ok") is not True:
            return {"stage": name, "ok": False, "error": error}
        answer = payload.get("result")
        if not isinstance(answer, str) or answer.strip() != _MARKER:
            return {"stage": name, "ok": False, "error": "unexpected_answer"}
        result = {"stage": name, "ok": True}
        if name == "delegate":
            version = payload.get("agent_version")
            if isinstance(version, str) and re.fullmatch(r"[0-9.]{1,32}", version):
                result["agent_version"] = version
        return result
    except (AttributeError, IndexError, TypeError, ValueError):
        return {"stage": name, "ok": False, "error": "invalid_mcp_result"}


async def run_smoke(
    config: AppConfig, child_env: dict[str, str], model_id: str, agent_id: str | None, timeout: float
) -> dict[str, Any]:
    """Run actual stdio MCP; the endpoint and optional CLI are never mocked here."""
    stages = []
    with tempfile.TemporaryDirectory(prefix="infersplice-local-smoke-") as temporary:
        runtime = Path(temporary)
        config_path = runtime / "config.json"
        config_path.write_text(config.model_dump_json(), encoding="utf-8")
        config_path.chmod(0o600)
        env = {
            "PATH": SAFE_PATH,
            "LANG": "C.UTF-8",
            "HOME": str(runtime / "home"),
            "XDG_STATE_HOME": str(runtime / "state"),
            **child_env,
        }
        params = StdioServerParameters(
            command=sys.executable,
            args=["-I", "-m", "frontierease", "--config", str(config_path)],
            env=env,
            cwd=runtime,
        )
        # Child diagnostics can contain operator paths or provider output.
        # Return only stable error codes; use separate private diagnostics if
        # needed rather than making smoke logs a credential or prompt archive.
        with open(os.devnull, "w", encoding="utf-8") as errors:
            async with asyncio.timeout(timeout + 10):
                async with stdio_client(params, errlog=errors) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        response = await session.call_tool(
                            "ask", {"model": model_id, "prompt": _PROMPT, "confidential": True}
                        )
                        stages.append(summarize_result("ask", response))
                        if stages[-1]["ok"] and agent_id is not None:
                            response = await session.call_tool(
                                "delegate",
                                {
                                    "agent": agent_id,
                                    "model": model_id,
                                    "workspace": str(config.workspaces[0]),
                                    "prompt": _PROMPT,
                                    "write": False,
                                    "confidential": True,
                                },
                            )
                            stages.append(summarize_result("delegate", response))
    return {"ok": all(stage["ok"] for stage in stages), "stages": stages}


def main(argv: list[str] | None = None) -> int:
    parser = _RedactedArgumentParser(prog="smoke_local.py", description=__doc__)
    parser.add_argument("--config", type=Path, required=True, help="Absolute operator config path outside Git")
    parser.add_argument("--model", required=True, help="Exact configured model registry ID")
    parser.add_argument("--agent", help="Optional configured local OpenCode agent registry ID")
    parser.add_argument("--workspace", type=Path, help="Explicit approved workspace for read-only delegation")
    parser.add_argument("--timeout", type=float, default=60, help="Smoke budget in seconds (plus 10s MCP cleanup)")
    arguments = parser.parse_args(argv)
    previous_level = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        config, env = prepare_config(
            arguments.config,
            arguments.model,
            agent_id=arguments.agent,
            workspace=arguments.workspace,
            timeout=arguments.timeout,
        )
        result = asyncio.run(run_smoke(config, env, arguments.model, arguments.agent, arguments.timeout))
    except BackendError as exc:
        result = {"ok": False, "error": exc.code}
    except TimeoutError:
        result = {"ok": False, "error": "smoke_timeout"}
    except KeyboardInterrupt:
        return 130
    except Exception:
        result = {"ok": False, "error": "smoke_failed"}
    finally:
        logging.disable(previous_level)
    print(json.dumps(result, sort_keys=True))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
