"""The conversation graph (LangGraph).

    input_guard ─► contextualize ─► route ─► policy ─┬─► docs_skill ──┐
         │ blocked                                   ├─► data_skill ──┤
         │                                           ├─► acces_skill ─┤
         │                                           ├─► fixed_reply ─┼─► escalation_check
         │                                           └─► escalate ────┘          │
         └────────────────────────────────────────────────────────────► output_guard ─┬─► END
                                                                                      └─► escalation_offer (interrupt)
                                                                                            ├─► create_ticket ─► END
                                                                                            └─► escalation_declined ─► END

LLM calls: contextualize (small, only with history), route (small), docs_skill (medium),
data_skill parameter extraction (small), ticket summary (small, after the seller's yes).
CRM calls: data_skill and acces_skill, GET only. Every other node is deterministic.
"""

from typing import Any

from langgraph.graph import END, START, StateGraph

from app.nodes.answer_acces import acces_skill_node
from app.nodes.answer_data import data_skill_node
from app.nodes.answer_docs import answer_docs_node
from app.nodes.escalation import (
    after_offer,
    after_output_guard,
    create_ticket_node,
    escalate_node,
    escalation_check_node,
    escalation_declined_node,
    escalation_offer_node,
)
from app.nodes.guard import input_guard_node, output_guard_node
from app.nodes.rewrite import rewrite_node
from app.nodes.route import policy_node, route_node
from app.policy import fixed_reply
from app.state import ChatContext, ChatState


def fixed_reply_node(state: dict[str, Any]) -> dict[str, Any]:
    decision = state["decision"]
    return {
        "answer": fixed_reply(decision["reply_key"], **decision.get("reply_values", {})),
        "answer_status": "fixed",
    }


def after_input_guard(state: dict[str, Any]) -> str:
    return "output_guard" if state["guard"].get("blocked") else "contextualize"


def after_policy(state: dict[str, Any]) -> str:
    return state["decision"]["target"]


def build_graph(checkpointer: Any = None) -> Any:
    g = StateGraph(ChatState, context_schema=ChatContext)
    g.add_node("input_guard", input_guard_node)
    g.add_node("contextualize", rewrite_node)
    g.add_node("route", route_node)
    g.add_node("policy", policy_node)
    g.add_node("docs_skill", answer_docs_node)
    g.add_node("data_skill", data_skill_node)
    g.add_node("acces_skill", acces_skill_node)
    g.add_node("fixed_reply", fixed_reply_node)
    g.add_node("escalate", escalate_node)
    g.add_node("escalation_check", escalation_check_node)
    g.add_node("output_guard", output_guard_node)
    g.add_node("escalation_offer", escalation_offer_node)
    g.add_node("create_ticket", create_ticket_node)
    g.add_node("escalation_declined", escalation_declined_node)

    g.add_edge(START, "input_guard")
    g.add_conditional_edges("input_guard", after_input_guard, ["contextualize", "output_guard"])
    g.add_edge("contextualize", "route")
    g.add_edge("route", "policy")
    g.add_conditional_edges(
        "policy", after_policy, ["docs_skill", "data_skill", "acces_skill", "fixed_reply", "escalate"]
    )
    for node in ("docs_skill", "data_skill", "acces_skill", "fixed_reply", "escalate"):
        g.add_edge(node, "escalation_check")
    g.add_edge("escalation_check", "output_guard")
    g.add_conditional_edges("output_guard", after_output_guard, {"escalation_offer": "escalation_offer", "__end__": END})
    g.add_conditional_edges("escalation_offer", after_offer, ["create_ticket", "escalation_declined"])
    g.add_edge("create_ticket", END)
    g.add_edge("escalation_declined", END)
    return g.compile(checkpointer=checkpointer)


def chat(graph: Any, conversation_id: str, text: str, user: dict[str, Any],
         crm_token: str | None = None) -> dict[str, Any]:
    """Run one turn of a conversation and return the final state.

    ``user`` ({"login", "role"}) is saved with the conversation; ``crm_token`` is passed
    as run context only, so the credential is never written to the checkpoint.
    """
    config = {"configurable": {"thread_id": conversation_id}}
    return graph.invoke({"query": text, "user": user}, config, context=ChatContext(crm_token=crm_token))
