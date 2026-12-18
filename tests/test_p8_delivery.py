"""P8: the back-office reply reaches the seller: write-back, push or e-mail, close or reopen."""

# ruff: noqa: F811 - the P7 fixtures are imported, then named as test arguments

import asyncio
import threading
from typing import Any

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

import app.escalation.store as store_module
from app.escalation.delivery import BO_AUTHOR, ReplyDelivery, bo_message_text
from app.escalation.notifier import bo_email, seller_email
from app.escalation.outbox import process_once
from app.escalation.presence import SellerChannels
from app.escalation.store import NewTicket, TicketStateError, TicketStore
from app.graph import build_graph
from app.state import ChatContext
from tests.test_p7_escalation import (  # noqa: F401 - fixtures
    USER,
    auth,
    client,
    fakes,
    parse_sse,
    pg_store,
    run,
)

# ---------------------------------------------------------------- store: reply, close, reopen (PostgreSQL)


def ticket(conversation_id: str = "conv-12345678", email: str | None = "test_actif@venom.local") -> NewTicket:
    return NewTicket(idempotency_key=f"{conversation_id}:offer", conversation_id=conversation_id, user_login="test_actif",
                     role="salesman", reason="unanswerable", question="Question ?", ai_summary="Résumé.",
                     seller_email=email)


def kinds(t: dict[str, Any]) -> list[str]:
    return [e["kind"] for e in t["events"]]


def test_reply_resolves_the_ticket_and_queues_its_delivery_once(pg_store: TicketStore) -> None:
    ref = pg_store.create(ticket())["ref"]
    t = pg_store.reply(ref, "Il faut rafraîchir la page.", "bo.venom")
    assert t["status"] == "RESOLVED" and t["human_reply"] == "Il faut rafraîchir la page." and t["resolved_by"] == "bo.venom"
    assert kinds(t) == ["created", "replied"]
    assert [n["kind"] for n in t["notifications"]] == ["email_bo", "deliver_reply"]
    with pytest.raises(TicketStateError):  # a double click, or a second agent
        pg_store.reply(ref, "Autre réponse", "bo.autre")
    with pytest.raises(LookupError):
        pg_store.reply("VN-9999", "x", "bo.venom")


def test_seller_closes_or_reopens_only_their_own_resolved_ticket(pg_store: TicketStore) -> None:
    ref = pg_store.create(ticket())["ref"]
    with pytest.raises(TicketStateError):  # not answered yet
        pg_store.close(ref, "test_actif")
    pg_store.reply(ref, "Réponse 1", "bo.venom")
    with pytest.raises(LookupError):  # someone else's ticket
        pg_store.close(ref, "lucas.martin")
    t = pg_store.reopen(ref, "test_actif", "Toujours bloqué après rafraîchissement")
    assert t["status"] == "OPEN" and kinds(t) == ["created", "replied", "reopened"]
    assert [n["kind"] for n in t["notifications"]] == ["email_bo", "deliver_reply", "email_bo"]
    subject = bo_email(t)["Subject"]
    assert subject.startswith(f"[{ref}] Relance vendeur") and "Toujours bloqué" in bo_email(t).get_content()
    t = pg_store.reply(ref, "Réponse 2", "bo.venom")
    payloads = [n for n in t["notifications"] if n["kind"] == "deliver_reply"]
    assert len(payloads) == 2  # each reply has its own delivery
    assert pg_store.close(ref, "test_actif")["status"] == "CLOSED"
    with pytest.raises(TicketStateError):
        pg_store.reopen(ref, "test_actif", "encore")


# ---------------------------------------------------------------- delivery: write-back, push, e-mail


class RecordingNotifier:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.bo, self.sellers = fail, [], []

    def notify_bo(self, t: dict[str, Any]) -> None:
        self.bo.append(t["ref"])

    def notify_seller(self, t: dict[str, Any], reply: str) -> None:
        if self.fail:
            raise ConnectionRefusedError("smtp down")
        self.sellers.append((t["seller_email"], reply))


