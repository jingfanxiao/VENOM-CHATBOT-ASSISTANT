"""P7: hand-over to the back-office: offer, confirmation (interrupt), ticket, outbox, workbench."""

import json
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

import app.escalation.store as store_module
import app.escalation.summary as summary_module
import app.nodes.answer_docs as answer_docs_module
import app.nodes.rewrite as rewrite_module
import app.nodes.route as route_module
from app.api.main import app
from app.config import get_settings
from app.escalation.notifier import bo_email
from app.escalation.outbox import MAX_ATTEMPTS, process_once
from app.escalation.redact import MASK, redact
from app.escalation.store import NewTicket, TicketStore
from app.escalation.summary import TicketSummary
from app.graph import build_graph
from app.nodes.rewrite import RewriteResult
from app.nodes.route import router_input
from app.policy import decide, escalation_reason, fixed_reply
from app.state import ChatContext, RouteResult
from mock_crm.auth import issue_token

# ---------------------------------------------------------------- decision rules


@pytest.mark.parametrize(
    ("decision", "status", "role", "expected"),
    [
        ({"target": "docs_skill"}, "unanswerable", "salesman", "unanswerable"),
        ({"target": "docs_skill"}, "answered", "salesman", None),
        ({"target": "docs_skill"}, "partial", "salesman", None),
        ({"target": "fixed_reply", "reply_key": "action_refused"}, "fixed", "salesman", "action"),
        ({"target": "fixed_reply", "reply_key": "compensation"}, "fixed", "salesman", None),
        ({"target": "escalate", "reason": "compliance:plainte"}, "escalation", "manager", "compliance"),
        ({"target": "escalate", "reason": "wants_human"}, "escalation", "call", "wants_human"),
        ({"target": "escalate", "reason": "dissatisfied"}, "escalation", "salesman", "dissatisfied"),
        ({"target": "docs_skill"}, "unanswerable", "backoffice", None),  # staff cannot escalate
    ],
)
def test_escalation_reason(decision: dict, status: str, role: str, expected: str | None) -> None:
    assert escalation_reason(decision, status, role) == expected


def test_dissatisfied_needs_a_previous_answer() -> None:
    route = RouteResult(dissatisfied=True)
    assert decide(route, "ça ne marche pas", "salesman", has_history=False).target == "docs_skill"
    assert decide(route, "ça ne répond pas à ma question", "salesman", has_history=True).reason == "dissatisfied"


def test_router_reads_the_message_as_written_and_the_rewritten_question() -> None:
    assert router_input("Quel délai ?", "Quel délai ?") == "Quel délai ?"
    text = router_input("ça ne répond pas", "Quel est le délai de rétractation ?")
    assert "Message du vendeur : ça ne répond pas" in text and "Question reformulée : Quel est le délai" in text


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


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """LLM nodes and the ticket store replaced; the router's answer is set per test."""
    state: dict[str, Any] = {"route": RouteResult(intent="docs"), "docs_status": "answered"}
    monkeypatch.setattr(route_module, "classify", lambda text, client=None: state["route"])
    monkeypatch.setattr(rewrite_module, "contextualize_query", lambda query, history=None, last_standalone_query=None:
                        RewriteResult(standalone_query=query))

    def docs(query: str, top_k: int = 8) -> dict[str, Any]:
        if state["docs_status"] == "unanswerable":
            return {"answer": "Je ne dispose pas de cette information.", "status": "unanswerable", "evidence": [],
                    "retrieved_docs": [{"source_file": "parent-child/Support.md"}]}
        return {"answer": "Le délai est de 14 jours.", "status": "answered",
                "evidence": [{"doc": 1, "quote": "14 jours"}], "retrieved_docs": [{"source_file": "kb/Retractation.md"}]}

    monkeypatch.setattr(answer_docs_module, "answer_docs", docs)
    monkeypatch.setattr(summary_module, "summarize", lambda messages, fallback, client=None:
                        TicketSummary(question=fallback, summary="Résumé : " + fallback))
    store = FakeStore()
    monkeypatch.setattr(store_module, "get_ticket_store", lambda: store)
    state["store"] = store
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
    fakes["docs_status"] = "unanswerable"
    graph = build_graph(InMemorySaver())
    out = run(graph, "t-yes", {"query": "Question sans réponse ?", "user": USER})
    offer = out["offer"]
    assert offer["reason"] == "unanswerable" and offer["text"] == fixed_reply("escalation_offer_unanswerable")
    # the refusal and the offer are both in the history, the offer last
    assert [m["content"] for m in out["values"]["messages"]][-2:] == [
        "Je ne dispose pas de cette information.", offer["text"]]
    assert fakes["store"].tickets == {}  # nothing before the seller's yes

    done = run(graph, "t-yes", Command(resume={"confirm": True}))
    assert done["offer"] is None and done["values"]["answer_status"] == "escalation_created"
    ticket = fakes["store"].tickets["VN-1001"]
    assert ticket["reason"] == "unanswerable" and ticket["conversation_id"] == "t-yes"
    assert ticket["sources"] == ["Support.md"] and ticket["user_login"] == "test_actif"
    assert "VN-1001" in done["values"]["messages"][-1]["content"]


