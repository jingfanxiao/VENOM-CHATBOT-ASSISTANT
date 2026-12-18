"""P9: a reviewed back-office answer becomes searchable; regression cases; operations metrics."""

import uuid
from typing import Any

import pytest
import sqlalchemy as sa

from app.config import get_settings
from app.escalation import knowledge
from app.escalation.knowledge import (
    PersonalDataError,
    check_no_personal_data,
    regression_cases,
    source_name,
)
from app.escalation.store import NewTicket, TicketStateError, TicketStore
from app.rag.embeddings import EMBEDDING_DIM
from app.rag.ingest import init_db


@pytest.fixture
def kb_store() -> TicketStore:
    """Ticket and KB tables in a throwaway schema (pgvector's type stays reachable in public)."""
    schema = f"test_p9_{uuid.uuid4().hex[:8]}"
    url = get_settings().database_url
    try:
        admin = sa.create_engine(url)
        with admin.begin() as conn:
            conn.execute(sa.text(f"CREATE SCHEMA {schema}"))
    except sa.exc.OperationalError:
        pytest.skip("local PostgreSQL not running")
    engine = sa.create_engine(url, connect_args={"options": f"-csearch_path={schema},public"})
    init_db(engine)
    store = TicketStore(engine)
    store.init_schema()
    yield store
    engine.dispose()
    with admin.begin() as conn:
        conn.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))


def fake_embed(texts: list[str]) -> list[list[float]]:
    return [[0.01] * EMBEDDING_DIM for _ in texts]


def replied(store: TicketStore, kb: bool = True, key: str = "conv-1:offer") -> str:
    ref = store.create(NewTicket(idempotency_key=key, conversation_id="conv-12345678", user_login="test_actif",
                                 role="salesman", reason="unanswerable", seller_message="ma vente est bloquée en signature",
                                 question="Vente bloquée en signature électronique ?", ai_summary="Résumé."))["ref"]
    store.reply(ref, "Pour M. Dupont : rafraîchissez la page, puis reprenez le contrat.", "bo.venom", propose_kb=kb)
    return ref


def approve(store: TicketStore, candidate_id: int) -> dict[str, Any]:
    return store.review(candidate_id, "APPROVED", "bo.relecteur",
                        "Que faire si une vente reste bloquée à l'étape de signature électronique ?",
                        "Rafraîchir la page, puis reprendre le contrat en cours sans en créer un nouveau.",
                        on_approve=lambda conn, c: knowledge.add_to_kb(conn, c, fake_embed))


def faq_rows(store: TicketStore) -> list[Any]:
    with store.engine.connect() as conn:
        return conn.execute(sa.text("SELECT p.source_file, p.content, p.metadata, COUNT(c.id) AS children "
                                    "FROM kb_parents p JOIN kb_children c ON c.parent_id = p.id "
                                    "WHERE p.metadata->>'source' = 'support_faq' GROUP BY p.id")).all()


def test_only_a_ticked_reply_becomes_a_draft(kb_store: TicketStore) -> None:
    replied(kb_store, kb=False, key="a:o")
    ref = replied(kb_store, kb=True, key="b:o")
    drafts = kb_store.candidates(status="DRAFT")
    assert [c["ref"] for c in drafts] == [ref]
    assert drafts[0]["seller_question"] == "ma vente est bloquée en signature"  # the seller's own words
    assert faq_rows(kb_store) == []  # nothing searchable before a review


def test_approval_writes_the_reviewed_text_and_withdrawal_removes_it(kb_store: TicketStore) -> None:
    ref = replied(kb_store)
    candidate = kb_store.candidates(status="DRAFT")[0]
    approved = approve(kb_store, candidate["id"])
    assert approved["status"] == "APPROVED" and approved["kb_version"] == 1
    [row] = faq_rows(kb_store)
    assert row.source_file == f"FAQ back-office {ref}" and row.children >= 1
    assert "Dupont" not in row.content and "sans en créer un nouveau" in row.content  # reviewed text, not the raw reply
    assert row.metadata["ticket"] == ref and row.metadata["reviewed_by"] == "bo.relecteur"
    with pytest.raises(TicketStateError):
        approve(kb_store, candidate["id"])
    kb_store.review(candidate["id"], "WITHDRAWN", "bo.relecteur",
                    on_approve=lambda conn, c: knowledge.remove_from_kb(conn, c["id"]))
    assert faq_rows(kb_store) == []
    events = [e["kind"] for e in kb_store.get(ref)["events"]]
    assert events[-2:] == ["kb_approved", "kb_withdrawn"]


