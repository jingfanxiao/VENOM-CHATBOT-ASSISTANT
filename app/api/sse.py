"""Server-Sent Events: one ``event:`` line and one JSON ``data:`` line per event."""

import json
from typing import Any


def sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def chunks(text: str, words: int = 4) -> list[str]:
    """Split a finished answer into small pieces, keeping spaces and line breaks."""
    parts = text.split(" ")
    return [" ".join(parts[i : i + words]) + (" " if i + words < len(parts) else "")
            for i in range(0, len(parts), words)]
