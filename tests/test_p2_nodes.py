"""Unit tests for P2 contextualize, docs_skill, and eval rule checkers."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from app.nodes.answer_docs import UNANSWERABLE_REPLY, answer_docs
from app.nodes.rewrite import contextualize_query
from app.rag.rerank import RetrievedDocument
from eval.run_eval import (
    check_must_contain,
    check_must_not_contain,
    compute_retrieval_metrics,
)


def _mock_chat_client(content: str) -> MagicMock:
    client = MagicMock()
    client.chat.complete.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))]
    )
    return client


def test_contextualize_skips_llm_without_history() -> None:
    """First-turn queries should return unchanged without calling the LLM."""
    client = _mock_chat_client("{}")
    res = contextualize_query("Quelles sont les règles FCC ?", history=[], client=client)
    assert res.standalone_query == "Quelles sont les règles FCC ?"
    assert res.is_followup is False
    client.chat.complete.assert_not_called()


def test_contextualize_rewrites_followup() -> None:
    """Follow-up queries should parse structured JSON output."""
    client = _mock_chat_client(
        '{"standalone_query": "Quel est le délai pour le gaz ?", "is_followup": true}'
    )
    history = [{"role": "user", "content": "Quel est le délai de rétractation ?"}]
    res = contextualize_query("Et pour le gaz ?", history=history, client=client)
    assert res.is_followup is True
    assert "gaz" in res.standalone_query


def test_answer_docs_returns_unanswerable_when_empty() -> None:
    """Empty retrieval should return the standard refusal without calling the LLM."""
    retriever = MagicMock()
    retriever.retrieve.return_value = []
    client = _mock_chat_client("should not be called")

    res = answer_docs("Question inconnue", retriever=retriever, client=client)
    assert res["answerable"] is False
    assert res["answer"] == UNANSWERABLE_REPLY
    client.chat.complete.assert_not_called()


def test_answer_docs_generates_with_sources() -> None:
    """Valid retrieval should invoke Mistral medium and return serialized docs."""
    retriever = MagicMock()
    retriever.retrieve.return_value = [
        RetrievedDocument(
            parent_id=1,
            source_file="parent-child/FCC.pdf",
            content="Règle FCC : vérifier le RIB.",
            score=0.032,
            metadata={"matched_sources": ["vector", "fts"]},
        )
    ]
    client = _mock_chat_client("Vérifiez le RIB.\n\nSources : parent-child/FCC.pdf")

    res = answer_docs("Règles FCC ?", top_k=8, retriever=retriever, client=client)
    assert res["answerable"] is True
    assert "RIB" in res["answer"]
    assert res["retrieved_docs"][0]["source_file"] == "parent-child/FCC.pdf"


def test_eval_rule_checkers_and_metrics() -> None:
    """Verify AND/OR rule parsing, negative checks, and Hit@K / MRR."""
    ok, missing = check_must_contain("Le délai est de 14 jours.", "14 jours;délai|rétractation")
    assert ok is True and missing == []

    ok_neg, violated = check_must_not_contain("La prime est de 50 €", "€;commission")
    assert ok_neg is False and violated == ["€"]

    hit, rr = compute_retrieval_metrics(["a.md", "ZONES AUTORISEES.pdf"], "ZONES AUTORISEES")
    assert hit == 1.0 and rr == 0.5
