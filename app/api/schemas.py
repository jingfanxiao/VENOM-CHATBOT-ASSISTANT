"""Request and response bodies of the assistant API."""

from typing import Any

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=4000)
    conversation_id: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{8,64}$")


class ChatResult(BaseModel):
    """Payload of the final SSE event ``done``."""

    conversation_id: str
    answer: str
    status: str  # answered | partial | unanswerable | fixed | blocked | error | escalation_offered
    route: str  # node that produced the answer
    sources: list[str] = []
    flags: list[str] = []
    escalation: dict[str, Any] | None = None  # reason, status (offered / created...), ticket ref
    timings_ms: dict[str, int] = {}


class EscalationReply(BaseModel):
    conversation_id: str = Field(..., pattern=r"^[A-Za-z0-9_-]{8,64}$")
    offer_id: str = Field(..., pattern=r"^[a-f0-9]{32}$")  # answers this offer, not a later one
    confirm: bool


class Message(BaseModel):
    role: str
    content: str
    author: str | None = None  # "back-office" for a reply written back from the workbench (P8)
    ticket: str | None = None


class BoReply(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    kb: bool = False  # propose this reply for the knowledge base (reviewed before use, P9)


class KbApproval(BaseModel):
    """The reviewer's general wording: no customer, contract or date of the individual case."""

    question: str = Field(..., min_length=5, max_length=500)
    answer: str = Field(..., min_length=5, max_length=4000)


class Reopen(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)


class ConversationHistory(BaseModel):
    conversation_id: str
    messages: list[Message]
    meta: dict[str, Any] = {}
