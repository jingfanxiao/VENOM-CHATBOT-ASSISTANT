"""Contextualization node: rewrites follow-up queries into standalone questions."""

import json
import logging
from pathlib import Path
from typing import Any

from mistralai.client import Mistral
from pydantic import BaseModel, Field

from app.config import get_settings
from app.llm import message_text

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "rewrite.txt"
_mistral_client: Mistral | None = None


class RewriteResult(BaseModel):
    """Structured output for query contextualization."""

    standalone_query: str = Field(..., min_length=1)
    is_followup: bool = False


def _get_client() -> Mistral:
    global _mistral_client
    if _mistral_client is None:
        _mistral_client = Mistral(api_key=get_settings().mistral_api_key)
    return _mistral_client


def _get_small_model() -> str:
    return get_settings().mistral_model_fast


def contextualize_query(
    query: str,
    history: list[dict[str, str]] | None = None,
    last_standalone_query: str | None = None,
    client: Mistral | None = None,
) -> RewriteResult:
    """Rewrite a follow-up query using recent history, or keep it unchanged on topic switch."""
    if not history and not last_standalone_query:
        return RewriteResult(standalone_query=query.strip(), is_followup=False)

    system_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    recent_history = (history or [])[-6:]

    history_lines = []
    if last_standalone_query:
        history_lines.append(f"[Previous standalone query]: {last_standalone_query}")
    for msg in recent_history:
        role = msg.get("role", "user")
        content = msg.get("content", "")
        history_lines.append(f"{role}: {content}")

    user_content = (
        "Conversation history:\n"
        + "\n".join(history_lines)
        + f"\n\nLatest user message:\n{query}"
    )

    api_client = client or _get_client()
    response = api_client.chat.complete(
        model=_get_small_model(),
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        temperature=0.0,
        response_format={"type": "json_object"},
    )
    raw = message_text(response.choices[0].message).strip()

    try:
        parsed = json.loads(raw)
        return RewriteResult.model_validate(parsed)
    except Exception:
        return RewriteResult(standalone_query=query.strip(), is_followup=False)


def rewrite_node(state: dict[str, Any]) -> dict[str, Any]:
    """LangGraph node wrapper for query contextualization."""
    try:
        result = contextualize_query(
            query=state["query"],
            history=state.get("messages", []),
            last_standalone_query=state.get("last_standalone_query"),
        )
    except Exception as exc:  # noqa: BLE001 - provider down: use the message as typed
        logger.warning("contextualize unavailable: %s", str(exc)[:200])
        result = RewriteResult(standalone_query=state["query"], is_followup=False)
    return {
        "standalone_query": result.standalone_query,
        "is_followup": result.is_followup,
    }
