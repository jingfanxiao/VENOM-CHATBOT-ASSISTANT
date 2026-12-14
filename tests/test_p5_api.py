"""P5: /chat streaming protocol, authentication, conversation ownership, health."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

import app.nodes.answer_docs as answer_docs_module
import app.nodes.route as route_module
from app.api.main import app
from app.graph import build_graph
from app.policy import fixed_reply
from app.state import RouteResult
from mock_crm.auth import issue_token


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(route_module, "classify", lambda text, client=None: RouteResult(intent="docs"))
    monkeypatch.setattr(answer_docs_module, "answer_docs", lambda query, top_k=8: {
        "answer": "Le délai de rétractation est de 14 jours.", "status": "answered",
        "evidence": [{"doc": 1, "quote": "14 jours"}],
        "retrieved_docs": [{"source_file": "parent-child/Retractation.pdf"}],
    })
    app.state.graph = build_graph(InMemorySaver())
    with TestClient(app) as test_client:
        yield test_client
    del app.state.graph


def auth(login: str = "test_actif", role: str = "salesman", minutes: int = 15) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(login, role, 1, minutes=minutes)}"}


def test_chat_streams_status_then_answer_then_done(client: TestClient) -> None:
    response = client.post("/chat", json={"message": "Quel est le délai de rétractation ?"}, headers=auth())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    events = parse_sse(response.text)
    kinds = [kind for kind, _ in events]
    assert kinds[0] == "meta" and kinds[-1] == "done"
    assert kinds.index("status") < kinds.index("answer")  # progress before text
    assert "".join(d["text"] for k, d in events if k == "answer") == "Le délai de rétractation est de 14 jours."
    done = events[-1][1]
    assert done["status"] == "answered" and done["route"] == "docs_skill"
    assert done["sources"] == ["Retractation.pdf"]
    assert {"first_status", "answer_ready", "total"} <= set(done["timings_ms"])
    steps = [d["step"] for k, d in events if k == "status"]
    assert steps[0] == "input_guard" and steps[-1] == "output_guard"


def test_conversation_continues_and_history_is_owned(client: TestClient) -> None:
    first = parse_sse(client.post("/chat", json={"message": "Bonjour"}, headers=auth()).text)
    conversation_id = first[0][1]["conversation_id"]
    client.post("/chat", json={"message": "Et pour le gaz ?", "conversation_id": conversation_id}, headers=auth())

    history = client.get(f"/conversations/{conversation_id}", headers=auth())
    assert [m["role"] for m in history.json()["messages"]] == ["user", "assistant", "user", "assistant"]

    # another seller can neither read nor continue it, and cannot tell that it exists
    other = auth("lucas.martin")
    assert client.get(f"/conversations/{conversation_id}", headers=other).status_code == 404
    assert client.post("/chat", json={"message": "x", "conversation_id": conversation_id}, headers=other).status_code == 404


@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer not-a-jwt"}, {"Authorization": "Basic abc"}],
)
def test_chat_requires_a_valid_token(client: TestClient, headers: dict) -> None:
    assert client.post("/chat", json={"message": "x"}, headers=headers).status_code == 401


def test_expired_token_is_rejected(client: TestClient) -> None:
    assert client.post("/chat", json={"message": "x"}, headers=auth(minutes=-1)).status_code == 401


def test_role_comes_from_the_token_not_the_body(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(route_module, "classify", lambda text, client=None: RouteResult(intent="data"))
    body = {"message": "Combien de ventes en novembre 2026 ?", "role": "manager", "user": "sophie.bernard"}
    events = parse_sse(client.post("/chat", json=body, headers=auth("agent.call", "call")).text)
    assert events[-1][1]["answer"] == fixed_reply("no_data_access")


def test_invalid_conversation_id_is_rejected(client: TestClient) -> None:
    response = client.post("/chat", json={"message": "x", "conversation_id": "../../etc"}, headers=auth())
    assert response.status_code == 422


def test_graph_failure_becomes_an_error_event(client: TestClient) -> None:
    broken = MagicMock()
    broken.stream.side_effect = RuntimeError("database down")
    broken.get_state.return_value = SimpleNamespace(values={})
    app.state.graph = broken
    events = parse_sse(client.post("/chat", json={"message": "x"}, headers=auth()).text)
    assert events[-1] == ("error", {"message": fixed_reply("service_unavailable")})
    assert "database down" not in json.dumps(events)  # no internals leak to the client


def test_health_reports_each_dependency(client: TestClient) -> None:
    body = client.get("/health").json()
    assert set(body["checks"]) == {"database", "crm"}
    assert body["status"] in ("ok", "degraded")


def test_demo_page_is_served(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200 and "Venom AI Assistant" in response.text