class FakeChannels(SellerChannels):
    def __init__(self, online: bool) -> None:
        super().__init__()
        self.is_online, self.pushed = online, []

    def publish(self, login: str, event: str, data: dict[str, Any]) -> bool:
        if self.is_online:
            self.pushed.append((login, event, data))
        return self.is_online


@pytest.fixture
def conversation(fakes: dict) -> tuple[Any, str]:
    graph = build_graph(InMemorySaver())
    run(graph, "conv-12345678", {"query": "Quel est le délai ?", "user": USER})
    return graph, "conv-12345678"


def messages(graph: Any, thread: str) -> list[dict[str, Any]]:
    return graph.get_state({"configurable": {"thread_id": thread}}).values["messages"]


def test_online_seller_gets_the_reply_pushed_and_written_once(pg_store: TicketStore, conversation: tuple) -> None:
    graph, thread = conversation
    ref = pg_store.create(ticket(thread))["ref"]
    pg_store.reply(ref, "Rafraîchissez la page puis reprenez le contrat.", "bo.venom")
    channels, notifier = FakeChannels(online=True), RecordingNotifier()
    replies = ReplyDelivery(graph, channels, notifier, pg_store)
    assert process_once(pg_store, notifier, replies=replies)["sent"] == 2  # BO e-mail + delivery
    last = messages(graph, thread)[-1]
    assert last["author"] == BO_AUTHOR and last["ticket"] == ref and "Rafraîchissez la page" in last["content"]
    assert channels.pushed[0][:2] == ("test_actif", "ticket_reply") and channels.pushed[0][2]["conversation_id"] == thread
    assert notifier.sellers == []  # online: no e-mail
    replies.deliver({"ref": ref, "reply_no": 1})  # an outbox retry
    assert sum(1 for m in messages(graph, thread) if m.get("author") == BO_AUTHOR) == 1
    delivered = [e for e in pg_store.get(ref)["events"] if e["kind"] == "delivered"]
    assert delivered[0]["data"] == {"channel": "chat", "reply_no": 1}


def test_offline_seller_gets_an_email_and_the_reply_waits_in_the_chat(pg_store: TicketStore, conversation: tuple) -> None:
    graph, thread = conversation
    ref = pg_store.create(ticket(thread))["ref"]
    pg_store.reply(ref, "Réponse du BO.", "bo.venom")
    notifier = RecordingNotifier()
    process_once(pg_store, notifier, replies=ReplyDelivery(graph, FakeChannels(online=False), notifier, pg_store))
    assert notifier.sellers == [("test_actif@venom.local", "Réponse du BO.")]
    assert messages(graph, thread)[-1]["content"] == bo_message_text(ref, "Réponse du BO.")
    body = seller_email(pg_store.get(ref), "Réponse du BO.").get_content()
    assert f"/?conversation={thread}" in body and "Réponse du BO." in body


def test_failed_seller_email_is_retried_and_the_reply_is_not_written_twice(pg_store: TicketStore,
                                                                         conversation: tuple) -> None:
    graph, thread = conversation
    ref = pg_store.create(ticket(thread))["ref"]
    pg_store.reply(ref, "Réponse.", "bo.venom")
    down = RecordingNotifier(fail=True)
    replies = ReplyDelivery(graph, FakeChannels(online=False), down, pg_store)
    assert process_once(pg_store, down, replies=replies)["retry"] == 1
    delivery = next(n for n in pg_store.get(ref)["notifications"] if n["kind"] == "deliver_reply")
    assert delivery["status"] == "PENDING" and "smtp down" in delivery["last_error"]
    up = RecordingNotifier()
    with pg_store.engine.begin() as conn:
        conn.execute(sa.text("UPDATE outbox SET next_attempt_at = NOW()"))
    assert process_once(pg_store, up, replies=ReplyDelivery(graph, FakeChannels(online=False), up, pg_store))["sent"] == 1
    assert len(up.sellers) == 1
    assert sum(1 for m in messages(graph, thread) if m.get("author") == BO_AUTHOR) == 1


