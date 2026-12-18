"""Hand-over to the back-office.

    agent ─► escalation_check ─► output_guard ─┬─► END                    (no offer)
                                                └─► escalation_offer        interrupt(): waits for the seller
                                                          ├─► create_ticket       confirmed
                                                          └─► escalation_declined  declined

An offer comes from code (compliance and write orders found in the message: always) or from
the agent (required "handover" field of its answer), filtered by the role and policy in escalation_check. It is
always confirmed by the seller: no ticket without a yes. escalation_offer only calls
interrupt(): LangGraph runs a node again from the start on resume, so it has no side effect.
"""

import logging
import uuid
from typing import Any

from langgraph.config import get_config
from langgraph.runtime import Runtime
from langgraph.types import interrupt

from app.escalation import store as store_module
from app.escalation import summary as summary_module
from app.escalation.redact import redact
from app.escalation.store import NewTicket
from app.nodes.guard import claims_transfer
from app.policy import escalation_reason, fixed_reply
from app.state import ChatContext

logger = logging.getLogger(__name__)


def escalation_check_node(state: dict[str, Any]) -> dict[str, Any]:
    role = (state.get("user") or {}).get("role", "salesman")
    proposal = state.get("handover") or {}
    forced = (state.get("guard") or {}).get("forced_handover")
    proposed = proposal.get("reason")
    if not proposed and claims_transfer(state.get("answer") or ""):
        proposed = "wants_human"  # the reply says it passes the request on: offer it for real
    reason = escalation_reason(forced, proposed, role)
    if reason is None:
        return {}
    previous = [m["content"] for m in state.get("messages") or [] if m.get("role") == "assistant"]
    docs = state.get("retrieved_docs") or []
    return {"escalation": {
        "offer_id": uuid.uuid4().hex,
        "reason": reason,
        "text": fixed_reply(f"escalation_offer_{reason}"),
        "status": "offered",
        "question": proposal.get("question") or state.get("query", ""),
        "seller_message": state.get("query", ""),  # as written; the BO reads it next to the AI's version
        # what the assistant already told the seller (the answer they found unhelpful)
        "ai_attempt": previous[-1] if reason == "dissatisfied" and previous else None,
        "sources": list(dict.fromkeys(d["source_file"].split("/")[-1] for d in docs))[:3],
    }}


def after_output_guard(state: dict[str, Any]) -> str:
    return "escalation_offer" if (state.get("escalation") or {}).get("status") == "offered" else "__end__"


def escalation_offer_node(state: dict[str, Any]) -> dict[str, Any]:
    offer = state["escalation"]
    reply = interrupt({"offer_id": offer["offer_id"], "reason": offer["reason"], "text": offer["text"]})
    reply = reply if isinstance(reply, dict) else {}
    if reply.get("confirm"):
        status = "confirmed"
    else:
        status = "dropped" if reply.get("silent") else "declined"
    return {"escalation": {**offer, "status": status}}


def after_offer(state: dict[str, Any]) -> str:
    return "create_ticket" if state["escalation"]["status"] == "confirmed" else "escalation_declined"


def escalation_declined_node(state: dict[str, Any]) -> dict[str, Any]:
    if state["escalation"]["status"] == "dropped":  # the seller moved on to a new question
        return {}
    answer = fixed_reply("escalation_declined")
    return {"answer": answer, "answer_status": "escalation_declined",
            "messages": [{"role": "assistant", "content": answer}]}


def create_ticket_node(state: dict[str, Any], runtime: Runtime[ChatContext]) -> dict[str, Any]:
    offer = state["escalation"]
    user = state.get("user") or {}
    conversation_id = get_config()["configurable"]["thread_id"]
    summary = summary_module.summarize(state.get("messages") or [], offer["question"])
    try:
        ticket = store_module.get_ticket_store().create(NewTicket(
            idempotency_key=f"{conversation_id}:{offer['offer_id']}",
            conversation_id=conversation_id,
            user_login=user.get("login", ""),
            role=user.get("role", ""),
            reason=offer["reason"],
            seller_message=redact(offer.get("seller_message") or ""),
            question=summary.question,
            ai_summary=summary.summary,
            ai_attempt=offer.get("ai_attempt"),
            sources=tuple(offer.get("sources") or ()),
            seller_email=runtime.context.seller_email if runtime.context else None,
        ))
    except Exception:  # the seller gets a clear message, the error is logged
        logger.exception("ticket creation failed (conversation %s)", conversation_id)
        answer = fixed_reply("escalation_failed")
        return {"answer": answer, "answer_status": "escalation_failed",
                "escalation": {**offer, "status": "failed"},
                "messages": [{"role": "assistant", "content": answer}]}
    answer = fixed_reply("escalation_created", ref=ticket["ref"])
    return {"answer": answer, "answer_status": "escalation_created",
            "escalation": {**offer, "status": "created", "ref": ticket["ref"]},
            "messages": [{"role": "assistant", "content": answer}]}
