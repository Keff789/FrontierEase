"""Observation masking for pi workers: `-e` wiring, config bounds, packaged extension, masking rule.

The masking rule itself lives in `frontierease/resources/pi_mask.ts` and is exercised by running that file
with Node's `--experimental-strip-types` on synthetic message lists; the tests skip when no suitable Node is
available.
"""

from __future__ import annotations

import json
import os
import pwd
import shutil
import subprocess
from importlib import resources
from pathlib import Path
from typing import Any

import pytest

from frontierease.config import AppConfig
from frontierease.pi_backend import pi_arguments

PI_NODE_RELATIVE = ".local/state/infersplice/product-review/frontierease/pi/node-v22.24.0-linux-x64/bin/node"


def pi_node_candidates() -> list[str]:
    # The documented per-user pi Node: the home directory, the account home, or the user directory the
    # workspace checkout lives under (a sandbox may relocate HOME without the pi installation).
    homes = [Path.home(), *Path.cwd().parents]
    try:
        homes.append(Path(pwd.getpwuid(os.getuid()).pw_dir))
    except KeyError:
        pass
    candidates = [str(home / PI_NODE_RELATIVE) for home in homes]
    candidates.append(shutil.which("node") or "")
    return candidates
LONG = "x" * 1000


def extension_path() -> Path:
    return Path(str(resources.files("frontierease") / "resources" / "pi_mask.ts"))


def agent_config(agent: dict[str, Any]) -> dict[str, Any]:
    return {
        "providers": {"local": {"protocol": "openai-compatible"}},
        "endpoints": {"loopback": {"provider": "local", "base_url": "http://127.0.0.1:8000/v1"}},
        "models": {"m": {"name": "m", "provider": "local", "endpoint": "loopback"}},
        "agents": {"worker": {"locality": "local", "models": ["m"], **agent}},
    }


def pi_agent(**extra: Any) -> dict[str, Any]:
    return agent_config({"backend": "pi", "executable": "/usr/bin/node", "pi_package": "/opt/pi", **extra})


def tool_result(name: str = "bash", text: str = LONG, **extra: Any) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "toolResult", "toolCallId": "c1", "toolName": name,
        "content": [{"type": "text", "text": text}], "isError": False,
    }
    message.update(extra)
    return message


def note(name: str, chars: int) -> str:
    return f"[earlier {name} output omitted ({chars} chars); run the tool again if you need it]"


# --- pi_arguments ----------------------------------------------------------------------------------------------------


def test_arguments_load_only_an_explicit_mask_extension_path() -> None:
    plain = pi_arguments("m", write=True, thinking=None)
    assert "-e" not in plain
    assert "--no-extensions" in plain
    masked = pi_arguments("m", write=True, thinking=None, mask_extension=Path("/run/pi/pi_mask.ts"))
    assert masked[-2:] == ["-e", "/run/pi/pi_mask.ts"]
    assert "--no-extensions" in masked  # explicit -e paths still load; discovery stays off


def test_arguments_put_the_extension_path_last() -> None:
    argv = pi_arguments("m", write=False, thinking="low", mask_extension=Path("/x/pi_mask.ts"))
    assert argv[-4:] == ["--thinking", "low", "-e", "/x/pi_mask.ts"]


# --- configuration ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("keep", [None, 4, 100, 200])
def test_mask_keep_accepts_the_range_or_none(keep: int | None) -> None:
    config = AppConfig.model_validate(pi_agent(pi_mask_tool_results=keep))
    assert config.agents["worker"].pi_mask_tool_results == keep


@pytest.mark.parametrize("keep", [0, 1, 3, 201, 1000, -4])
def test_mask_keep_rejects_values_outside_4_to_200(keep: int) -> None:
    with pytest.raises(ValueError):
        AppConfig.model_validate(pi_agent(pi_mask_tool_results=keep))


def test_mask_keep_requires_the_pi_backend() -> None:
    with pytest.raises(ValueError):
        AppConfig.model_validate(agent_config({"backend": "opencode", "pi_mask_tool_results": 10}))


# --- packaged extension ----------------------------------------------------------------------------------------------


def test_packaged_extension_exists_and_is_non_empty() -> None:
    source = extension_path().read_text(encoding="utf-8")
    assert source.strip()
    assert "export function maskMessages" in source
    assert "export default function" in source
    assert "FRONTIEREASE_PI_MASK_KEEP" in source
    assert "import " not in source  # self-contained: nothing beyond what pi provides


# --- masking rule via Node -------------------------------------------------------------------------------------------

_DRIVER_MASK = """
import { maskMessages } from "@MASK@";
const messages = JSON.parse(process.argv[2]);
const changed = maskMessages(messages, Number(process.argv[3]));
console.log(JSON.stringify({ changed, messages }));
"""

_DRIVER_HANDLER = """
import extension from "@MASK@";
const messages = JSON.parse(process.argv[2]);
let handler: any = null;
(extension as any)({ on: (_name: string, h: any) => { handler = h; } });
const result = await handler({ messages });
console.log(JSON.stringify({ result: result === undefined ? null : result, messages }));
"""


