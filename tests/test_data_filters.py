"""Data skill: a filter in the question is applied in code, or the reply says it was not."""

from unittest.mock import MagicMock

import pytest

import app.nodes.answer_data as answer_data_module
from app.nodes.extract import DataQuery
from app.policy import fixed_reply
from app.tools.dates import resolve_period
from app.tools.format import filter_energie, format_sales
from tests.test_p4_crm import DAT01_RESULT, TODAY

NOVEMBER = resolve_period(TODAY, month=11, year=2026)


def test_elec_filter_counts_only_elec_and_mentions_dual() -> None:
    text = format_sales(filter_energie(DAT01_RESULT, "elec"), NOVEMBER, team=False, statut=None, energie="elec")
    assert text.startswith("Vous avez 1 vente Elec en novembre 2026")
    assert "Dual, signée" not in text  # the Dual sale is not listed as an Elec sale
    assert text.endswith("Non comptée ici : 1 vente Dual (électricité + gaz).")


def test_energy_filter_recomputes_counts_from_kept_sales() -> None:
    gaz = filter_energie(DAT01_RESULT, "gaz")
    assert gaz["resume"]["total"] == 0 and gaz["par_vendeur"] == []
    text = format_sales(gaz, NOVEMBER, team=False, statut=None, energie="gaz")
    assert text.startswith("Aucune vente Gaz n'est enregistrée pour vous du 01/11/2026 au 30/11/2026.")


def test_unsupported_filter_is_said_not_dropped() -> None:
    text = format_sales(DAT01_RESULT, NOVEMBER, team=False, statut=None, non_gere="option Assurance Facture")
    assert text.startswith("Je ne peux pas filtrer par « option Assurance Facture »")
    assert "Vous avez 2 ventes en novembre 2026" in text


@pytest.fixture
def crm(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    monkeypatch.setattr(answer_data_module, "get_crm", lambda: client)
    monkeypatch.setattr(answer_data_module, "today", lambda: TODAY)
    return client


def test_energy_filter_on_a_truncated_list_is_refused(crm: MagicMock, monkeypatch: pytest.MonkeyPatch) -> None:
    crm.get_sales.return_value = {**DAT01_RESULT, "tronque": True}
    monkeypatch.setattr(answer_data_module, "extract_data_query",
                        lambda text: DataQuery(month=11, year=2026, energie="elec"))
    out = answer_data_module.answer_data("x", {"role": "salesman"}, "token")
    assert out["answer"] == fixed_reply("data_filter_truncated")
