"""A failed ACP turn keeps the agent's own error message and recognises an exhausted subscription."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from acp import RequestError

from rutherford.acp.descriptors import AgentDescriptor
from rutherford.acp.permission import PermissionPolicy
from rutherford.acp.session import ACPSession
from rutherford.domain.enums import SafetyMode
from rutherford.domain.error_codes import ErrorCode

USAGE_LIMIT = {
    "message": "You've hit your usage limit. Visit the usage page or try again at 12:38 PM.",
    "codexErrorInfo": "usageLimitExceeded",
}


def failing_session(error: Exception) -> ACPSession:
    session = ACPSession(
        AgentDescriptor("fixture", "Fixture", ("unused-test-command",)),
        policy=PermissionPolicy(SafetyMode.READ_ONLY),
        cwd="/synthetic",
    )
    session._session_id = "synthetic-session"
    session._conn = SimpleNamespace(prompt=AsyncMock(side_effect=error))
    return session


async def test_usage_limit_in_error_data_is_rate_limited_with_detail():
    result = await failing_session(RequestError(-32603, "Internal error", USAGE_LIMIT)).prompt("hi", timeout_s=5)
    assert not result.ok and result.error is not None
    assert result.error.code == ErrorCode.RATE_LIMITED
    assert "usage limit" in result.error.message and "Internal error" in result.error.message


@pytest.mark.parametrize(
    ("data", "detail"),
    [(None, None), ({"message": "boom\n  again"}, "(boom again)"), ({"message": "x" * 1000}, "x" * 300 + ")")],
)
async def test_other_turn_errors_keep_bounded_detail(data, detail):
    result = await failing_session(RequestError(-32603, "Internal error", data)).prompt("hi", timeout_s=5)
    assert result.error is not None and result.error.code == ErrorCode.ACP_TURN_ERROR
    if detail is None:
        assert result.error.message.endswith("failed: Internal error")
    else:
        assert result.error.message.endswith(detail) and "x" * 301 not in result.error.message