def _strip_typed_node(tmp_path: Path) -> str:
    probe = tmp_path / "probe.ts"
    probe.write_text("const x: number = 1;\nconsole.log(JSON.stringify({ ok: x }));\n", encoding="utf-8")
    for candidate in pi_node_candidates():
        if not candidate or not Path(candidate).is_file():
            continue
        try:
            done = subprocess.run(
                [candidate, "--experimental-strip-types", str(probe)],
                capture_output=True, text=True, timeout=60, check=False,
            )  # fmt: skip
        except (OSError, subprocess.TimeoutExpired):
            continue
        if done.returncode == 0 and done.stdout.strip() == '{"ok":1}':
            return candidate
    pytest.skip("no Node.js binary with --experimental-strip-types")


@pytest.fixture()
def node(tmp_path: Path) -> str:
    return _strip_typed_node(tmp_path)


def run_node(node: str, tmp_path: Path, mode: str, messages: list[dict[str, Any]], keep: str | None) -> dict[str, Any]:
    driver = tmp_path / f"driver_{mode}.ts"
    template = _DRIVER_MASK if mode == "mask" else _DRIVER_HANDLER
    driver.write_text(template.replace("@MASK@", extension_path().as_uri()), encoding="utf-8")
    env = dict(os.environ)
    if keep is None:
        env.pop("FRONTIEREASE_PI_MASK_KEEP", None)
    else:
        env["FRONTIEREASE_PI_MASK_KEEP"] = keep
    argv = [node, "--experimental-strip-types", str(driver)]
    argv += [json.dumps(messages)] if mode == "handler" else [json.dumps(messages), keep or "4"]
    done = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(
    ("total", "masked"),
    [
        (0, 0), (4, 0), (7, 0),  # nothing beyond the reserved window, or less than a full block past it
        (8, 4), (9, 4), (12, 8), (13, 8),  # the boundary moves only every `keep` results
    ],
)
def test_boundary_moves_in_blocks_of_keep(node: str, tmp_path: Path, total: int, masked: int) -> None:
    messages = [tool_result() for _ in range(total)]
    out = run_node(node, tmp_path, "mask", messages, "4")
    assert out["changed"] is (masked > 0)
    for index, message in enumerate(out["messages"]):
        text = message["content"][0]["text"]
        if index < masked:
            assert text == note("bash", 1000)
            assert message["role"] == "toolResult" and message["toolName"] == "bash"
        else:
            assert text == LONG


def test_short_results_are_untouched(node: str, tmp_path: Path) -> None:
    messages = [tool_result(text="short"), tool_result(), tool_result(text="y" * 800), tool_result(),
                *[tool_result() for _ in range(5)]]  # only the long ones in the first block get masked
    out = run_node(node, tmp_path, "mask", messages, "4")
    assert out["changed"] is True
    texts = [message["content"][0]["text"] for message in out["messages"]]
    assert texts[0] == "short"
    assert texts[1] == note("bash", 1000)
    assert texts[2] == "y" * 800  # exactly 800 characters is not "longer than 800"
    assert texts[3] == note("bash", 1000)
    assert all(text == LONG for text in texts[4:])


def test_recent_results_are_untouched_even_when_large(node: str, tmp_path: Path) -> None:
    messages = [tool_result() for _ in range(8)]
    out = run_node(node, tmp_path, "mask", messages, "4")
    assert out["changed"] is True
    assert all(message["content"][0]["text"] == LONG for message in out["messages"][4:])


def test_multiple_text_blocks_count_together(node: str, tmp_path: Path) -> None:
    message = tool_result(text=None)
    message["content"] = [{"type": "text", "text": "a" * 500}, {"type": "text", "text": "b" * 500}]
    messages = [message] + [tool_result() for _ in range(7)]
    out = run_node(node, tmp_path, "mask", messages, "4")
    first = out["messages"][0]["content"]
    assert len(first) == 1  # replaced by exactly one text block
    assert first[0]["text"] == note("bash", 1001)  # 500 + newline + 500


def test_non_tool_result_messages_are_neither_counted_nor_masked(node: str, tmp_path: Path) -> None:
    user = {"role": "user", "content": LONG}
    assistant = {"role": "assistant", "content": [{"type": "text", "text": LONG}], "usage": {}, "stopReason": "stop"}
    messages = [user, assistant] + [tool_result() for _ in range(8)]
    out = run_node(node, tmp_path, "mask", messages, "4")
    assert out["messages"][0] == user and out["messages"][1] == assistant
    assert out["messages"][2]["content"][0]["text"] == note("bash", 1000)


def test_handler_missing_env_leaves_messages_unchanged(node: str, tmp_path: Path) -> None:
    messages = [tool_result() for _ in range(9)]
    out = run_node(node, tmp_path, "handler", messages, None)
    assert out["result"] is None
    assert out["messages"] == messages


@pytest.mark.parametrize("keep", ["", "abc", "3.5", "0", "-4", "4x"])
def test_handler_invalid_env_leaves_messages_unchanged(node: str, tmp_path: Path, keep: str) -> None:
    messages = [tool_result() for _ in range(9)]
    out = run_node(node, tmp_path, "handler", messages, keep)
    assert out["result"] is None
    assert out["messages"] == messages


def test_handler_returns_messages_only_when_something_changed(node: str, tmp_path: Path) -> None:
    unchanged = [tool_result() for _ in range(4)]
    out = run_node(node, tmp_path, "handler", unchanged, "4")
    assert out["result"] is None and out["messages"] == unchanged
    masked = [tool_result(name="read") for _ in range(8)]
    out = run_node(node, tmp_path, "handler", masked, "4")
    assert out["result"] is not None
    assert [m["content"][0]["text"] for m in out["result"]["messages"]] == [note("read", 1000)] * 4 + [LONG] * 4
