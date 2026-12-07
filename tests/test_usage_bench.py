"""Benchmark arm isolation: baselines never see FrontierEase instructions or tools; treatments always do."""

import json

import pytest

from frontierease.usage import bench


@pytest.fixture
def home(tmp_path, monkeypatch):
    root = tmp_path / "home"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / ".credentials.json").write_text("{}")
    (root / ".codex").mkdir()
    (root / ".codex" / "auth.json").write_text("{}")
    monkeypatch.setenv("HOME", str(root))
    return root


@pytest.fixture
def mcp(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text(json.dumps({"mcpServers": {"frontierease": {"command": "/opt/fe"}}}))
    return path


def test_claude_baseline_has_no_frontierease_tools_or_instructions(home, mcp, tmp_path):
    command, _ = bench._client_command("claude_code", "baseline", "task", "m", "high", mcp, "http://c", [])
    joined = " ".join(command)
    assert "--strict-mcp-config" in command
    assert command[command.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    assert "frontierease" not in joined and "Task" not in command[command.index("--allowedTools") + 1]
    env = bench.isolated_profile("claude_code", tmp_path / "base", None, "m", "high")
    profile = tmp_path / "base"
    assert env == {"CLAUDE_CONFIG_DIR": str(profile)}
    assert not (profile / "CLAUDE.md").exists()
    assert (profile / ".credentials.json").is_symlink()  # official login reused, never copied


def test_claude_treatment_and_native_parallel_arms(home, mcp, tmp_path):
    command, _ = bench._client_command("claude_code", "treatment", "task", "m", "high", mcp, "http://c", [],
                                       "frontierease")
    assert command[command.index("--mcp-config") + 1] == str(mcp)
    assert "mcp__frontierease__*" in command[command.index("--allowedTools") + 1]
    bench.isolated_profile("claude_code", tmp_path / "treat", "delegation block", "m", "high")
    assert (tmp_path / "treat" / "CLAUDE.md").read_text() == "delegation block"
    native, _ = bench._client_command("claude_code", "baseline", "task", "m", "high", mcp, "http://c", [],
                                      "native_parallel")
    tools = native[native.index("--allowedTools") + 1]
    assert "Task" in tools and "frontierease" not in tools
    assert native[native.index("--mcp-config") + 1] == '{"mcpServers":{}}'
    # Both arms pin the same model and effort.
    for arm in (command, native):
        assert arm[arm.index("--model") + 1] == "m" and arm[arm.index("--effort") + 1] == "high"


def test_codex_baseline_isolation_and_no_native_parallel(home, mcp, tmp_path):
    baseline, _ = bench._client_command("codex", "baseline", "task", "m", "high", mcp, "http://c", [])
    assert not any("mcp_servers.frontierease" in part for part in baseline)
    treatment, _ = bench._client_command("codex", "treatment", "task", "m", "high", mcp, "http://c", [],
                                         "frontierease")
    assert any(part == 'mcp_servers.frontierease.command="/opt/fe"' for part in treatment)
    with pytest.raises(ValueError):
        bench._client_command("codex", "baseline", "task", None, None, None, "http://c", [], "native_parallel")
    bench.isolated_profile("codex", tmp_path / "cx", None, "m", "high")
    assert not (tmp_path / "cx" / "AGENTS.md").exists()
    assert (tmp_path / "cx" / "config.toml").read_text() == 'model = "m"\nmodel_reasoning_effort = "high"\n'


def test_arm_kind_must_match_mode(tmp_path):
    with pytest.raises(ValueError):
        bench.run_arm(caller="claude_code", mode="baseline", prompt_file=tmp_path / "p", snapshot=tmp_path,
                      workspace=tmp_path / "w", accept=["true"], collector="http://c", telemetry_db=tmp_path / "t",
                      arm_kind="frontierease")
