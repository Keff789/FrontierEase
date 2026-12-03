"""Deterministic validation of the opt-in helper, never real inference in CI."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from infersplice.errors import BackendError
from scripts.smoke_local import main, prepare_config, run_smoke, summarize_result


def _config(path: Path, url="http://127.0.0.1:1234/v1"):
    value = {
        "providers": {"local": {"protocol": "openai-compatible"}, "cloud": {"protocol": "cli"}},
        "endpoints": {"selected": {"provider": "local", "base_url": url, "api_key_env": "SMOKE_TEST_KEY"}},
        "models": {
            "chosen": {"name": "operator-model", "provider": "local", "endpoint": "selected"},
            "unrelated": {"name": "default", "provider": "cloud"},
        },
        "agents": {
            "local-coder": {"backend": "opencode", "locality": "local", "models": ["chosen"]},
            "unrelated": {"backend": "codex", "models": ["unrelated"]},
        },
        "workspaces": [str(path.parent)],
        "allow_write": True,
    }
    path.write_text(json.dumps(value), encoding="utf-8")
    return value


def test_preflight_retains_only_selected_route_and_never_grants_write(tmp_path, monkeypatch):
    path = tmp_path / "operator.json"
    _config(path)
    monkeypatch.setenv("SMOKE_TEST_KEY", "synthetic-selected-key")
    monkeypatch.setenv("UNRELATED_PRIVATE_KEY", "synthetic-unrelated-key")
    config, env = prepare_config(path, "chosen", agent_id="local-coder", workspace=tmp_path, timeout=9)
    assert set(config.providers) == {"local"}
    assert set(config.endpoints) == {"selected"}
    assert set(config.models) == {"chosen"}
    assert set(config.agents) == {"local-coder"}
    assert config.allow_write is False
    assert config.models["chosen"].max_output_tokens == 64
    assert config.timeout_seconds == config.endpoints["selected"].timeout_seconds == 9
    assert env == {"INFERSPLICE_SMOKE_ENDPOINT_KEY": "synthetic-selected-key"}
    assert "synthetic-selected-key" not in config.model_dump_json()


@pytest.mark.parametrize(
    ("change", "arguments", "code"),
    [
        ("external", {}, "local_endpoint_required"),
        ("missing_key", {}, "missing_credentials"),
        ("disabled_agent", {"agent_id": "local-coder"}, "local_opencode_required"),
        ("unchanged", {"agent_id": "local-coder"}, "workspace_required"),
        ("unchanged", {"model_id": "absent"}, "api_model_required"),
        ("unchanged", {"workspace": Path("/")}, "agent_required"),
        ("unchanged", {"timeout": float("nan")}, "invalid_timeout"),
    ],
)
def test_preflight_rejects_missing_or_unauthorized_routes(tmp_path, monkeypatch, change, arguments, code):
    path = tmp_path / "operator.json"
    value = _config(path)
    monkeypatch.setenv("SMOKE_TEST_KEY", "synthetic-selected-key")
    if change == "external":
        value["endpoints"]["selected"].update(base_url="https://example.invalid/v1", locality="external")
        value["agents"]["local-coder"]["locality"] = "external"
    elif change == "missing_key":
        monkeypatch.delenv("SMOKE_TEST_KEY")
    elif change == "disabled_agent":
        value["agents"]["local-coder"]["enabled"] = False
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(BackendError, match=code):
        prepare_config(path, **{"model_id": "chosen", **arguments})


def test_errors_and_model_output_are_not_printed(tmp_path, capsys):
    assert main(["--config", str(tmp_path / "private-missing.json"), "--model", "chosen"]) == 1
    output = capsys.readouterr().out
    assert json.loads(output) == {"ok": False, "error": "config_not_found"}
    assert str(tmp_path) not in output
    response = SimpleNamespace(
        content=[SimpleNamespace(text=json.dumps({"ok": False, "error": {"code": "private provider text"}}))],
        isError=True,
    )
    assert summarize_result("ask", response) == {"stage": "ask", "ok": False, "error": "backend_error"}
    response.content[0].text = json.dumps({"ok": True, "result": "private model response"})
    response.isError = False
    assert summarize_result("ask", response) == {"stage": "ask", "ok": False, "error": "unexpected_answer"}


@pytest.mark.parametrize(
    "arguments", [["--timeout", "SMOKE_PRIVATE_SENTINEL"], ["--private-flag", "SMOKE_PRIVATE_SENTINEL"]]
)
def test_invalid_cli_arguments_do_not_echo_operator_values(arguments, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--config", "/synthetic/private-config.json", "--model", "SMOKE_PRIVATE_MODEL", *arguments])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert json.loads(output.err) == {"ok": False, "error": "invalid_arguments"}
    assert "SMOKE_PRIVATE" not in output.err and "private-config" not in output.err


def test_only_selected_tls_references_are_remapped_for_child(tmp_path, monkeypatch):
    path = tmp_path / "operator.json"
    value = _config(path, "https://127.0.0.1:1234/v1")
    ca_file = tmp_path / "synthetic-trust.pem"
    ca_file.write_text("synthetic trust fixture", encoding="utf-8")
    value["endpoints"]["selected"].update(
        tls_mode="pinned", ca_file_env="SMOKE_TEST_CA", certificate_sha256_env="SMOKE_TEST_PIN"
    )
    path.write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setenv("SMOKE_TEST_KEY", "synthetic-selected-key")
    monkeypatch.setenv("SMOKE_TEST_CA", str(ca_file))
    monkeypatch.setenv("SMOKE_TEST_PIN", "a" * 64)
    checked = []
    monkeypatch.setattr("scripts.smoke_local.endpoint_ssl_context", lambda selected: checked.append(selected))
    config, env = prepare_config(path, "chosen")
    selected = config.endpoints["selected"]
    assert len(checked) == 1 and checked[0].tls_mode == "pinned"
    assert selected.ca_file_env == "INFERSPLICE_SMOKE_CA_FILE"
    assert selected.certificate_sha256_env == "INFERSPLICE_SMOKE_CERTIFICATE_PIN"
    assert env == {
        "INFERSPLICE_SMOKE_ENDPOINT_KEY": "synthetic-selected-key",
        "INFERSPLICE_SMOKE_CA_FILE": str(ca_file),
        "INFERSPLICE_SMOKE_CERTIFICATE_PIN": "a" * 64,
    }


def test_explicit_insecure_smoke_does_not_invent_additional_environment_gate(tmp_path, monkeypatch):
    path = tmp_path / "operator.json"
    value = _config(path, "https://127.0.0.1:1234/v1")
    value["endpoints"]["selected"]["verify_ssl"] = False
    path.write_text(json.dumps(value), encoding="utf-8")
    monkeypatch.setenv("SMOKE_TEST_KEY", "synthetic-selected-key")
    with pytest.warns(RuntimeWarning, match="Insecure development TLS"):
        selected, env = prepare_config(path, "chosen")
    assert selected.endpoints["selected"].tls_mode == "insecure-development"
    assert selected.endpoints["selected"].insecure_tls_consent_env is None
    assert env == {"INFERSPLICE_SMOKE_ENDPOINT_KEY": "synthetic-selected-key"}


@pytest.mark.asyncio
async def test_real_mcp_helper_uses_only_synthetic_selected_loopback_endpoint(tmp_path, monkeypatch):
    requests = []

    async def endpoint(reader, writer):
        try:
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = header.decode("ascii").split("\r\n")
            headers = dict(line.split(": ", 1) for line in lines[1:] if line)
            body = json.loads(await reader.readexactly(int(headers["Content-Length"])))
            requests.append((lines[0], headers.get("Authorization"), body))
            response = json.dumps({"choices": [{"message": {"content": "INFERSPLICE_LOCAL_SMOKE_OK"}}]}).encode("utf-8")
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: "
                + str(len(response)).encode("ascii")
                + b"\r\n\r\n"
                + response
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(endpoint, "127.0.0.1", 0)
    try:
        port = server.sockets[0].getsockname()[1]
        path = tmp_path / "operator.json"
        _config(path, f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("SMOKE_TEST_KEY", "synthetic-selected-key")
        config, env = prepare_config(path, "chosen", timeout=10)
        result = await run_smoke(config, env, "chosen", None, 10)
        assert result == {"ok": True, "stages": [{"stage": "ask", "ok": True}]}
        assert len(requests) == 1
        route, authorization, body = requests[0]
        assert route == "POST /v1/chat/completions HTTP/1.1"
        assert authorization == "Bearer synthetic-selected-key"
        assert body["model"] == "operator-model"
        assert body["max_tokens"] == 64
        assert "tools" not in body
    finally:
        server.close()
        await server.wait_closed()
