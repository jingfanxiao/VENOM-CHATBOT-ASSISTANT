"""The conversation graph (LangGraph).

    input_guard ─► agent ─► escalation_check ─► output_guard ─┬─► END
         │ blocked                                  ▲         └─► escalation_offer (interrupt)
         └──────────────────────────────────────────┘                ├─► create_ticket ─► END
                                                                     └─► escalation_declined ─► END

input_guard   code: blocks injections and oversized input; turns red lines found in the
              message into constraints for the agent and forced hand-over offers.
agent         one model (mistral-medium, mistral-small if overloaded) reads the conversation and
              calls read-only tools (knowledge base, CRM sales, account check, hand-over proposal);
              code checks the answer against the tool results before it can be sent.
escalation_*  code decides whether an offer is made; the seller confirms; then the ticket.
output_guard  code: euro amounts, prompt leaks, claimed write actions; appends the turn.
"""

from typing import Any

from langgraph.graph import END, START, StateGraph

from app.nodes.agent import agent_node
from app.nodes.escalation import (
    after_offer,
    after_output_guard,
    create_ticket_node,
    escalation_check_node,
    escalation_declined_node,
    escalation_offer_node,
)
from app.nodes.guard import input_guard_node, output_guard_node
from app.state import ChatContext, ChatState


def after_input_guard(state: dict[str, Any]) -> str:
    return "output_guard" if state["guard"].get("blocked") else "agent"


def build_graph(checkpointer: Any = None) -> Any:
    g = StateGraph(ChatState, context_schema=ChatContext)
    g.add_node("input_guard", input_guard_node)
    g.add_node("agent", agent_node)
    g.add_node("escalation_check", escalation_check_node)
    g.add_node("output_guard", output_guard_node)
    g.add_node("escalation_offer", escalation_offer_node)
    g.add_node("create_ticket", create_ticket_node)
    g.add_node("escalation_declined", escalation_declined_node)

    g.add_edge(START, "input_guard")
    g.add_conditional_edges("input_guard", after_input_guard, ["agent", "output_guard"])
    g.add_edge("agent", "escalation_check")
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