def test_failed_embedding_leaves_the_draft_unchanged(kb_store: TicketStore) -> None:
    replied(kb_store)
    candidate = kb_store.candidates(status="DRAFT")[0]

    def down(texts: list[str]) -> list[list[float]]:
        raise ConnectionError("embedding API down")

    with pytest.raises(ConnectionError):
        kb_store.review(candidate["id"], "APPROVED", "bo.relecteur", "Question générale ?", "Réponse générale.",
                        on_approve=lambda conn, c: knowledge.add_to_kb(conn, c, down))
    assert kb_store.candidate(candidate["id"])["status"] == "DRAFT" and faq_rows(kb_store) == []


def test_full_reingestion_puts_approved_entries_back(kb_store: TicketStore) -> None:
    replied(kb_store)
    approve(kb_store, kb_store.candidates(status="DRAFT")[0]["id"])
    with kb_store.engine.begin() as conn:
        conn.execute(sa.text("TRUNCATE kb_children, kb_parents RESTART IDENTITY CASCADE"))
        assert knowledge.reingest_approved(conn, fake_embed) >= 1
    assert len(faq_rows(kb_store)) == 1


def test_regression_case_uses_the_sellers_words_and_the_reviewed_answer(kb_store: TicketStore) -> None:
    ref = replied(kb_store)
    approve(kb_store, kb_store.candidates(status="DRAFT")[0]["id"])
    [case] = regression_cases(kb_store.candidates())
    assert case["id"] == f"KBF-{ref}-1" and case["tours"] == "ma vente est bloquée en signature"
    assert case["reponse_reference"].startswith("Rafraîchir la page") and case["attendu"] == "repondre"


def test_metrics_count_replies_channels_reopenings_and_knowledge(kb_store: TicketStore) -> None:
    ref = replied(kb_store)
    kb_store.add_event(ref, "delivered", "system", {"channel": "email", "reply_no": 1})
    kb_store.reopen(ref, "test_actif", "toujours bloqué")
    m = kb_store.metrics()
    assert m["tickets"] == 1 and m["by_reason"] == {"unanswerable": 1} and m["by_status"] == {"OPEN": 1}
    assert m["first_reply_minutes"]["answered"] == 1 and m["delivered"] == {"email": 1}
    assert m["reopen_rate"] == 1.0 and m["knowledge"] == {"DRAFT": 1}


def test_personal_data_blocks_an_approval() -> None:
    check_no_personal_data("Rafraîchir la page.", "Reprendre le contrat P-48213.")
    with pytest.raises(PersonalDataError):
        check_no_personal_data("Appeler le client au 06 12 34 56 78.")


def test_source_name_of_a_second_reply() -> None:
    assert source_name({"ref": "VN-1007", "reply_no": 1}) == "FAQ back-office VN-1007"
    assert source_name({"ref": "VN-1007", "reply_no": 2}) == "FAQ back-office VN-1007-2"


def test_review_and_metrics_are_back_office_only() -> None:
    from fastapi.testclient import TestClient

    from app.api.main import app
    from tests.test_p7_escalation import auth

    app.state.graph = object()  # no real graph, no outbox worker: the requests stop at the role check
    try:
        _check_roles(TestClient(app), auth)
    finally:
        del app.state.graph


def _check_roles(client: Any, auth: Any) -> None:
    for path in ("/bo/api/kb", "/bo/api/metrics"):
        assert client.get(path, headers=auth()).status_code == 403
    assert client.post("/bo/api/kb/1/approve", json={"question": "Question ?", "answer": "Réponse."},
                       headers=auth("sophie.bernard", "manager")).status_code == 403
    assert client.post("/bo/api/kb/1/withdraw", headers=auth()).status_code == 403
