"""Extract complete assistant messages from JSON and streamed response events."""

from __future__ import annotations

import codecs
import json
from typing import Any

from .errors import BackendError


def completion_text(response: dict[str, object]) -> str:
    if response.get("_stream_incomplete") is True:
        raise BackendError("response_truncated")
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


class StreamCompletion:
    """Reduce bounded SSE input to the same completed-message contract as JSON."""

    def __init__(self) -> None:
        self._decoder = codecs.getincrementaldecoder("utf-8")()
        self._buffer = ""
        self._data: list[str] = []
        self._content: list[str] = []
        self._finish_reason: str | None = None
        self._usage: object = None
        self._tool_call = False
        self._done = False

    @property
    def done(self) -> bool:
        return self._done

    def feed(self, chunk: bytes) -> None:
        try:
            self._buffer += self._decoder.decode(chunk)
        except UnicodeError:
            raise BackendError("invalid_response") from None
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._line(line.removesuffix("\r"))

    def _line(self, line: str) -> None:
        if not line:
            if self._data:
                self._event("\n".join(self._data))
                self._data.clear()
            return
        if line.startswith(":"):
            return
        field, separator, value = line.partition(":")
        if field == "data":
            self._data.append(value.removeprefix(" ") if separator else "")

    def _event(self, data: str) -> None:
        if self._done:
            raise BackendError("invalid_response")
        if data == "[DONE]":
            self._done = True
            return
        try:
            event = json.loads(data)
        except (ValueError, UnicodeError):
            raise BackendError("invalid_response") from None
        if not isinstance(event, dict) or event.get("error") is not None:
            raise BackendError("invalid_response")
        if event.get("usage") is not None:
            self._usage = event["usage"]
        choices = event.get("choices")
        if not isinstance(choices, list):
            raise BackendError("invalid_response")
        primary = []
        for choice in choices:
            if not isinstance(choice, dict) or type(choice.get("index")) is not int:
                raise BackendError("invalid_response")
            if choice["index"] == 0:
                primary.append(choice)
        if len(primary) > 1:
            raise BackendError("invalid_response")
        if not primary:
            return
        if self._finish_reason is not None:
            raise BackendError("invalid_response")
        choice = primary[0]
        delta = choice.get("delta", {})
        if not isinstance(delta, dict):
            raise BackendError("invalid_response")
        content = delta.get("content")
        if content is not None:
            if not isinstance(content, str):
                raise BackendError("invalid_response")
            self._content.append(content)
        self._tool_call |= bool(delta.get("tool_calls") or delta.get("function_call"))
        finish_reason = choice.get("finish_reason")
        if finish_reason is not None:
            if not isinstance(finish_reason, str):
                raise BackendError("invalid_response")
            self._finish_reason = finish_reason

    def finish(self) -> dict[str, Any]:
        try:
            self._buffer += self._decoder.decode(b"", final=True)
        except UnicodeError:
            raise BackendError("invalid_response") from None
        if self._buffer:
            self._line(self._buffer.removesuffix("\r"))
            self._buffer = ""
        if self._data:
            self._event("\n".join(self._data))
            self._data.clear()
        message: dict[str, object] = {"content": "".join(self._content)}
        if self._tool_call:
            message["tool_calls"] = [{"id": "streamed"}]
        return {
            "choices": [{"message": message, "finish_reason": self._finish_reason}],
            "usage": self._usage,
            "_stream_incomplete": not self._done or self._finish_reason is None,
        }
