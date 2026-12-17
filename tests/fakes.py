"""Test doubles for the agent: a scripted chat model and a fixed retriever."""

import json
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

from app.rag.rerank import RetrievedDocument

Step = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]


def tool(name: str, **arguments: Any) -> dict[str, Any]:
    return {"tool_calls": [(name, arguments)]}


def final(reply: str, status: str = "answered", claims: list[dict[str, str]] | None = None,
          handover: str = "none") -> dict[str, Any]:
    return {"content": json.dumps({"reply": reply, "status": status, "claims": claims or [],
                                   "handover": handover}, ensure_ascii=False)}


class FakeLLM:
    """Stands in for the Mistral client: ``chat.complete`` plays the script, step by step.

    A step is a dict made by ``tool`` / ``final``, or a function of the request that returns
    one (to answer from what the tools returned). Requests are kept in ``requests``.
    """

    def __init__(self, *script: Step, default: Step | None = None) -> None:
        self.script = list(script)
        self.default = default  # played when the script is empty
        self.requests: list[dict[str, Any]] = []
        self.chat = self

    def complete(self, **request: Any) -> Any:
        self.requests.append({**request, "messages": list(request.get("messages", []))})  # snapshot
        step = self.script.pop(0) if self.script else (self.default or final("Fin du script.", "other"))
        if callable(step):
            step = step(request)
        calls = [SimpleNamespace(id=f"call{len(self.requests)}{i}", type="function",
                                 function=SimpleNamespace(name=name, arguments=json.dumps(args)))
                 for i, (name, args) in enumerate(step.get("tool_calls", []))]
        message = SimpleNamespace(content=step.get("content", ""), tool_calls=calls or None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)

    def tool_results(self, request_index: int = -1) -> list[str]:
        return [m["content"] for m in self.requests[request_index]["messages"] if m.get("role") == "tool"]


class FakeRetriever:
    def __init__(self, *passages: tuple[str, str]) -> None:
        self.docs = [RetrievedDocument(parent_id=i + 1, source_file=f"parent-child/{name}", content=content, score=0.9)
                     for i, (name, content) in enumerate(passages)]
        self.queries: list[str] = []

    def retrieve(self, query: str, top_k: int = 8, current_on: Any = None) -> list[RetrievedDocument]:
        self.queries.append(query)
        return self.docs[:top_k]


RETRACTATION = ("Retractation.md", ("Le client dispose d'un délai de rétractation de 14 jours calendaires "
                                    "à compter de la signature du contrat."))
PARTNER_CO = ("Partner Co.md", ("En cas d'erreur de connexion à Partner Co, reconnectez-vous depuis l'adresse "
                                "officielle avec Chrome sur la tablette."))


def docs_responder(request: dict[str, Any]) -> dict[str, Any]:
    """A plausible agent for API tests: searches for a delay question, then answers from K1."""
    messages = request["messages"]
    if any(m.get("role") == "tool" for m in messages):
        return final("Le délai de rétractation est de 14 jours.", claims=[
            {"source": "K1", "quote": "délai de rétractation de 14 jours calendaires"}])
    last = next(m["content"] for m in reversed(messages) if m.get("role") == "user")
    if "délai" in last:
        return tool("search_kb", query=last)
    return final("Bonjour ! Quelle est votre question ?", "other")
