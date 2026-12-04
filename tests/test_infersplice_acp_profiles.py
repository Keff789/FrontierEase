"""Private ACP profiles stay inside the existing filesystem and network sandbox."""

import hashlib
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
from pydantic import ValidationError

from infersplice.acp_runtime import _profile_lease, run_local_acp
from infersplice.config import ACPProfile, AgentConfig, ModelConfig
from infersplice.errors import BackendError

PROFILE_AGENT = """\
import json
import os
import socket
import sys
from pathlib import Path

home = Path.home()
assert (home / "synthetic-cache").read_text() == "authorized fixture"
assert not (home / ".ssh").exists()
assert not os.environ.get("PRIVATE_HOST_CANARY")
assert not os.environ.get("GEMINI_API_KEY")
assert not os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
assert len(socket.if_nameindex()) == 1
assert Path("/run/infersplice-profile/support.txt").read_text() == "reviewed fixture"
try:
    Path("/run/infersplice-profile/forbidden").touch()
except OSError:
    pass
else:
    raise AssertionError("support is writable")
sock = socket.socket()
sock.settimeout(.2)
assert sock.connect_ex(("192.0.2.1", 443)) != 0
sock.close()

def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

for line in sys.stdin:
    request = json.loads(line)
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": 1}
    elif method == "session/new":
        result = {"sessionId": "fixture-session"}
    elif method == "session/prompt":
        prompt = request["params"]["prompt"][0]["text"]
        if prompt == "write":
            Path("artifact.txt").write_text("verified artifact")
        if prompt == "proxy":
            assert os.environ["HTTPS_PROXY"] == os.environ["HTTP_PROXY"]
            assert not os.environ["NO_PROXY"]
            from urllib.parse import urlsplit
            proxy = urlsplit(os.environ["HTTPS_PROXY"])
            with socket.create_connection((proxy.hostname, proxy.port), timeout=2) as connection:
                connection.sendall(b"CONNECT denied.example.org:443 HTTP/1.1\\r\\nHost: denied.example.org:443\\r\\n\\r\\n")
                assert b"403" in connection.recv(4096)
        counter = home / "synthetic-counter"
        n = int(counter.read_text()) + 1 if counter.exists() else 1
        counter.write_text(str(n))
        send({"method": "session/update", "params": {"sessionId": "fixture-session", "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": str(n)}
        }}})
        result = {"stopReason": "end_turn"}
    else:
        continue
    send({"id": request["id"], "result": result})
"""


@pytest.fixture
def profile_agent(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    workspace.mkdir(mode=0o700)
    home = tmp_path / "private-home"
    home.mkdir(mode=0o700)
    support = tmp_path / "private-support"
    support.mkdir(mode=0o700)
    (support / "support.txt").write_text("reviewed fixture")
    (home / "synthetic-cache").write_text("authorized fixture")
    script = workspace / "agent.py"
    script.write_text(PROFILE_AGENT)
    executable = Path("/usr/bin/python3").resolve()
    if not executable.exists():
        pytest.skip("system Python required")
    with executable.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    agent = AgentConfig(
        backend="acp",
        locality="local",
        executable=str(executable),
        acp_args=["-I", str(script)],
        acp_executable_sha256=digest,
        acp_profile=ACPProfile(home=str(home), support_directory=str(support)),
    )
    monkeypatch.setenv("PRIVATE_HOST_CANARY", "synthetic secret")
    monkeypatch.setenv("GEMINI_API_KEY", "synthetic billing key")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", "/synthetic/account.json")
    return agent, ModelConfig(name="default", provider="fixture"), workspace, home, support


NATIVE = pytest.mark.skipif(sys.platform != "linux" or not shutil.which("bwrap"), reason="Linux bubblewrap required")


@NATIVE
async def test_profile_cache_persists_across_processes_with_native_scoped_write(profile_agent):
    agent, model, workspace, home, support = profile_agent
    first = await run_local_acp(agent, model, "read", workspace, False, 10)
    assert first.text == "1"
    agent = agent.model_copy(update={"acp_allow_write": True})
    second = await run_local_acp(agent, model, "write", workspace, True, 10)
    assert second.text == "2"
    assert (workspace / "artifact.txt").read_text() == "verified artifact"
    assert (home / "synthetic-counter").read_text() == "2"
    assert not (support / "forbidden").exists()


@NATIVE
async def test_external_profile_has_only_the_scoped_proxy(profile_agent):
    agent, model, workspace, *_ = profile_agent
    agent = AgentConfig.model_validate(
        {**agent.model_dump(), "locality": "external", "acp_egress_hosts": ["example.org"]}
    )
    result = await run_local_acp(agent, model, "proxy", workspace, False, 10)
    assert result.text == "1"


@pytest.mark.parametrize("mode", ["world-readable", "symlink", "host-home", "workspace-overlap"])
async def test_untrusted_or_overlapping_profiles_fail_before_agent_launch(profile_agent, mode):
    agent, model, workspace, home, support = profile_agent
    if mode == "world-readable":
        home.chmod(0o755)
    elif mode == "symlink":
        link = home.parent / "link"
        link.symlink_to(home, target_is_directory=True)
        home = link
    elif mode == "host-home":
        home = Path.home()
    else:
        home = workspace
    agent = agent.model_copy(update={"acp_profile": ACPProfile(home=str(home), support_directory=str(support))})
    with pytest.raises(BackendError, match="acp_profile_unsafe"):
        await run_local_acp(agent, model, "read", workspace, False, 10)


def test_external_acp_requires_profile_and_scoped_destinations(profile_agent):
    agent, *_ = profile_agent
    base = agent.model_dump()
    for update in (
        {"locality": "external"},
        {"locality": "external", "acp_profile": None, "acp_egress_hosts": ["example.org"]},
        {"locality": "local", "acp_egress_hosts": ["example.org"]},
        {"acp_egress_hosts": ["*.example.org"]},
        {"acp_egress_hosts": ["127.0.0.1"]},
        {"backend": "codex"},
    ):
        with pytest.raises(ValidationError):
            AgentConfig.model_validate({**base, **update})


def test_profile_configuration_hides_private_values_in_repr():
    profile = ACPProfile(home="/synthetic/private-home", support_directory="/synthetic/private-support")
    assert "synthetic" not in repr(profile)
    for path in ("relative", "/synthetic/../home", "/synthetic/\npath"):
        with pytest.raises(ValidationError):
            ACPProfile(home=path)


@NATIVE
async def test_profile_home_mount_preserves_an_approved_workspace_beneath_the_real_home(profile_agent):
    agent, model, original_workspace, *_ = profile_agent
    with tempfile.TemporaryDirectory(prefix=".infersplice-acp-fixture-", dir=Path.home()) as directory:
        workspace = Path(directory)
        script = workspace / "agent.py"
        script.write_text((original_workspace / "agent.py").read_text())
        agent = agent.model_copy(update={"acp_args": ["-I", str(script)], "acp_allow_write": True})
        result = await run_local_acp(agent, model, "write", workspace, True, 10)
        assert result.text == "1"
        assert (workspace / "artifact.txt").read_text() == "verified artifact"


@NATIVE
async def test_profile_cache_lease_is_exclusive_and_released(profile_agent):
    agent, model, workspace, home, _ = profile_agent
    with _profile_lease(home):
        with pytest.raises(BackendError, match="acp_profile_busy"):
            await run_local_acp(agent, model, "read", workspace, False, 10)
    result = await run_local_acp(agent, model, "read", workspace, False, 10)
    assert result.text == "1"
