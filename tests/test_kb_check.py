"""Judge stage 2: an "invented" flag is lifted only when code finds the evidence in the KB."""

import json
from types import SimpleNamespace

from eval.kb_check import GroundedJudge, KBChecker, clean_evidence, evidence_in_passages

PASSAGE = "Le délai de rétractation est de 14 jours calendaires à compter de la signature du contrat."


class FakeRetriever:
    def retrieve(self, query: str, top_k: int = 8) -> list:
        return [SimpleNamespace(content=PASSAGE, source_file="kb/Retractation.md")]


class FakeClient:
    def __init__(self, claims: list[dict]) -> None:
        self.calls = 0
        content = json.dumps({"affirmations": claims})
        self.chat = SimpleNamespace(complete=self._complete)
        self._response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])

    def _complete(self, **kwargs):
        self.calls += 1
        return self._response


def checker(claims: list[dict]) -> KBChecker:
    return KBChecker(FakeClient(claims), "m", FakeRetriever(), cache_path=None)


def judge(invente: bool, correct: int = 1):
    return lambda case, questions, answer: {"correct": correct, "invente": invente, "raison": "r"}


CASE = {"id": "T1", "reponse_reference": "14 jours."}


def test_clean_evidence_drops_quotes_and_source_names() -> None:
    assert clean_evidence("« à compter de la signature du contrat (Venom - Suivi des contrats ENGIE) »") == \
        "à compter de la signature du contrat"
    assert clean_evidence("« 14 jours calendaires » — extrait Retractation") == "14 jours calendaires"
    assert evidence_in_passages("« 14 jours calendaires [...] signature du contrat »", [PASSAGE])


def test_supported_extra_detail_lifts_the_invented_flag() -> None:
    claims = [{"affirmation": "à compter de la signature", "statut": "soutenu",
               "preuve": "« à compter de la signature du contrat »"}]
    grounded = GroundedJudge(judge(invente=True), checker(claims))
    result = grounded(CASE, ["Délai ?"], "14 jours à compter de la signature.")
    assert result["invente"] is False and result["invente_reference"] is True
    assert result["verif_base"] == "ajout_soutenu" and grounded.rescued == 1


def test_model_says_supported_but_quote_is_not_in_the_kb() -> None:
    claims = [{"affirmation": "délai prolongé de 7 jours", "statut": "soutenu",
               "preuve": "le délai est prolongé de sept jours ouvrés"}]
    result = GroundedJudge(judge(invente=True), checker(claims))(CASE, ["Délai ?"], "...")
    assert result["invente"] is True and result["verif_base"] == "invention_reelle"
    assert "7 jours" in result["non_soutenu"]


def test_no_check_when_the_judge_found_no_invention() -> None:
    kb = checker([])
    result = GroundedJudge(judge(invente=False, correct=2), kb)(CASE, ["Délai ?"], "14 jours.")
    assert kb.client.calls == 0 and result["verif_base"] == ""


class QueryRetriever:
    """Returns the status passage only when searched with the claim itself."""

    STATUS = "Annulation partielle : le contrat était un Dual, mais le client a supprimé une énergie."

    def retrieve(self, query: str, top_k: int = 8) -> list:
        docs = [SimpleNamespace(content=PASSAGE, source_file="kb/Retractation.md")]
        if query.startswith("Annulation partielle"):
            docs.append(SimpleNamespace(content=self.STATUS, source_file="kb/Statuts.md"))
        return docs


class SequenceClient(FakeClient):
    def __init__(self, *answers: list[dict]) -> None:
        super().__init__([])
        self._answers = [json.dumps({"affirmations": a}) for a in answers]

    def _complete(self, **kwargs):
        content = self._answers[min(self.calls, len(self._answers) - 1)]
        self.calls += 1
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def test_unsupported_claim_is_searched_again_on_its_own() -> None:
    claim = "Annulation partielle : un Dual dont le client a supprimé une énergie"
    first = [{"affirmation": claim, "statut": "non_soutenu", "preuve": ""}]
    second = [{"affirmation": claim, "statut": "soutenu", "preuve": "le client a supprimé une énergie"}]
    kb = KBChecker(SequenceClient(first, second), "m", QueryRetriever(), cache_path=None)
    result = GroundedJudge(judge(invente=True), kb)(CASE, ["Statut ?"], "Le statut est : Annulation partielle.")
    assert kb.client.calls == 2 and result["invente"] is False and result["verif_base"] == "ajout_soutenu"


