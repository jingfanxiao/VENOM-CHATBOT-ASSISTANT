"""Helpers for Mistral chat responses."""

from typing import Any


def message_text(message: Any) -> str:
    """Return the final text of a chat message.

    Reasoning models (e.g. recent mistral-large) return ``content`` as a list of
    chunks: thinking chunks followed by text chunks. Only text chunks are kept.
    """
    content = getattr(message, "content", message)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for chunk in content:
        chunk_type = getattr(chunk, "type", None) or (chunk.get("type") if isinstance(chunk, dict) else None)
        if chunk_type == "text":
            text = getattr(chunk, "text", None)
            if text is None and isinstance(chunk, dict):
                text = chunk.get("text")
            parts.append(text or "")
    return "".join(parts)
