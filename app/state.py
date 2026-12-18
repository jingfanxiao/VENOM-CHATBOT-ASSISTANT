"""Conversation state shared between graph nodes."""

from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

# Kept in the checkpoint: the agent reads the last 20 (app/nodes/agent.py), the back-office
# workbench and the ticket summary read the whole window.
MAX_HISTORY_MESSAGES = 60


def keep_recent(old: list[dict[str, str]] | None, new: list[dict[str, str]] | None) -> list[dict[str, str]]:
    """Reducer for ``messages``: append the new turn, keep the last MAX_HISTORY_MESSAGES."""
    return ((old or []) + (new or []))[-MAX_HISTORY_MESSAGES:]


class ChatState(TypedDict, total=False):
    # Persisted across turns (checkpointed per conversation)
    messages: Annotated[list[dict[str, str]], keep_recent]
    user: dict[str, Any]  # {"login": ..., "role": "salesman" | "manager" | "call"}
    # CRM results of earlier turns (A1, S1...): the history keeps only the replies, so without them
    # the next turn cannot see what an earlier reply was based on (and took it for an invention).
    crm_memory: dict[str, str]

    # Per turn: reset by input_guard at the start of every turn
    query: str
    guard: dict[str, Any]  # blocked, reason, constraints, forced_handover
    answer: str
    answer_status: str  # answered | partial | clarify | unanswerable | other | blocked | error | escalation_*
    evidence: list[dict[str, Any]]  # verified quotes: {"doc": index in retrieved_docs (1-based), "quote"}
    retrieved_docs: list[dict[str, Any]]  # passages the agent read this turn (K1..Kn)
    tool_calls: list[dict[str, Any]]  # tool, arguments, error: audit of the turn
    handover: dict[str, Any] | None  # the agent's proposal: reason, question
    agent_flags: list[str]  # corrections asked by the grounding check, degraded answer
    output_flags: list[str]
    escalation: dict[str, Any]  # hand-over offer of this turn: reason, status, ticket ref (P7)


PER_TURN_RESET: dict[str, Any] = {
    "guard": {},
    "answer": "",
    "answer_status": "",
    "evidence": [],
    "retrieved_docs": [],
    "tool_calls": [],
    "handover": None,
    "agent_flags": [],
    "output_flags": [],
    "escalation": {},
}


@dataclass(frozen=True)
class ChatContext:
    """Per-run dependencies, passed to graph.invoke(context=...) and never checkpointed.

    Credentials go here, not in ChatState or the run config: LangGraph copies config
    values into the checkpoint metadata, which tests/test_p4_crm.py checks.
    """

    crm_token: str | None = None
    seller_email: str | None = None  # saved on a ticket for offline delivery of the reply (P8)