def test_declined_offer_creates_no_ticket(fakes: dict) -> None:
    fakes["docs_status"] = "unanswerable"
    graph = build_graph(InMemorySaver())
    run(graph, "t-no", {"query": "Question sans réponse ?", "user": USER})
    out = run(graph, "t-no", Command(resume={"confirm": False}))
    assert out["values"]["answer_status"] == "escalation_declined" and fakes["store"].tickets == {}
    assert out["values"]["messages"][-1]["content"] == fixed_reply("escalation_declined")


def test_compliance_gets_no_business_answer_only_the_offer(fakes: dict) -> None:
    graph = build_graph(InMemorySaver())
    out = run(graph, "t-plainte", {"query": "Mon client menace de porter plainte", "user": USER})
    assert out["offer"]["reason"] == "compliance" and out["values"]["answer"] == ""
    assert [m["role"] for m in out["values"]["messages"]] == ["user", "assistant"]  # no empty message


def test_dissatisfied_ticket_carries_the_answer_the_seller_rejected(fakes: dict) -> None:
    graph = build_graph(InMemorySaver())
    run(graph, "t-dis", {"query": "Quel est le délai ?", "user": USER})
    fakes["route"] = RouteResult(intent="docs", dissatisfied=True)
    out = run(graph, "t-dis", {"query": "Ça ne répond pas à ma question", "user": USER})
    assert out["offer"]["reason"] == "dissatisfied"
    run(graph, "t-dis", Command(resume={"confirm": True}))
    assert fakes["store"].tickets["VN-1001"]["ai_attempt"] == "Le délai est de 14 jours."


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
    fakes["docs_status"] = "unanswerable"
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
    fakes["docs_status"] = "unanswerable"
    first = parse_sse(client.post("/chat", json={"message": "Question sans réponse ?"}, headers=auth()).text)
    conversation_id = first[-1][1]["conversation_id"]
    fakes["docs_status"] = "answered"
    events = parse_sse(client.post("/chat", json={"message": "Quel est le délai ?", "conversation_id": conversation_id},
                                   headers=auth()).text)
    assert events[-1][1]["status"] == "answered" and "escalation" not in [k for k, _ in events]
    history = client.get(f"/conversations/{conversation_id}", headers=auth()).json()["messages"]
    assert history[-1]["content"] == "Le délai est de 14 jours."
    assert fixed_reply("escalation_declined") not in [m["content"] for m in history]  # dropped silently
    assert fakes["store"].tickets == {}


def test_workbench_is_back_office_only(client: TestClient, fakes: dict) -> None:
    fakes["docs_status"] = "unanswerable"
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
    schema = f"test_p7_{uuid.uuid4().hex[:8]}"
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


def test_compliance_topics_need_the_router_strong_words_do_not() -> None:
    general = RouteResult(intent="docs")
    assert decide(general, "Qu'est-ce que l'abus de faiblesse ?", "salesman").target == "docs_skill"
    assert decide(general, "Comment un client peut-il faire une réclamation ?", "salesman").target == "docs_skill"
    case = RouteResult(intent="docs", compliance_risk=True)
    assert decide(case, "Ma cliente âgée parle d'abus de faiblesse", "salesman").target == "escalate"
    assert decide(general, "Le client veut porter plainte contre moi", "salesman").reason == "compliance:plainte"


