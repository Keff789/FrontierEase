"""Read final agent text from the native CLI event contracts."""

from collections.abc import Mapping, Sequence


def final_text(events: Sequence[Mapping[str, object]], backend: str) -> str:
    """Extract assistant text while keeping tool and diagnostic payloads private."""
    chunks: list[str] = []
    previous = ""
    if backend not in {"codex", "opencode"}:
        raise ValueError("missing_agent_output")
    for event in events:
        kind = event.get("type")
        if backend == "opencode" and kind == "step_start":
            previous = "".join(chunks).strip() or previous
            chunks.clear()
        if backend == "codex" and kind == "item.completed":
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    previous = text.strip()
        if backend == "opencode" and kind == "text":
            part = event.get("part")
            if isinstance(part, dict) and isinstance(part.get("text"), str):
                chunks.append(part["text"])
    result = "".join(chunks).strip() or previous
    if not result:
        raise ValueError("missing_agent_output")
    return result
