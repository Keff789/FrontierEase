"""The canonical product and legacy namespace share one implementation and state."""

import os
import subprocess
import sys

import pytest

from frontierease import cli
from frontierease.config import load_config
from frontierease.errors import BackendError
from frontierease.telemetry import TelemetryStore, default_database_path


def test_legacy_and_canonical_imports_share_models_and_mutable_module_state():
    import frontierease.config
    import frontierease.service
    import infersplice.config
    import infersplice.service

    assert frontierease.config is infersplice.config
    assert frontierease.service is infersplice.service
    assert frontierease.config.AppConfig is infersplice.config.AppConfig


def test_canonical_configuration_environment_wins_and_legacy_still_works(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy.yaml"
    canonical = tmp_path / "canonical.yaml"
    legacy.write_text("timeout_seconds: 200\n")
    canonical.write_text("timeout_seconds: 300\n")
    monkeypatch.setenv("INFERSPLICE_CONFIG", str(legacy))
    monkeypatch.delenv("FRONTIEREASE_CONFIG", raising=False)
    assert load_config().timeout_seconds == 200
    monkeypatch.setenv("FRONTIEREASE_CONFIG", str(canonical))
    assert load_config().timeout_seconds == 300
    assert load_config(legacy).timeout_seconds == 200


def test_default_journal_reopens_existing_legacy_history(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert default_database_path() == tmp_path / "frontierease" / "telemetry.sqlite3"
    legacy = tmp_path / "infersplice" / "telemetry.sqlite3"
    previous = TelemetryStore(legacy)
    task = previous.start_task(backend="fixture")
    previous.finish_task(task.task_id, status="completed")
    assert default_database_path() == legacy
    assert TelemetryStore().get_task(task.task_id).status == "completed"


@pytest.mark.parametrize("namespace", ["frontierease", "infersplice"])
def test_both_module_entrypoints_work_from_outside_checkout(tmp_path, namespace):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path)}
    result = subprocess.run(
        [sys.executable, "-I", "-m", namespace, "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert "FrontierEase" in result.stdout
    report = subprocess.run(
        [sys.executable, "-I", "-m", namespace + ".telemetry", "--help"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=10,
    )
    assert "FrontierEase" in report.stdout


@pytest.mark.parametrize("key", ["FRONTIEREASE_DELEGATION_DEPTH", "INFERSPLICE_DELEGATION_DEPTH"])
async def test_each_recursion_environment_name_fails_closed(tmp_path, monkeypatch, key):
    from frontierease.config import AgentConfig, ModelConfig

    monkeypatch.setenv(key, "1")
    with pytest.raises(BackendError, match="recursive_delegation"):
        await cli.run_agent(
            AgentConfig(backend="codex"),
            "synthetic",
            tmp_path,
            False,
            ModelConfig(name="default", provider="fixture"),
            2,
        )