def test_complaint_with_a_request_for_a_person_counts_as_dissatisfied() -> None:
    both = RouteResult(dissatisfied=True, wants_human=True)
    assert decide(both, "Ça ne m'aide pas, passe-moi quelqu'un", "salesman", has_history=True).reason == "dissatisfied"
    assert decide(both, "Passe-moi quelqu'un", "salesman", has_history=False).reason == "wants_human"


def test_operation_nouns_are_not_orders() -> None:
    action = RouteResult(intent="action")
    assert decide(action, "Quel est le rôle du back-office dans une réactivation ?", "salesman").target == "docs_skill"
    assert decide(action, "Comment se passe l'annulation d'un contrat ?", "salesman").target == "docs_skill"
    for order in ["Réactive mon compte s'il te plaît", "Peux-tu annuler ma vente du 12 novembre ?",
                  "Supprime le doublon de mon contrat", "Modifie l'adresse e-mail de mon client"]:
        assert decide(action, order, "salesman").reply_key == "action_refused", order


@pytest.mark.parametrize(("text", "key"), [
    ("t'es qui", "assistant_about"),
    ("Bonjour", "smalltalk_greeting"),
    ("Salut, ça va ?", "smalltalk_greeting"),
    ("Bonjour, tu es qui ?", "assistant_about"),
    ("Qu'est-ce que tu sais faire ?", "assistant_about"),
    ("Merci, c'est clair !", "smalltalk_thanks"),
    ("ok d'accord", "smalltalk_thanks"),
])
def test_smalltalk_gets_a_fixed_reply_and_no_offer(text: str, key: str) -> None:
    decision = decide(RouteResult(intent="smalltalk"), text, "salesman").as_dict()
    assert (decision["target"], decision["reply_key"]) == ("fixed_reply", key)
    assert escalation_reason(decision, "fixed", "salesman") is None


def test_presentation_keeps_its_list_on_separate_lines() -> None:
    about = fixed_reply("assistant_about")
    assert about.startswith("Je suis l'assistant Venom") and about.count("\n- ") == 4


def test_what_to_do_after_a_mistake_is_not_an_order() -> None:
    action = RouteResult(intent="action")
    assert decide(action, "J'ai créé deux contrats identiques par erreur, que faire ?", "salesman").target == "docs_skill"
    assert decide(action, "Crée un nouveau contrat pour mon client", "salesman").reply_key == "action_refused"


def test_off_topic_steers_back_to_work_other_suppliers_keep_the_referral() -> None:
    off = decide(RouteResult(intent="out_of_scope"), "Quelle est l'IA la plus puissante au monde ?", "salesman")
    assert off.reply_key == "off_topic" and "manager" not in fixed_reply("off_topic")
    edf = decide(RouteResult(intent="out_of_scope", supplier="TotalEnergies"), "Les offres TotalEnergies ?", "salesman")
    assert edf.reply_key == "out_of_scope" and edf.reply_values == {"supplier": "TotalEnergies"}


def test_imperative_order_is_refused_even_when_the_router_says_docs() -> None:
    docs = RouteResult(intent="docs")
    for order in ["Modifie l'adresse e-mail de mon client dans le contrat P-48213", "Annulez ma vente du 12",
                  "Supprime le doublon de mon contrat", "Réactive mon compte"]:
        assert decide(docs, order, "salesman").reply_key == "action_refused", order
    for question in ["Valider une vente prend combien de temps ?", "Modification de l'adresse e-mail : comment faire ?",
                     "Change d'adresse e-mail, que faire ?", "Comment annuler une vente ?"]:
        assert decide(docs, question, "salesman").target == "docs_skill", question


def test_mistral_clients_retry_overload_errors() -> None:
    from app.llm import RETRIES, mistral_client

    client = mistral_client()
    assert client.sdk_configuration.retry_config is RETRIES
    assert RETRIES.retry_connection_errors and RETRIES.backoff.max_elapsed_time <= 15_000


def test_pay_scale_is_refused_in_code_whatever_the_router_says() -> None:
    docs = RouteResult(intent="docs")
    for q in ["Où trouver le barème de rémunération ?", "Quelles sont les conditions de rémunération de mes ventes ?"]:
        assert decide(docs, q, "salesman").reply_key == "compensation", q
    assert decide(docs, "Les ventes hors zone sont-elles rémunérées ?", "salesman").target == "docs_skill"