def test_offline_seller_without_email_is_retried_not_lost(pg_store: TicketStore, conversation: tuple) -> None:
    graph, thread = conversation
    ref = pg_store.create(ticket(thread, email=None))["ref"]
    pg_store.reply(ref, "Réponse.", "bo.venom")
    notifier = RecordingNotifier()
    counts = process_once(pg_store, notifier, replies=ReplyDelivery(graph, FakeChannels(online=False), notifier, pg_store))
    assert counts["retry"] == 1
    assert messages(graph, thread)[-1]["author"] == BO_AUTHOR  # still in the chat for the next visit


def test_write_back_keeps_a_pending_hand_over_offer(fakes: dict, pg_store: TicketStore) -> None:
    graph = build_graph(InMemorySaver())
    fakes["mode"] = "unanswerable"
    offer = run(graph, "conv-pending1", {"query": "Question sans réponse ?", "user": USER})["offer"]
    assert offer
    ref = pg_store.create(ticket("conv-pending1"))["ref"]
    pg_store.reply(ref, "Réponse.", "bo.venom")
    notifier = RecordingNotifier()
    ReplyDelivery(graph, FakeChannels(online=True), notifier, pg_store).deliver({"ref": ref, "reply_no": 1})
    snapshot = graph.get_state({"configurable": {"thread_id": "conv-pending1"}})
    assert snapshot.values["messages"][-1]["author"] == BO_AUTHOR
    assert snapshot.interrupts and snapshot.interrupts[0].value == offer  # still pending, same offer id
    graph.invoke(Command(resume={"confirm": True}), {"configurable": {"thread_id": "conv-pending1"}}, context=ChatContext())
    assert graph.get_state({"configurable": {"thread_id": "conv-pending1"}}).values["escalation"]["status"] == "created"


def test_agent_sees_the_reply_on_the_next_turn(pg_store: TicketStore, conversation: tuple, fakes: dict) -> None:
    graph, thread = conversation
    ref = pg_store.create(ticket(thread))["ref"]
    pg_store.reply(ref, "Le délai est de 48 heures.", "bo.venom")
    ReplyDelivery(graph, FakeChannels(online=True), RecordingNotifier(), pg_store).deliver({"ref": ref, "reply_no": 1})
    run(graph, thread, {"query": "Merci, et ensuite ?", "user": USER})
    prompt = fakes["llm"].requests[-1]["messages"]
    assert any("Réponse du back-office" in str(m.get("content")) and "48 heures" in str(m.get("content")) for m in prompt)


# ---------------------------------------------------------------- presence registry


def test_channels_publish_from_a_worker_thread() -> None:
    channels = SellerChannels()

    async def scenario() -> tuple[bool, Any, bool]:
        queue = channels.connect("test_actif")
        result: dict[str, bool] = {}
        worker = threading.Thread(target=lambda: result.setdefault("ok", channels.publish("test_actif", "ticket_reply", {"ref": "VN-1"})))
        worker.start()
        worker.join()
        got = await asyncio.wait_for(queue.get(), 1)
        channels.disconnect("test_actif", queue)
        return result["ok"], got, channels.online("test_actif")

    ok, got, still_online = asyncio.run(scenario())
    assert ok and got == ("ticket_reply", {"ref": "VN-1"}) and not still_online
    assert channels.publish("test_actif", "ticket_reply", {}) is False  # nobody listening


# ---------------------------------------------------------------- API


