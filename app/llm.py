"""Helpers for Mistral chat responses."""

from typing import Any

from pydantic import BaseModel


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


def strict_json_format(model: type[BaseModel], name: str) -> dict[str, Any]:
    """Mistral response_format that constrains decoding to the pydantic model.

    Every field is required and no extra field is allowed, so enums (e.g. intent) can
    only take their listed values: invalid labels are impossible, not just detected.
    """
    schema = model.model_json_schema()
    schema["required"] = list(schema["properties"])
    schema["additionalProperties"] = False
    for prop in schema["properties"].values():
        prop.pop("default", None)
    return {"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}}
