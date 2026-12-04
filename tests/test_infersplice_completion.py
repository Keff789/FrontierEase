import pytest

from infersplice.completion import completion_text
from infersplice.errors import BackendError


def test_completion_preserves_final_text_and_ignores_reasoning():
    message = {"content": " answer \n", "reasoning_content": "private reasoning", "tool_calls": []}
    assert completion_text({"choices": [{"message": message}]}) == " answer \n"
    assert completion_text({"choices": [{"message": message, "finish_reason": "stop"}]}) == " answer \n"


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({}, "invalid_response"),
        ({"choices": {}}, "invalid_response"),
        ({"choices": []}, "invalid_response"),
        ({"choices": [False]}, "invalid_response"),
        ({"choices": [{"message": []}]}, "invalid_response"),
        ({"choices": [{"message": {"reasoning_content": "private"}}]}, "invalid_response"),
        ({"choices": [{"message": {"content": []}}]}, "invalid_response"),
        ({"choices": [{"message": {"content": " \t\n"}}]}, "empty_answer"),
        ({"choices": [{"finish_reason": []}]}, "invalid_response"),
        ({"choices": [{"finish_reason": "length", "message": {"content": "partial"}}]}, "response_truncated"),
        ({"choices": [{"finish_reason": "length", "message": {"reasoning_content": "private"}}]}, "response_truncated"),
        ({"choices": [{"finish_reason": "content_filter"}]}, "response_filtered"),
        ({"choices": [{"finish_reason": "function_call"}]}, "unexpected_tool_call"),
        ({"choices": [{"finish_reason": "tool_calls"}]}, "unexpected_tool_call"),
        ({"choices": [{"message": {"content": "partial", "tool_calls": [{"id": "test"}]}}]}, "unexpected_tool_call"),
        ({"choices": [{"message": {"content": "partial", "function_call": {"name": "test"}}}]}, "unexpected_tool_call"),
    ],
)
def test_incomplete_or_invalid_completion_returns_only_stable_code(response, error):
    with pytest.raises(BackendError) as caught:
        completion_text(response)
    assert str(caught.value) == error


def test_only_first_completion_choice_determines_result():
    final = {"message": {"content": "first choice"}}
    alternative = {"message": {"content": "another answer"}}
    assert completion_text({"choices": [final, alternative]}) == "first choice"
    with pytest.raises(BackendError, match="^response_truncated$"):
        completion_text({"choices": [{**final, "finish_reason": "length"}, alternative]})
