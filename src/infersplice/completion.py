"""Extract a completed assistant message from a non-streaming response."""

from __future__ import annotations

from .errors import BackendError


def completion_text(response: dict[str, object]) -> str:
    choices = response.get("choices")
    if not isinstance(choices, list) or not choices:
        raise BackendError("invalid_response")

    first_choice = choices[0]
    if not isinstance(first_choice, dict):
        raise BackendError("invalid_response")

    if "finish_reason" in first_choice:
        finish_reason = first_choice["finish_reason"]
        if not isinstance(finish_reason, str):
            raise BackendError("invalid_response")
        if finish_reason == "length":
            raise BackendError("response_truncated")
        if finish_reason == "content_filter":
            raise BackendError("response_filtered")
        if finish_reason in {"tool_calls", "function_call"}:
            raise BackendError("unexpected_tool_call")

    message = first_choice.get("message")
    if not isinstance(message, dict):
        raise BackendError("invalid_response")
    if message.get("tool_calls") or message.get("function_call"):
        raise BackendError("unexpected_tool_call")

    content = message.get("content")
    if not isinstance(content, str):
        raise BackendError("invalid_response")
    if not content.strip():
        raise BackendError("empty_answer")
    return content
