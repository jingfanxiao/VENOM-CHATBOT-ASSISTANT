"""Dated documents (challenges, boost weeks): left out once finished, labelled when shown."""

import datetime as dt
import json
from pathlib import Path
from typing import Any

from app.agent.tools import ToolContext, run_tool, validity_note
from app.rag.ingest import load_validity
from app.rag.rerank import RetrievedDocument

TODAY = dt.date(2026, 12, 17)
NOEL = {"valid_from": "2026-12-01", "valid_until": "2026-12-15"}


def test_validity_config_is_read_as_iso_dates(tmp_path: Path) -> None:
    path = tmp_path / "v.yaml"
    path.write_text('"Challenge de Noel.md": {from: 2026-12-01, until: 2026-12-15}\n"Sans fin.md": {from: 2027-01-01}\n')
    assert load_validity(path) == {"Challenge de Noel.md": NOEL, "Sans fin.md": {"valid_from": "2027-01-01"}}
    assert load_validity(tmp_path / "missing.yaml") == {}


def test_the_repository_config_parses() -> None:
    assert "Challenge de Noel 2026 (1-15 decembre).md" in load_validity()


def test_validity_note() -> None:
    assert validity_note({}, TODAY) == ""
    assert validity_note(NOEL, TODAY) == "finished on 15/12/2026 (valid from 01/12/2026)"
    assert validity_note(NOEL, dt.date(2026, 12, 10)) == "current, valid until 15/12/2026"
    assert validity_note({"valid_from": "2027-01-05", "valid_until": "2027-01-31"}, TODAY) == \
        "upcoming, valid from 05/01/2027 to 31/01/2027"


class DatedRetriever:
    def __init__(self) -> None:
        self.current_on: list[Any] = []

    def retrieve(self, query: str, top_k: int = 8, current_on: Any = None) -> list[RetrievedDocument]:
        self.current_on.append(current_on)
        docs = [RetrievedDocument(parent_id=1, source_file="parent-child/Regles.md", content="Règle permanente.",
                                  score=0.9)]
        if current_on is None:  # the past is asked for: the finished challenge comes back
            docs.append(RetrievedDocument(parent_id=2, source_file="parent-child/Noel.md", content="Challenge de Noël.",
                                          score=0.8, metadata=dict(NOEL)))
        return docs


def test_search_leaves_out_finished_documents_unless_the_past_is_asked() -> None:
    retriever = DatedRetriever()
    ctx = ToolContext(token="t", role="salesman", today=TODAY, retriever=retriever)
    now = json.loads(run_tool("search_kb", {"query": "quel challenge en ce moment ?"}, ctx))
    assert retriever.current_on[-1] == TODAY and "periods" not in now
    past = json.loads(run_tool("search_kb", {"query": "le challenge de Noël", "include_past": True}, ctx))
    assert retriever.current_on[-1] is None
    assert past["periods"] == {"K2": "finished on 15/12/2026 (valid from 01/12/2026)"}
    assert ctx.notes == ["finished on 15/12/2026 (valid from 01/12/2026)"]  # its dates may be written


# --- challenge prizes are not pay (business decision 2026-12-17) ---------------------------

def test_challenge_prize_amounts_pass_the_output_guard() -> None:
    from app.nodes.guard import check_output

    noel = "Des Wonderbox à gagner : jusqu'à 300 € de Wonderbox à gagner pour chaque challenge."
    assert check_output(noel) == (noel, [])
    ranking = "Récompenses du challenge Halloween :\n- Top 1 à 3 : 500 euros\n- Top 4 à 7 : 300 euros"
    assert check_output(ranking) == (ranking, [])  # the amount lines name no prize themselves


def test_pay_amounts_stay_blocked_even_next_to_a_challenge() -> None:
    from app.nodes.guard import check_output

    assert check_output("Vous touchez 45 € par vente Dual.")[1] == ["euro_amount"]
    mixed = "Pour le challenge, votre commission est de 45 € par vente."
    assert check_output(mixed)[1] == ["euro_amount"]


def test_a_prize_question_is_not_a_compensation_question() -> None:
    from app.policy import turn_rules

    assert "compensation" not in turn_rules("Combien je gagne au challenge de Noël ?")["constraints"]
    assert "compensation" in turn_rules("Combien je gagne par vente ?")["constraints"]
    assert "compensation" in turn_rules("Combien je gagne de commission au challenge ?")["constraints"]


# --- the customer's price is product information (business decision 2026-12-18) ------------

def test_customer_price_passes_the_output_guard() -> None:
    from app.nodes.guard import check_output

    af = ("L'Assurance Facture coûte 5 € TTC par mois au client, soit 60 € TTC par an. "
          "Rappelez que le service n'est pas obligatoire.")
    assert check_output(af) == (af, [])
    ceiling = "Plafond de prise en charge : 5 000 €."
    assert check_output(ceiling) == (ceiling, [])


def test_seller_earnings_stay_blocked_even_next_to_the_customer() -> None:
    from app.nodes.guard import check_output

    for text in ("Pour chaque Assurance Facture vendue au client, vous touchez 15 €.",
                 "La commission sur une vente au client est de 45 €.",
                 "Vous gagnez 20 € de prime par client signé.",
                 "Une vente Dual rapporte 45 €."):
        assert check_output(text)[1] == ["euro_amount"], text