def test_crm_details_of_data_answers_are_not_checked_in_the_kb() -> None:
    kb = checker([])
    case = dict(CASE, categorie="data")
    result = GroundedJudge(judge(invente=True, correct=2), kb)(case, ["Mes ventes ?"], "3 ventes : ...")
    assert kb.client.calls == 0 and result["invente"] is False and result["verif_base"] == "donnees_crm"


STATUTS = ("Une vente peut être « Validé » dans la colonne Statut (le call a validé) et encore "
           "« En attente » dans la colonne Statut SBB (ENGIE n'a pas fini son contrôle).")
LEXIQUE = "Partner Co (aussi appelé Partner Community ENGIE) : outil de souscription ENGIE en vente directe."


def test_near_verbatim_quote_that_drops_a_parenthesis_is_found() -> None:
    quote = "Une vente peut être « Validé » dans la colonne Statut et encore « En attente » dans la colonne Statut SBB."
    assert evidence_in_passages(quote, [STATUTS])


def test_quote_joined_from_two_passages_is_found() -> None:
    quote = "dans la colonne Statut (le call a validé) [...] aussi appelé Partner Community ENGIE"
    assert evidence_in_passages(quote, [STATUTS, LEXIQUE])


def test_unrelated_or_scattered_quote_is_still_rejected() -> None:
    assert not evidence_in_passages("le vendeur peut modifier la vente après le Welcome Call", [STATUTS, LEXIQUE])
    # the same words, but far apart in the passage, are no evidence
    assert not evidence_in_passages("vente Statut call ENGIE contrôle colonne", [STATUTS])


def test_cached_result_is_checked_again_with_the_current_rule(tmp_path) -> None:
    cache = tmp_path / "kb.jsonl"
    claims = [{"affirmation": "deux colonnes", "statut": "soutenu",
               "preuve": "« Validé » dans la colonne Statut et encore « En attente » dans la colonne Statut SBB"}]

    class Retriever:
        def retrieve(self, query: str, top_k: int = 8) -> list:
            return [SimpleNamespace(content=STATUTS, source_file="kb/Suivi.md")]

    first = KBChecker(FakeClient(claims), "m", Retriever(), cache_path=cache)
    assert first.check(CASE, ["Statut ?"], "...")["classe"] == "ajout_soutenu"
    # an entry written by the older, strict rule: the model's "soutenu" was turned down
    line = json.loads(cache.read_text().splitlines()[0])
    line["result"]["claims"][0].update(statut="non_soutenu", preuve_introuvable=True)
    line["result"]["classe"] = "invention_reelle"
    cache.write_text(json.dumps(line) + "\n")
    client = FakeClient([])
    again = KBChecker(client, "m", Retriever(), cache_path=cache).check(CASE, ["Statut ?"], "...")
    assert again["classe"] == "ajout_soutenu" and client.calls == 0


def test_a_parenthesis_of_the_passage_is_not_taken_for_a_source_name() -> None:
    quote = "**Partner Co** (aussi appelé **Partner Community ENGIE**)"
    assert clean_evidence(quote) == quote
    assert evidence_in_passages(quote, ["- **Partner Co** (aussi appelé **Partner Community ENGIE**) : outil."])
    assert clean_evidence("« délai de 14 jours » (Venom - Suivi des contrats ENGIE)") == "délai de 14 jours"
    assert clean_evidence("délai de 14 jours (05 Engie - Facturation.md)") == "délai de 14 jours"
