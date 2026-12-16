"""P5: /chat streaming protocol, authentication, conversation ownership, health."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver

import app.agent.tools as tools_module
import app.nodes.agent as agent_module
from app.api.main import app
from app.graph import build_graph
from app.policy import fixed_reply
from mock_crm.auth import issue_token
from tests.fakes import RETRACTATION, FakeLLM, FakeRetriever, docs_responder


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


@pytest.fixture
def llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    fake = FakeLLM(default=docs_responder)
    monkeypatch.setattr(agent_module, "_get_client", lambda: fake)
    monkeypatch.setattr(tools_module, "get_retriever", lambda: FakeRetriever(RETRACTATION))
    return fake


@pytest.fixture
def client(llm: FakeLLM) -> TestClient:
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
    assert done["status"] == "answered" and done["route"] == "agent · search_kb"
    assert done["sources"] == ["Retractation.md"]
    assert {"first_status", "answer_ready", "total"} <= set(done["timings_ms"])
    labels = [d["label"] for k, d in events if k == "status"]
    assert labels[0] == "Vérification du message" and labels[-1] == "Contrôle de la réponse"
    assert "Recherche dans la base de connaissances" in labels  # the tool step is streamed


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


def test_role_comes_from_the_token_not_the_body(client: TestClient, llm: FakeLLM) -> None:
    body = {"message": "Combien de ventes en novembre 2026 ?", "role": "manager", "user": "sophie.bernard"}
    client.post("/chat", json=body, headers=auth("agent.call", "call"))
    note = llm.requests[-1]["messages"][-1]["content"]
    assert "agent.call" in note and "agent du service call" in note and "manager" not in note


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
