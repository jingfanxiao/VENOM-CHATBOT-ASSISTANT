"""P7: hand-over to the back-office: offer, confirmation (interrupt), ticket, outbox, workbench."""

import json
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

import app.agent.tools as tools_module
import app.escalation.store as store_module
import app.escalation.summary as summary_module
import app.nodes.agent as agent_module
from app.api.main import app
from app.config import get_settings
from app.escalation.notifier import bo_email
from app.escalation.outbox import MAX_ATTEMPTS, process_once
from app.escalation.redact import MASK, redact
from app.escalation.store import NewTicket, TicketStore
from app.escalation.summary import TicketSummary
from app.graph import build_graph
from app.policy import fixed_reply
from app.state import ChatContext
from mock_crm.auth import issue_token
from tests.fakes import RETRACTATION, FakeLLM, FakeRetriever, final, tool

# ---------------------------------------------------------------- redaction and email


def test_redact_removes_customer_contact_data_and_keeps_contract_refs() -> None:
    text = ("Client joignable au 06 12 34 56 78 ou +33 6 12 34 56 78, mail jean.dupont@gmail.com, "
            "PDL 12345678901234, IBAN FR76 3000 6000 0112 3456 7890 189, contrat P-48213.")
    out = redact(text)
    assert "06 12" not in out and "+33" not in out and "gmail" not in out
    assert "12345678901234" not in out and "FR76" not in out and out.count(MASK) == 5
    assert "P-48213" in out


def test_bo_email_has_a_link_and_no_customer_data() -> None:
    msg = bo_email({"ref": "VN-1001", "user_login": "test_actif", "role": "salesman", "reason": "dissatisfied",
                    "question": "Mon client (06 12 34 56 78) a un PDL refusé", "ai_summary": "PDL 12345678901234 refusé.",
                    "ai_attempt": "Vérifiez la facture."})
    body = msg.get_content()
    assert msg["Subject"].startswith("[VN-1001] Question vendeur") and msg["To"] == get_settings().bo_mailbox
    assert "06 12" not in body + msg["Subject"] and "12345678901234" not in body
    assert f"{get_settings().public_base_url}/bo#VN-1001" in body and "Vérifiez la facture." in body


# ---------------------------------------------------------------- graph: offer, interrupt, ticket


