"""Ticket summary: the back-office reads three sentences instead of the whole chat."""

import json
import logging
from pathlib import Path
from typing import Any

from mistralai.client import Mistral
from pydantic import BaseModel, Field

from app.config import get_settings
from app.escalation.redact import redact
from app.llm import message_text

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "ticket_summary.txt"


class TicketSummary(BaseModel):
    question: str = Field(..., min_length=1)
    summary: str = Field(..., min_length=1)


def summarize(messages: list[dict[str, str]], fallback_question: str, client: Any = None) -> TicketSummary:
    """Summarize the last turns. Never blocks the ticket: on any failure, the plain question."""
    transcript = "\n".join(f"{m.get('role')}: {m.get('content', '')}" for m in messages[-8:])
    try:
        response = (client or Mistral(api_key=get_settings().mistral_api_key)).chat.complete(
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
