"""Verbatim quote check and the evaluation's rule checkers."""

from app.rag.grounding import quote_in_passage
from eval.run_eval import gate_metrics
from eval.scoring import (
    check_must_contain,
    check_must_not_contain,
    compute_retrieval_metrics,
)


def test_quote_in_passage_normalizes_and_checks_each_part() -> None:
    passage = "Le PDL est indiqué sur la facture ENEDIS du client."
    assert quote_in_passage("indique sur la FACTURE enedis", passage)  # accents, case, punctuation
    assert not quote_in_passage("PDL", passage)  # too short to prove anything
    # an ellipsis joins two parts of the same passage; each part must be found
    assert quote_in_passage("Le PDL est indiqué [...] la facture ENEDIS du client", passage)
    assert quote_in_passage("Le PDL est indiqué … facture ENEDIS du client", passage)
    assert not quote_in_passage("Le PDL est indiqué [...] sur le contrat ENGIE signé", passage)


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
