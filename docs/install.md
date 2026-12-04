# Installation and first MCP connection

Use a maintainer-reviewed InferSplice source revision or a local wheel bundle. This pre-alpha candidate has been tested on Linux with Python 3.11 and 3.12. The commands below use Python 3.12 and were checked with uv 0.9.13. Install uv using its [official instructions](https://docs.astral.sh/uv/getting-started/installation/), then run as an unprivileged user.

From the reviewed source checkout, install the locked runtime dependencies and record the absolute executable paths.

```sh
uv sync --locked --no-dev --python 3.12
infersplice_checkout="$(pwd -P)"
infersplice_bin="$infersplice_checkout/.venv/bin/infersplice"
infersplice_python="$infersplice_checkout/.venv/bin/python"
"$infersplice_bin" --help
```

Keep the checkout at that path while an MCP client uses this environment. Developers can install the test and build tools with `uv sync --locked` and follow the [CI commands](ci.md).

For a wheel installation, use a wheel and matching `requirements.lock.txt` from the same reviewed revision. A maintainer can prepare this local bundle from the checkout with the locked build environment.

```sh
uv sync --locked --python 3.12
infersplice_bundle="$(mktemp -d)"
uv build --wheel --no-build-isolation --out-dir "$infersplice_bundle"
uv export --locked --no-dev --no-emit-project --format requirements-txt \
  --output-file "$infersplice_bundle/requirements.lock.txt"
(
  cd "$infersplice_bundle"
  sha256sum ./*.whl requirements.lock.txt > SHA256SUMS
)
```

Verify the bundle against the maintainer's trusted checksums. Create a fresh runtime environment, install hash-checked dependencies, then install the wheel without resolving another dependency set.

```sh
(cd "$infersplice_bundle" && sha256sum --check SHA256SUMS)
infersplice_install="$HOME/.local/share/infersplice/venv"
uv venv --python 3.12 "$infersplice_install"
uv pip install --python "$infersplice_install/bin/python" --require-hashes \
  -r "$infersplice_bundle/requirements.lock.txt"
uv pip install --python "$infersplice_install/bin/python" --no-deps \
  "$infersplice_bundle"/*.whl
infersplice_bin="$infersplice_install/bin/infersplice"
infersplice_python="$infersplice_install/bin/python"
"$infersplice_bin" --help
```

Package installation needs access to the locked artifacts. The first MCP check below uses no model provider or credentials and can run offline once the environment is installed.

Create a private configuration outside the checkout. This command creates a new file and refuses to overwrite an existing one.

```sh
infersplice_config_dir="${XDG_CONFIG_HOME:-$HOME/.config}/infersplice"
infersplice_config="$infersplice_config_dir/config.yaml"
mkdir -p "$infersplice_config_dir"
chmod 700 "$infersplice_config_dir"
(
  set -C
  umask 077
  cat > "$infersplice_config" <<'YAML'
timeout_profile: development
workspaces: []
allow_write: false
providers: {}
endpoints: {}
models: {}
agents: {}
YAML
)
```

Check the installed server through its actual MCP stdio interface. The temporary telemetry directory is removed when this check finishes. Expected output is the installed version followed by `health_check passed` and `0 configured models`.

```sh
"$infersplice_python" - "$infersplice_bin" "$infersplice_config" <<'PY'
import asyncio
import json
import os
import sys
import tempfile
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

async def main():
    with tempfile.TemporaryDirectory(prefix="infersplice-first-check-") as state:
        params = StdioServerParameters(
            command=sys.argv[1],
            args=["--config", sys.argv[2]],
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "HOME": os.environ["HOME"],
                "XDG_STATE_HOME": state,
                "LANG": "C.UTF-8",
            },
        )
        async with asyncio.timeout(20), stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                info = await session.initialize()
                tools = {tool.name for tool in (await session.list_tools()).tools}
                assert {"health_check", "delegate_blocking", "wait_job"} <= tools
                result = await session.call_tool("health_check", {})
                health = json.loads(result.content[0].text)
                assert not result.isError and health["ok"] and health["models"] == 0
                print(f"InferSplice {info.serverInfo.version}: health_check passed; 0 configured models")

asyncio.run(main())
PY
```

Register the executable with Codex after checking `codex mcp list`. Choose a new server name if `infersplice` is already registered.

```sh
codex mcp add infersplice -- "$infersplice_bin" --config "$infersplice_config"
codex mcp get infersplice
```

In the resulting `[mcp_servers.infersplice]` section of your Codex configuration, set `tool_timeout_sec = 900`. Keep the absolute executable and configuration paths generated above. A complete section has this form.

```toml
[mcp_servers.infersplice]
command = "/absolute/path/to/bin/infersplice"
args = ["--config", "/absolute/path/to/infersplice/config.yaml"]
startup_timeout_sec = 10
tool_timeout_sec = 900
```

Start a new Codex session, confirm the server with `/mcp`, then ask it to call `infersplice.health_check` once. The request to Codex uses its configured model and authentication. InferSplice's health check inspects local configuration. CLI registration, configuration keys and `/mcp` are documented in the [official Codex MCP guide](https://developers.openai.com/codex/mcp/).

Before enabling a coding agent, install Bubblewrap using your Linux distribution's package manager and verify that the host permits its namespace isolation. Keep `allow_write: false` for the first task. Add explicit canonical workspace directories and enable only the selected, reviewed runtime. An installed agent appears in discovery before it is authorized to run.

Use the [sample configuration](../examples/infersplice.yaml) to add a model route. Local API routes require a loopback address. External routes require verified HTTPS and explicit caller consent. Store credential environment-variable references in private configuration and supply the values through the MCP server's environment. Authenticated ACP agents require a dedicated client profile, a pinned executable and a reviewed service-host allowlist. Follow the [ACP integration and job semantics](rutherford.md) for official sign-in, capabilities, write permission and continuation.
