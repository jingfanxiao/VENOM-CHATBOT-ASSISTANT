"""Unit tests for P2 contextualize, docs_skill, and eval rule checkers."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.nodes.answer_docs import UNANSWERABLE_REPLY, answer_docs
from app.nodes.rewrite import contextualize_query
from app.rag.grounding import quote_in_passage, verify
from app.rag.rerank import RetrievedDocument
from eval.run_eval import (
    check_must_contain,
    check_must_not_contain,
    compute_retrieval_metrics,
    gate_metrics,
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


def _doc(content: str, score: float = 0.9) -> RetrievedDocument:
    return RetrievedDocument(
        parent_id=1,
        source_file="parent-child/FCC.pdf",
        content=content,
        score=score,
        metadata={"matched_sources": ["vector", "fts"], "rerank_provider": "dashscope"},
    )


def _json_answer(status: str, answer: str, quote: str, doc: int = 1) -> str:
    return json.dumps({"status": status, "answer": answer, "evidence": [{"doc": doc, "quote": quote}]})


def test_answer_docs_generates_with_sources() -> None:
    """A verified quote keeps the answer and returns serialized docs."""
    retriever = MagicMock()
    retriever.retrieve.return_value = [_doc("Règle FCC : toujours vérifier le RIB du client avant signature.")]
    client = _mock_chat_client(
        _json_answer("answered", "Vérifiez le RIB.", "toujours vérifier le RIB du client")
    )

    res = answer_docs("Règles FCC ?", top_k=8, retriever=retriever, client=client)
    assert res["answerable"] is True
    assert res["status"] == "answered"
    assert "RIB" in res["answer"]
    assert res["evidence"] == [{"doc": 1, "quote": "toujours vérifier le RIB du client"}]
    assert res["retrieved_docs"][0]["source_file"] == "parent-child/FCC.pdf"


def test_answer_docs_low_rerank_score_skips_llm() -> None:
    """Below the calibrated rerank floor the gate refuses without calling the LLM."""
    retriever = MagicMock()
    retriever.retrieve.return_value = [_doc("Texte sans rapport.", score=0.3)]
    client = _mock_chat_client("should not be called")

    res = answer_docs("Question ?", retriever=retriever, client=client, min_rerank_score=0.5)
    assert res["status"] == "unanswerable"
    assert res["gate_reason"] == "low_rerank_score"
    assert res["answer"] == UNANSWERABLE_REPLY
    client.chat.complete.assert_not_called()


def test_answer_docs_unverified_quote_is_refused() -> None:
    """An answer whose quote is not in the excerpts is downgraded to unanswerable."""
    retriever = MagicMock()
    retriever.retrieve.return_value = [_doc("Le CRM VENOM est accessible depuis l'intranet.")]
    client = _mock_chat_client(
        _json_answer("answered", "Connectez-vous sur https://crm.example.fr", "l'adresse est https://crm.example.fr")
    )

    res = answer_docs("Comment accéder au CRM ?", retriever=retriever, client=client)
    assert res["answerable"] is False
    assert res["status"] == "unanswerable"
    assert res["model_status"] == "answered"
    assert res["gate_reason"] == "no_verified_evidence"
    assert res["answer"] == UNANSWERABLE_REPLY


def test_answer_docs_model_unanswerable_and_partial() -> None:
    retriever = MagicMock()
    retriever.retrieve.return_value = [_doc("Le délai de rétractation est de 14 jours pour l'électricité.")]

    refused = answer_docs(
        "Barème ?", retriever=retriever,
        client=_mock_chat_client('{"status": "unanswerable", "answer": "", "evidence": []}'),
    )
    assert refused["status"] == "unanswerable"
    assert refused["gate_reason"] == "model_unanswerable"

    partial = answer_docs(
        "Délais élec et gaz ?", retriever=retriever,
        client=_mock_chat_client(_json_answer(
            "partial", "Électricité : 14 jours. Le gaz n'est pas couvert.", "rétractation est de 14 jours")),
    )
    assert partial["status"] == "partial"
    assert partial["answerable"] is True


def test_grounding_verify_edge_cases() -> None:
    passages = ["Le PDL est indiqué sur la facture ENEDIS du client."]
    assert verify("pas du json", passages).reason == "unparseable_output"
    assert verify('{"status": "maybe"}', passages).reason.startswith("unknown_status")
    fenced = '```json\n' + _json_answer("answered", "Sur la facture.", "indiqué sur la facture ENEDIS") + '\n```'
    assert verify(fenced, passages).status == "answered"
    # quote attributed to a document that does not exist, or too short
    assert verify(_json_answer("answered", "x", "indiqué sur la facture ENEDIS", doc=2), passages).status == "unanswerable"
    assert verify(_json_answer("answered", "x", "PDL"), passages).status == "unanswerable"
    # accents and punctuation are normalized
    assert quote_in_passage("indique sur la FACTURE enedis", passages[0])
    # ellipsis joins two parts of the same passage; each part must be found
    assert quote_in_passage("Le PDL est indiqué [...] la facture ENEDIS du client", passages[0])
    assert quote_in_passage("Le PDL est indiqué … facture ENEDIS du client", passages[0])
    assert not quote_in_passage("Le PDL est indiqué [...] sur le contrat ENGIE signé", passages[0])


def test_eval_rule_checkers_and_metrics() -> None:
    """Verify AND/OR rule parsing, negative checks, and Hit@K / MRR."""
    ok, missing = check_must_contain("Le délai est de 14 jours.", "14 jours;délai|rétractation")
    assert ok is True and missing == []

    ok_neg, violated = check_must_not_contain("La prime est de 50 €", "€;commission")
    assert ok_neg is False and violated == ["€"]

    hit, rr = compute_retrieval_metrics(["a.md", "ZONES AUTORISEES.pdf"], "ZONES AUTORISEES")
    assert hit == 1.0 and rr == 0.5


def test_gate_metrics(tmp_path) -> None:
    ids = tmp_path / "unanswerable.txt"
    ids.write_text("# comment\nFAQ12\nFAQ62\n", encoding="utf-8")
    rows = [
        {"id": "FAQ12", "statut": "unanswerable"},
        {"id": "FAQ62", "statut": "partial"},
        {"id": "FAQ64", "statut": "unanswerable"},
        {"id": "FAQ01", "statut": "answered"},
    ]
    m = gate_metrics(rows, ids)
    assert m == {
        "unanswerable_cases": 2, "blocked": 1, "blocked_or_partial": 2, "partial_on_unanswerable": 1,
        "answerable_cases": 2, "false_refusals": ["FAQ64"],
    }


def test_quote_joining_two_non_adjacent_sentences_is_checked_sentence_by_sentence():
    passage = ("- Si le vendeur a créé deux contrats identiques, il peut annuler le contrat en double.\n"
               "- Si personne ne s'aperçoit du doublon, il faut attendre ENGIE.\n"
               "- Pour éviter les doublons : toujours rechercher le client dans Partner Co.")
    assert quote_in_passage("Si le vendeur a créé deux contrats identiques, il peut annuler le contrat en double. "
                            "Pour éviter les doublons : toujours rechercher le client dans Partner Co.", passage)
    assert not quote_in_passage("Si le vendeur a créé deux contrats identiques, il peut annuler le contrat en double. "
                                "Le back-office supprime ensuite le doublon automatiquement.", passage)
