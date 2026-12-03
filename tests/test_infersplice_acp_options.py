"""Configured ACP selections require an advertised value and an authoritative echo."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from acp.schema import SessionConfigOptionSelect

from rutherford.acp.descriptors import AgentDescriptor
from rutherford.acp.permission import PermissionPolicy
from rutherford.acp.session import ACPHandshakeError, ACPSession
from rutherford.domain.enums import SafetyMode
from rutherford.domain.error_codes import ErrorCode


def option(identifier="thought_level", current="high", values=("low", "high"), *, grouped=False):
    entries = [{"value": value, "name": value} for value in values]
    if grouped:
        entries = [{"group": "levels", "name": "Levels", "options": entries}]
    return SessionConfigOptionSelect.model_validate(
        {"id": identifier, "name": identifier, "type": "select", "currentValue": current, "options": entries}
    )


def session_with_options(options, response):
    session = ACPSession(
        AgentDescriptor("fixture", "Fixture", ("unused-test-command",)),
        policy=PermissionPolicy(SafetyMode.READ_ONLY),
        cwd="/synthetic",
    )
    session._session_id = "synthetic-session"
    session._config_options = options
    setter = AsyncMock(return_value=SimpleNamespace(config_options=response))
    session._conn = SimpleNamespace(set_config_option=setter)
    return session, setter


@pytest.mark.parametrize("grouped", [False, True])
async def test_explicit_option_accepts_advertised_value_and_updates_observed_state(grouped):
    before = option(grouped=grouped)
    after = option(current="low", grouped=grouped)
    session, setter = session_with_options([before], [after])
    await session.apply_config_options({"thought_level": "low"})
    setter.assert_awaited_once_with(config_id="thought_level", value="low", session_id="synthetic-session")
    assert session._config_options == [after]


@pytest.mark.parametrize(
    "requested,advertised",
    [
        ({"unadvertised": "low"}, [option()]),
        ({"thought_level": "unadvertised"}, [option()]),
        ({"thought_level": "low", "missing": "default"}, [option()]),
        ({"thought_level": "low"}, [option(), option()]),
        ({"thought_level": "low"}, [{"id": "thought_level", "options": [{"value": "low"}]}]),
        ({"thought_level": "low"}, [SimpleNamespace(id="thought_level", type="boolean", options=[])]),
        ({"thought_level": "low\n"}, [option()]),
    ],
)
async def test_unavailable_or_ambiguous_request_sends_no_configuration(requested, advertised):
    session, setter = session_with_options(advertised, [option(current="low")])
    with pytest.raises(ACPHandshakeError) as failure:
        await session.apply_config_options(requested)
    assert failure.value.code is ErrorCode.CONTRACT_MISMATCH
    setter.assert_not_awaited()


@pytest.mark.parametrize("response", [None, [], [option()], [option(current="low"), option(current="low")]])
async def test_unconfirmed_response_fails_without_exposing_agent_details(response):
    session, _ = session_with_options([option()], response)
    with pytest.raises(ACPHandshakeError, match="Requested ACP configuration could not be verified"):
        await session.apply_config_options({"thought_level": "low"})


async def test_generic_options_cannot_override_the_model_identity_channel():
    advertised = option("selector", "base", ("base", "different"))
    advertised.category = "model"
    session, setter = session_with_options([advertised], [advertised])
    with pytest.raises(ACPHandshakeError):
        await session.apply_config_options({"selector": "different"})
    setter.assert_not_awaited()


async def test_later_option_must_preserve_previous_confirmed_selection():
    level = option()
    mode = option("mode", "default", ("default", "plan"))
    session, setter = session_with_options([level, mode], None)
    setter.side_effect = [
        SimpleNamespace(config_options=[option(current="low"), mode]),
        SimpleNamespace(config_options=[level, option("mode", "plan", ("default", "plan"))]),
    ]
    with pytest.raises(ACPHandshakeError):
        await session.apply_config_options({"thought_level": "low", "mode": "plan"})
    assert setter.await_count == 2


async def test_transport_failure_redacts_private_agent_error_and_cancellation_propagates():
    session, setter = session_with_options([option()], None)
    setter.side_effect = RuntimeError("synthetic-private-diagnostic")
    with pytest.raises(ACPHandshakeError) as failure:
        await session.apply_config_options({"thought_level": "low"})
    assert "synthetic-private-diagnostic" not in str(failure.value)
    setter.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await session.apply_config_options({"thought_level": "low"})


async def test_configuration_transport_timeout_is_bounded():
    session, setter = session_with_options([option()], None)
    session._handshake_timeout = 0.01

    async def stalled(**_kwargs):
        await asyncio.Event().wait()

    setter.side_effect = stalled
    async with asyncio.timeout(1):
        with pytest.raises(ACPHandshakeError):
            await session.apply_config_options({"thought_level": "low"})


async def test_real_acp_wire_confirms_configuration_before_prompt(tmp_path):
    raw_agent = Path(__file__).resolve().parents[1] / "third-party/rutherford/tests/raw_acp_agent.py"
    before = option().model_dump(by_alias=True)
    after = option(current="low").model_dump(by_alias=True)
    script = tmp_path / "agent-script.json"
    calls = tmp_path / "calls.jsonl"
    script.write_text(
        json.dumps(
            {
                "results": {
                    "session/new": {"sessionId": "raw-session-1", "configOptions": [before]},
                    "session/set_config_option": {"configOptions": [after]},
                }
            }
        )
    )
    descriptor = AgentDescriptor("fixture", "Fixture", (sys.executable, str(raw_agent), str(script), str(calls)))
    session = ACPSession(descriptor, policy=PermissionPolicy(SafetyMode.READ_ONLY), cwd=str(tmp_path))
    try:
        await session.open()
        await session.apply_config_options({"thought_level": "low"})
        result = await session.prompt("Synthetic configured turn", timeout_s=10)
        assert result.ok and result.text == "raw-ok"
    finally:
        await session.close()
        closed = asyncio.Event()
        session.when_closed(closed.set)
        await asyncio.wait_for(closed.wait(), 10)
    recorded = [json.loads(line) for line in calls.read_text().splitlines()]
    methods = [row["method"] for row in recorded]
    assert methods.index("session/set_config_option") < methods.index("session/prompt")
    selected = next(row["params"] for row in recorded if row["method"] == "session/set_config_option")
    assert selected == {"sessionId": "raw-session-1", "configId": "thought_level", "value": "low"}
