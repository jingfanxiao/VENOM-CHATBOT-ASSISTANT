"""Ticket summary: the back-office reads three sentences instead of the whole chat."""

import json
import logging
import re
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from app.config import get_settings
from app.escalation.redact import redact
from app.llm import message_text, mistral_client

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "ticket_summary.txt"


class TicketSummary(BaseModel):
    question: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)


MAX_CONTEXT_MESSAGES = 40
TICKET_MESSAGE = re.compile(r"\(ticket (VN-\d+)\)")


def context_window(messages: list[dict[str, str]], ref: str | None = None,
                   max_messages: int = MAX_CONTEXT_MESSAGES) -> list[dict[str, str]]:
    """The part of the conversation a ticket is about: from the previous ticket to this one.

    With ``ref``, the window ends at the message announcing that ticket (later turns are
    other questions) and starts after the message of the ticket before it, if any.
    Without ``ref`` (summary written before the ticket exists), it ends at the last message.
    Capped at ``max_messages``: the question may be several turns back (VN-1004: the
    problem was stated at turn 2 of 7), so the window is not a fixed number of turns.
    """
    end = len(messages)
    if ref:
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "assistant" and f"ticket {ref})" in messages[i].get("content", ""):
                end = i + 1
                break
    start = 0
    for i in range(end - 2, -1, -1):
        found = TICKET_MESSAGE.search(messages[i].get("content", "")) if messages[i].get("role") == "assistant" else None
        if found and found.group(1) != ref:
            start = i + 1
            break
    return messages[max(start, end - max_messages):end]


def summarize(messages: list[dict[str, str]], fallback_question: str, client: Any = None) -> TicketSummary:
    """Summarize the turns before the hand-over. Never blocks the ticket: on failure, the plain question."""
    transcript = "\n".join(f"{m.get('role')}: {m.get('content', '')}" for m in context_window(messages))
    try:
        response = (client or mistral_client()).chat.complete(
            model=get_settings().mistral_model_fast,
            messages=[{"role": "system", "content": PROMPT_PATH.read_text(encoding="utf-8")},
                      {"role": "user", "content": f"Conversation :\n{transcript}"}],
            temperature=0.0,
            response_format={"type": "json_object"},
        )
        result = TicketSummary.model_validate(json.loads(message_text(response.choices[0].message)))
    except Exception as exc:  # noqa: BLE001 - provider down or malformed output
        logger.warning("ticket summary failed, using the question: %s", str(exc)[:200])
        result = TicketSummary(question=fallback_question, summary=fallback_question)
    # The prompt asks for no customer data; code makes sure.
    return TicketSummary(question=redact(result.question), summary=redact(result.summary))