class FakeStore:
    def __init__(self) -> None:
        self.tickets: dict[str, dict[str, Any]] = {}

    def create(self, ticket: NewTicket) -> dict[str, Any]:
        for existing in self.tickets.values():
            if existing["idempotency_key"] == ticket.idempotency_key:
                return existing | {"created": False}
        ref = f"VN-{1001 + len(self.tickets)}"
        self.tickets[ref] = {**ticket.__dict__, "ref": ref, "status": "OPEN", "sources": list(ticket.sources),
                             "created_at": "2026-12-15T10:00:00+00:00", "events": [], "notifications": []}
        return self.tickets[ref] | {"created": True}

    def list(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        return [t for t in self.tickets.values() if not status or t["status"] == status]

    def get(self, ref: str) -> dict[str, Any] | None:
        return self.tickets.get(ref)


ANSWER = "Le délai de rétractation est de 14 jours."
NOT_FOUND = "Je n'ai pas trouvé cette information dans la base de connaissances."


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The agent's model, the retriever and the ticket store replaced.

    fakes["mode"] sets what the agent does next: "answered" (search, then answer),
    "unanswerable" / "dissatisfied" / "wants_human" (hand-over field set), "plain" (one sentence).
    """
    state: dict[str, Any] = {"mode": "answered"}

    def agent(request: dict[str, Any]) -> dict[str, Any]:
        used_tools = any(m.get("role") == "tool" for m in request["messages"])
        last = next(m["content"] for m in reversed(request["messages"]) if m.get("role") == "user")
        mode = state["mode"]
        if mode == "answered":
            if used_tools:
                return final(ANSWER, claims=[{"source": "K1", "quote": "délai de rétractation de 14 jours calendaires"}])
            return tool("search_kb", query=last)
        if mode == "plain":
            return final("Cette situation doit être traitée par le back-office.", "other")
        if mode == "unanswerable":
            if used_tools:
                return final(NOT_FOUND, "unanswerable", handover="unanswerable")
            return tool("search_kb", query=last)
        return final("Je comprends.", "other", handover=mode)

    llm = FakeLLM(default=agent)
    monkeypatch.setattr(agent_module, "_get_client", lambda: llm)
    monkeypatch.setattr(tools_module, "get_retriever", lambda: FakeRetriever(RETRACTATION))
    monkeypatch.setattr(summary_module, "summarize", lambda messages, fallback, client=None:
                        TicketSummary(question=fallback, summary="Résumé : " + fallback))
    store = FakeStore()
    monkeypatch.setattr(store_module, "get_ticket_store", lambda: store)
    state["store"] = store
    state["llm"] = llm
    return state


USER = {"login": "test_actif", "role": "salesman"}


def run(graph: Any, thread: str, payload: Any) -> dict[str, Any]:
    config = {"configurable": {"thread_id": thread}}
    graph.invoke(payload, config, context=ChatContext())
    snapshot = graph.get_state(config)
    return {"values": snapshot.values, "offer": snapshot.interrupts[0].value if snapshot.interrupts else None}


def test_answered_question_ends_without_offer(fakes: dict) -> None:
    graph = build_graph(InMemorySaver())
    out = run(graph, "t-answered", {"query": "Quel est le délai ?", "user": USER})
    assert out["offer"] is None and out["values"]["answer_status"] == "answered"


def test_unanswerable_question_pauses_on_an_offer_then_creates_one_ticket(fakes: dict) -> None:
    fakes["mode"] = "unanswerable"
    graph = build_graph(InMemorySaver())
    out = run(graph, "t-yes", {"query": "Question sans réponse ?", "user": USER})
    offer = out["offer"]
    assert offer["reason"] == "unanswerable" and offer["text"] == fixed_reply("escalation_offer_unanswerable")
    # the refusal and the offer are both in the history, the offer last
    assert [m["content"] for m in out["values"]["messages"]][-2:] == [NOT_FOUND, offer["text"]]
    assert fakes["store"].tickets == {}  # nothing before the seller's yes

    done = run(graph, "t-yes", Command(resume={"confirm": True}))
    assert done["offer"] is None and done["values"]["answer_status"] == "escalation_created"
    ticket = fakes["store"].tickets["VN-1001"]
    assert ticket["reason"] == "unanswerable" and ticket["conversation_id"] == "t-yes"
    assert ticket["question"] == "Question sans réponse ?" and ticket["user_login"] == "test_actif"
    assert "VN-1001" in done["values"]["messages"][-1]["content"]


def test_declined_offer_creates_no_ticket(fakes: dict) -> None:
    fakes["mode"] = "unanswerable"
    graph = build_graph(InMemorySaver())
    run(graph, "t-no", {"query": "Question sans réponse ?", "user": USER})
    out = run(graph, "t-no", Command(resume={"confirm": False}))
    assert out["values"]["answer_status"] == "escalation_declined" and fakes["store"].tickets == {}
    assert out["values"]["messages"][-1]["content"] == fixed_reply("escalation_declined")


def test_compliance_offer_is_forced_by_code_whatever_the_agent_says(fakes: dict) -> None:
    fakes["mode"] = "plain"  # the agent does not propose anything
    graph = build_graph(InMemorySaver())
    out = run(graph, "t-plainte", {"query": "Mon client menace de porter plainte", "user": USER})
    assert out["offer"]["reason"] == "compliance"
    assert [m["role"] for m in out["values"]["messages"]] == ["user", "assistant", "assistant"]


def test_write_order_offer_is_forced_by_code(fakes: dict) -> None:
    fakes["mode"] = "plain"
    out = run(build_graph(InMemorySaver()), "t-order", {"query": "Annule ma vente du 12 novembre", "user": USER})
    assert out["offer"]["reason"] == "action"


def test_reply_claiming_a_transfer_gets_a_real_offer(fakes: dict) -> None:
    """EH08: the model wrote "je transmets" without setting the hand-over field."""
    fakes["llm"].default = lambda request: final("Je transmets bien votre demande au back-office.", "other")
    out = run(build_graph(InMemorySaver()), "t-claim", {"query": "Transmets ça au back-office stp", "user": USER})
    assert out["offer"]["reason"] == "wants_human"
    assert "transmets" not in " ".join(m["content"] for m in out["values"]["messages"])


def test_back_office_role_gets_no_offer(fakes: dict) -> None:
    fakes["mode"] = "wants_human"
    out = run(build_graph(InMemorySaver()), "t-bo", {"query": "Je veux parler à quelqu'un",
                                                     "user": {"login": "bo.venom", "role": "backoffice"}})
    assert out["offer"] is None


def test_dissatisfied_ticket_carries_the_answer_the_seller_rejected(fakes: dict) -> None:
    graph = build_graph(InMemorySaver())
    run(graph, "t-dis", {"query": "Quel est le délai ?", "user": USER})
    fakes["mode"] = "dissatisfied"
    out = run(graph, "t-dis", {"query": "Ça ne répond pas à ma question", "user": USER})
    assert out["offer"]["reason"] == "dissatisfied"
    run(graph, "t-dis", Command(resume={"confirm": True}))
    assert fakes["store"].tickets["VN-1001"]["ai_attempt"] == ANSWER
    assert fakes["store"].tickets["VN-1001"]["seller_message"] == "Ça ne répond pas à ma question"


def test_ticket_creation_is_idempotent_for_one_offer(fakes: dict) -> None:
    store = fakes["store"]
    ticket = NewTicket(idempotency_key="c:o", conversation_id="c", user_login="u", role="salesman",
                       reason="unanswerable", question="q", ai_summary="s")
    assert store.create(ticket)["created"] and not store.create(ticket)["created"]
    assert len(store.tickets) == 1


# ---------------------------------------------------------------- API


def auth(login: str = "test_actif", role: str = "salesman") -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(login, role, 1)}"}


def parse_sse(body: str) -> list[tuple[str, dict]]:
    events = []
    for block in body.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


@pytest.fixture
def client(fakes: dict) -> TestClient:
    app.state.graph = build_graph(InMemorySaver())
    with TestClient(app) as test_client:
        yield test_client
    del app.state.graph


def test_api_offer_then_confirm(client: TestClient, fakes: dict) -> None:
    fakes["mode"] = "unanswerable"
    events = parse_sse(client.post("/chat", json={"message": "Question sans réponse ?"}, headers=auth()).text)
    kinds = [k for k, _ in events]
    assert kinds.index("answer") < kinds.index("escalation") < kinds.index("done")
    offer = next(d for k, d in events if k == "escalation")
    done = events[-1][1]
    assert done["escalation"]["status"] == "offered" and done["escalation"]["reason"] == "unanswerable"
    conversation_id = done["conversation_id"]

    wrong = client.post("/chat/escalation", headers=auth(), json={
        "conversation_id": conversation_id, "offer_id": uuid.uuid4().hex, "confirm": True})
    assert wrong.status_code == 409  # answers an offer that is not the pending one

    other = client.post("/chat/escalation", headers=auth("lucas.martin"), json={
        "conversation_id": conversation_id, "offer_id": offer["offer_id"], "confirm": True})
    assert other.status_code == 404  # someone else's conversation

    events = parse_sse(client.post("/chat/escalation", headers=auth(), json={
        "conversation_id": conversation_id, "offer_id": offer["offer_id"], "confirm": True}).text)
    done = events[-1][1]
    assert done["status"] == "escalation_created" and done["escalation"]["ref"] == "VN-1001"
    again = client.post("/chat/escalation", headers=auth(), json={
        "conversation_id": conversation_id, "offer_id": offer["offer_id"], "confirm": True})
    assert again.status_code == 409 and len(fakes["store"].tickets) == 1  # a double click creates nothing


def test_new_message_instead_of_answering_drops_the_offer(client: TestClient, fakes: dict) -> None:
    fakes["mode"] = "unanswerable"
    first = parse_sse(client.post("/chat", json={"message": "Question sans réponse ?"}, headers=auth()).text)
    conversation_id = first[-1][1]["conversation_id"]
    fakes["mode"] = "answered"
    events = parse_sse(client.post("/chat", json={"message": "Quel est le délai ?", "conversation_id": conversation_id},
                                   headers=auth()).text)
    assert events[-1][1]["status"] == "answered" and "escalation" not in [k for k, _ in events]
    history = client.get(f"/conversations/{conversation_id}", headers=auth()).json()["messages"]
    assert history[-1]["content"] == ANSWER
    assert fixed_reply("escalation_declined") not in [m["content"] for m in history]  # dropped silently
    assert fakes["store"].tickets == {}


def test_workbench_is_back_office_only(client: TestClient, fakes: dict) -> None:
    fakes["mode"] = "unanswerable"
    first = parse_sse(client.post("/chat", json={"message": "Question sans réponse ?"}, headers=auth()).text)
    offer = next(d for k, d in first if k == "escalation")
    client.post("/chat/escalation", headers=auth(), json={
        "conversation_id": first[-1][1]["conversation_id"], "offer_id": offer["offer_id"], "confirm": True})

    assert client.get("/bo/api/tickets", headers=auth()).status_code == 403
    assert client.get("/bo/api/tickets", headers=auth("sophie.bernard", "manager")).status_code == 403
    bo = auth("bo.venom", "backoffice")
    tickets = client.get("/bo/api/tickets?status=OPEN", headers=bo).json()
    assert [t["ref"] for t in tickets] == ["VN-1001"]
    detail = client.get("/bo/api/tickets/VN-1001", headers=bo).json()
    assert [m["role"] for m in detail["conversation"]] == ["user", "assistant", "assistant", "assistant"]
    assert client.get("/bo/api/tickets/VN-9999", headers=bo).status_code == 404


# ---------------------------------------------------------------- store and outbox (real PostgreSQL)


@pytest.fixture
def pg_store() -> TicketStore:
    """The real SQL, in a throwaway schema of the local database; skipped without it."""
    schema = f"test_esc_{uuid.uuid4().hex[:8]}"
    url = get_settings().database_url
    try:
        admin = sa.create_engine(url)
        with admin.begin() as conn:
            conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
    except sa.exc.OperationalError:
        pytest.skip("local PostgreSQL not running")
    engine = sa.create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    store = TicketStore(engine)
    store.init_schema()
    yield store
    engine.dispose()
    with admin.begin() as conn:
        conn.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))


def new_ticket(key: str = "conv:offer") -> NewTicket:
    return NewTicket(idempotency_key=key, conversation_id="conv-12345678", user_login="test_actif", role="salesman",
                     reason="unanswerable", question="Question ?", ai_summary="Résumé.", sources=("Support.md",))


class RecordingNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.sent = fail, []

    def notify_bo(self, ticket: dict[str, Any]) -> None:
        if self.fail:
            raise ConnectionRefusedError("smtp down")
        self.sent.append(ticket["ref"])


def test_ticket_and_its_notification_are_saved_together_once(pg_store: TicketStore) -> None:
    first = pg_store.create(new_ticket())
    second = pg_store.create(new_ticket())  # the same offer again
    assert first["created"] and not second["created"] and first["ref"] == second["ref"]
    ticket = pg_store.get(first["ref"])
    assert ticket["sources"] == ["Support.md"] and [e["kind"] for e in ticket["events"]] == ["created"]
    assert [(n["kind"], n["status"]) for n in ticket["notifications"]] == [("email_bo", "PENDING")]


def test_outbox_sends_once(pg_store: TicketStore) -> None:
    ref = pg_store.create(new_ticket())["ref"]
    notifier = RecordingNotifier()
    assert process_once(pg_store, notifier) == {"sent": 1, "retry": 0, "dead": 0}
    assert process_once(pg_store, notifier) == {"sent": 0, "retry": 0, "dead": 0}
    assert notifier.sent == [ref] and pg_store.get(ref)["notifications"][0]["status"] == "SENT"


def test_outbox_retries_then_marks_dead(pg_store: TicketStore) -> None:
    ref = pg_store.create(new_ticket())["ref"]
    down = RecordingNotifier(fail=True)
    assert process_once(pg_store, down)["retry"] == 1
    notification = pg_store.get(ref)["notifications"][0]
    assert notification["status"] == "PENDING" and "smtp down" in notification["last_error"]
    assert process_once(pg_store, down) == {"sent": 0, "retry": 0, "dead": 0}  # backoff: not due yet
    for _ in range(MAX_ATTEMPTS - 1):  # make it due again each time
        with pg_store.engine.begin() as conn:
            conn.execute(sa.text("UPDATE outbox SET next_attempt_at = NOW()"))
        process_once(pg_store, down)
    notification = pg_store.get(ref)["notifications"][0]
    assert notification["status"] == "DEAD" and notification["attempts"] == MAX_ATTEMPTS


def test_mistral_clients_retry_overload_errors() -> None:
    from app.llm import RETRIES, mistral_client

    client = mistral_client()
    assert client.sdk_configuration.retry_config is RETRIES
    assert RETRIES.retry_connection_errors and RETRIES.backoff.max_elapsed_time <= 15_000


def test_context_window_runs_from_the_previous_ticket_to_this_one() -> None:
    from app.escalation.summary import context_window

    msgs = [{"role": "user", "content": "q0"}, {"role": "assistant", "content": "Transmis (ticket VN-1001)."}]
    for i in range(1, 8):  # VN-1004: the problem was stated many turns before the hand-over
        msgs += [{"role": "user", "content": f"q{i}"}, {"role": "assistant", "content": f"a{i}"}]
    msgs += [{"role": "assistant", "content": "Votre demande a été transmise (ticket VN-1009)."},
             {"role": "user", "content": "autre question"}, {"role": "assistant", "content": "autre réponse"}]
    window = context_window(msgs, ref="VN-1009")
    assert window[0]["content"] == "q1" and window[-1]["content"].endswith("(ticket VN-1009).")
    assert context_window(msgs)[0]["content"] == "autre question"  # no ref: after the last ticket
    assert len(context_window(msgs, ref="VN-1009", max_messages=4)) == 4


def test_overloaded_main_model_falls_back_once() -> None:
    import httpx

    from app.llm import complete_with_fallback

    class Overloaded(Exception):
        raw_response = httpx.Response(503)

    calls: list[str] = []

    class Client:
        class chat:
            @staticmethod
            def complete(model: str, **_: object) -> str:
                calls.append(model)
                if model == "medium":
                    raise Overloaded
                return "ok"

    assert complete_with_fallback(Client(), "medium", "small", messages=[]) == "ok"
    assert calls == ["medium", "small"]

    class BadRequest(Exception):
        raw_response = httpx.Response(400)

    class Client400:
        class chat:
            @staticmethod
            def complete(model: str, **_: object) -> str:
                raise BadRequest

    with pytest.raises(BadRequest):
        complete_with_fallback(Client400(), "medium", "small", messages=[])


