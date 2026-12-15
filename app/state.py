"""Conversation state and the structured outputs shared between graph nodes."""

from dataclasses import dataclass
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field

MAX_HISTORY_MESSAGES = 20  # 10 turns kept in the checkpoint

Intent = Literal["docs", "data", "acces", "action", "out_of_scope", "smalltalk"]


class RouteResult(BaseModel):
    """What the router extracts from one seller message (small model, JSON)."""

    reason: str = ""  # one short sentence, written before the labels
    intent: Intent = "docs"
    confidence: float = Field(0.0, ge=0.0, le=1.0)
    supplier: str | None = None  # supplier the question is about, if any
    asks_compensation: bool = False  # commission amount, pay scale (not pay mechanics)
    mentions_other_seller: bool = False  # asks about another named seller's data
    wants_human: bool = False  # explicitly asks for a person / the back-office
    dissatisfied: bool = False  # complains about the previous answer
    compliance_risk: bool = False  # dispute, complaint, legal threat, vulnerable customer


def keep_recent(old: list[dict[str, str]] | None, new: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Reducer for ``messages``: append the new turn, keep the last MAX_HISTORY_MESSAGES."""
    return ((old or []) + (new or []))[-MAX_HISTORY_MESSAGES:]


class ChatState(TypedDict, total=False):
    # Persisted across turns (checkpointed per conversation)
    messages: Annotated[list[dict[str, str]], keep_recent]
    last_standalone_query: str | None
    user: dict[str, Any]  # {"login": ..., "role": "salesman" | "manager" | "call"}

    # Per turn: reset by input_guard at the start of every turn
    query: str
    guard: dict[str, Any]
    standalone_query: str
    is_followup: bool
    route: dict[str, Any]
    decision: dict[str, Any]
    answer: str
    answer_status: str  # answered | partial | unanswerable | fixed | blocked | escalation...
    evidence: list[dict[str, Any]]
    retrieved_docs: list[dict[str, Any]]
    output_flags: list[str]
    data_query: dict[str, Any]  # data skill: parameters extracted by the model
    crm_total: int | None  # data skill: total returned by the CRM (audit of the reply)
    access_status: str  # access skill: actif | suspendu | desaccredite | non_accredite
    escalation: dict[str, Any]  # hand-over offer of this turn: reason, status, ticket ref (P7)


PER_TURN_RESET: dict[str, Any] = {
    "guard": {},
    "standalone_query": "",
    "is_followup": False,
    "route": {},
    "decision": {},
    "answer": "",
    "answer_status": "",
    "evidence": [],
    "retrieved_docs": [],
    "output_flags": [],
    "data_query": {},
    "crm_total": None,
    "access_status": "",
    "escalation": {},
}


@dataclass(frozen=True)
class ChatContext:
    """Per-run dependencies, passed to graph.invoke(context=...) and never checkpointed.

    Credentials go here, not in ChatState or the run config: LangGraph copies config
    values into the checkpoint metadata, which tests/test_p4_crm.py checks.
    """

    crm_token: str | None = None
