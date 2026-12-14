"""The conversation graph (LangGraph).

    input_guard ─► contextualize ─► route ─► policy ─┬─► docs_skill ──┐
         │ blocked                                   ├─► data_skill ──┤  (P4)
         │                                           ├─► acces_skill ─┤  (P4)
         │                                           ├─► fixed_reply ─┤
         │                                           └─► escalate ────┤  (P7)
         └───────────────────────────────────────────────────────────► output_guard ─► END

LLM calls: contextualize (small, only with history), route (small), docs_skill (medium).
Every other node is deterministic.
"""

from typing import Any

from langgraph.graph import END, START, StateGraph

from app.nodes.answer_docs import answer_docs_node
from app.nodes.guard import input_guard_node, output_guard_node
from app.nodes.rewrite import rewrite_node
from app.nodes.route import policy_node, route_node
from app.policy import fixed_reply
from app.state import ChatState


def fixed_reply_node(state: dict[str, Any]) -> dict[str, Any]:
    decision = state["decision"]
    return {
        "answer": fixed_reply(decision["reply_key"], **decision.get("reply_values", {})),
        "answer_status": "fixed",
    }


def escalate_node(state: dict[str, Any]) -> dict[str, Any]:
    """P3 placeholder: offers the hand-over. P7 adds interrupt(), the ticket and the outbox."""
    return {"answer": fixed_reply("escalation_offer"), "answer_status": "escalation_offered"}


def data_skill_node(state: dict[str, Any]) -> dict[str, Any]:
    """P3 placeholder until the mock CRM exists (P4)."""
    return {"answer": fixed_reply("feature_unavailable", feature="consultation des ventes"),
            "answer_status": "fixed"}


def acces_skill_node(state: dict[str, Any]) -> dict[str, Any]:
    """P3 placeholder until the mock CRM exists (P4)."""
    return {"answer": fixed_reply("feature_unavailable", feature="diagnostic de compte"),
            "answer_status": "fixed"}


def after_input_guard(state: dict[str, Any]) -> str:
    return "output_guard" if state["guard"].get("blocked") else "contextualize"


def after_policy(state: dict[str, Any]) -> str:
    return state["decision"]["target"]


def build_graph(checkpointer: Any = None) -> Any:
    g = StateGraph(ChatState)
    g.add_node("input_guard", input_guard_node)
    g.add_node("contextualize", rewrite_node)
    g.add_node("route", route_node)
    g.add_node("policy", policy_node)
    g.add_node("docs_skill", answer_docs_node)
    g.add_node("data_skill", data_skill_node)
    g.add_node("acces_skill", acces_skill_node)
    g.add_node("fixed_reply", fixed_reply_node)
    g.add_node("escalate", escalate_node)
    g.add_node("output_guard", output_guard_node)

    g.add_edge(START, "input_guard")
    g.add_conditional_edges("input_guard", after_input_guard, ["contextualize", "output_guard"])
    g.add_edge("contextualize", "route")
    g.add_edge("route", "policy")
    g.add_conditional_edges(
        "policy", after_policy, ["docs_skill", "data_skill", "acces_skill", "fixed_reply", "escalate"]
    )
    for node in ("docs_skill", "data_skill", "acces_skill", "fixed_reply", "escalate"):
        g.add_edge(node, "output_guard")
    g.add_edge("output_guard", END)
    return g.compile(checkpointer=checkpointer)


def chat(graph: Any, conversation_id: str, text: str, user: dict[str, Any]) -> dict[str, Any]:
    """Run one turn of a conversation and return the final state."""
    config = {"configurable": {"thread_id": conversation_id}}
    return graph.invoke({"query": text, "user": user}, config)