class ApiStore:
    """The store calls the API makes, on top of the P7 fake store."""

    def __init__(self, base: Any) -> None:
        self.base = base

    def __getattr__(self, name: str) -> Any:
        return getattr(self.base, name)

    def reply(self, ref: str, text: str, actor: str, propose_kb: bool = False) -> dict[str, Any]:
        t = self.base.tickets.get(ref)
        if t is None:
            raise LookupError(ref)
        if t["status"] != "OPEN":
            raise TicketStateError(ref)
        t.update(status="RESOLVED", human_reply=text, resolved_by=actor)
        return t

    def _mine(self, ref: str, login: str) -> dict[str, Any]:
        t = self.base.tickets.get(ref)
        if t is None or t["user_login"] != login:
            raise LookupError(ref)
        if t["status"] != "RESOLVED":
            raise TicketStateError(ref)
        return t

    def close(self, ref: str, login: str) -> dict[str, Any]:
        t = self._mine(ref, login)
        t["status"] = "CLOSED"
        return t

    def reopen(self, ref: str, login: str, message: str) -> dict[str, Any]:
        t = self._mine(ref, login)
        t["status"] = "OPEN"
        return t

    def list_for_seller(self, login: str) -> list[dict[str, Any]]:
        return [t | {"human_reply": t.get("human_reply"), "resolved_at": None}
                for t in self.base.tickets.values() if t["user_login"] == login]


def make_ticket(client: TestClient, fakes: dict, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    fakes["mode"] = "unanswerable"
    first = parse_sse(client.post("/chat", json={"message": "Question sans réponse ?"}, headers=auth()).text)
    offer = next(d for k, d in first if k == "escalation")
    conversation_id = first[-1][1]["conversation_id"]
    client.post("/chat/escalation", headers=auth(), json={
        "conversation_id": conversation_id, "offer_id": offer["offer_id"], "confirm": True})
    monkeypatch.setattr(store_module, "get_ticket_store", lambda: ApiStore(fakes["store"]))
    return "VN-1001", conversation_id


def test_api_reply_close_and_reopen(client: TestClient, fakes: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    ref, conversation_id = make_ticket(client, fakes, monkeypatch)
    bo = auth("bo.venom", "backoffice")
    assert client.post(f"/bo/api/tickets/{ref}/reply", json={"text": "Réponse"}, headers=auth()).status_code == 403
    assert client.post(f"/bo/api/tickets/{ref}/reply", json={"text": ""}, headers=bo).status_code == 422
    assert client.post("/bo/api/tickets/VN-9999/reply", json={"text": "x"}, headers=bo).status_code == 404
    assert client.post(f"/bo/api/tickets/{ref}/reply", json={"text": "Réponse"}, headers=bo).status_code == 200
    assert client.post(f"/bo/api/tickets/{ref}/reply", json={"text": "Encore"}, headers=bo).status_code == 409

    assert [t["ref"] for t in client.get("/tickets", headers=auth()).json()] == [ref]
    assert client.get("/tickets", headers=auth("lucas.martin")).json() == []
    other = client.post(f"/tickets/{ref}/reopen", json={"message": "x"}, headers=auth("lucas.martin"))
    assert other.status_code == 404
    reopened = client.post(f"/tickets/{ref}/reopen", json={"message": "Toujours bloqué"}, headers=auth())
    assert reopened.status_code == 200 and reopened.json()["status"] == "OPEN"
    history = client.get(f"/conversations/{conversation_id}", headers=auth()).json()["messages"]
    assert history[-2] == {"role": "user", "content": "Toujours bloqué", "author": None, "ticket": ref}
    assert client.post(f"/tickets/{ref}/close", headers=auth()).status_code == 409  # back with the BO
    client.post(f"/bo/api/tickets/{ref}/reply", json={"text": "Réponse 2"}, headers=bo)
    assert client.post(f"/tickets/{ref}/close", headers=auth()).json()["status"] == "CLOSED"


def test_events_stream_requires_a_token(client: TestClient) -> None:
    assert client.get("/events").status_code == 401
