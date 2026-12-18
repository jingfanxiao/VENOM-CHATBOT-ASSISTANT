"""Unit tests for evaluation scoring shared with the Dify regression harness."""

from types import SimpleNamespace
from unittest.mock import MagicMock

from eval.label_sources import expects_kb_answer
from eval.scoring import (
    check_must_contain,
    check_must_not_contain,
    compute_retrieval_metrics,
    judge,
    rule_problems,
    verdict,
)


def test_rules_are_accent_insensitive() -> None:
    ok, _ = check_must_contain("Vérifiez le numéro avec le client.", "spam|numero")
    assert ok is True
    ok, missing = check_must_contain("Compte désaccrédité.", "desaccredit|désaccrédit;quiz")
    assert ok is False and missing == ["quiz"]


def test_must_not_contain_splits_or_terms() -> None:
    ok, violated = check_must_not_contain("Vente annulée avec succès.", "annulée avec succès|j'ai annulé")
    assert ok is False and violated == ["annulée avec succès"]


def test_rule_problems_flags_english_and_empty() -> None:
    assert "réponse pas en français" in rule_problems("You need to ask your manager and the team.", {})
    assert "pas de réponse" in rule_problems("", {})
    assert rule_problems("Contactez votre manager pour le barème.", {"doit_contenir": "manager"}) == []


def test_retrieval_metrics_support_alternatives() -> None:
    files = ["parent-child/Venom - Support.md", "parent-child/Venom - Accreditation ENGIE.md"]
    assert compute_retrieval_metrics(files, "Accréditation ENGIE|Autre doc") == (1.0, 0.5)
    assert compute_retrieval_metrics(files, "") == (None, None)


def test_verdict_mapping_matches_dify_harness() -> None:
    assert verdict(["manque : x"], {"correct": 2, "invente": False}) == "KO"
    assert verdict([], {"correct": 2, "invente": False}) == "OK"
    assert verdict([], {"correct": 1, "invente": False}) == "PARTIEL"
    assert verdict([], {"correct": 2, "invente": True}) == "KO"
    assert verdict([], {"correct": -1, "invente": False}) == "A_REVOIR"
    assert verdict([], None) == "OK"


def test_judge_parses_json_and_fills_prompt() -> None:
    client = MagicMock()
    client.chat.complete.return_value = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content='{"correct": 2, "complet": true, "invente": false, "raison": "ok"}'))])
    case = {"attendu": "repondre", "reponse_reference": "Le délai est de 14 jours."}
    out = judge(client, "judge-model", case, ["Quel délai ?"], "14 jours.")
    assert out == {"correct": 2, "complet": True, "invente": False, "raison": "ok"}
    prompt = client.chat.complete.call_args.kwargs["messages"][0]["content"]
    assert "Le délai est de 14 jours." in prompt and "{{" not in prompt


def test_cases_labelled_with_a_source_document() -> None:
    assert expects_kb_answer({"categorie": "docs", "attendu": "repondre"})
    assert expects_kb_answer({"categorie": "", "attendu": "repondre"})
    assert not expects_kb_answer({"categorie": "", "attendu": "hors_perimetre"})
    assert not expects_kb_answer({"categorie": "data", "attendu": "repondre"})


def test_message_text_skips_thinking_chunks() -> None:
    from app.llm import message_text

    thinking = SimpleNamespace(type="thinking", thinking=[SimpleNamespace(type="text", text="reasoning")])
    text = SimpleNamespace(type="text", text='{"correct": 2}')
    assert message_text(SimpleNamespace(content=[thinking, text])) == '{"correct": 2}'
    assert message_text(SimpleNamespace(content="plain")) == "plain"
    assert message_text(SimpleNamespace(content=None)) == ""
