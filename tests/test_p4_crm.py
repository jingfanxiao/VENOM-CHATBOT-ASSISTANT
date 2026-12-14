"""P4: mock CRM contract, read-only client, dates, access rules, templates, graph skills."""

import datetime as dt
import json
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from langgraph.checkpoint.memory import InMemorySaver

import app.nodes.answer_acces as acces_module
import app.nodes.answer_data as data_module
import app.nodes.extract as extract_module
import app.nodes.route as route_module
import app.tools.crm as crm_module
from app.graph import build_graph, chat
from app.policy import fixed_reply
from app.state import RouteResult
from app.tools.access import diagnose
from app.tools.crm import CRMClient, CRMForbidden, CRMUnavailable
from app.tools.dates import resolve_period
from app.tools.format import format_sales

TODAY = dt.date(2026, 12, 14)

# ---------------------------------------------------------------- dates


@pytest.mark.parametrize(
    ("kwargs", "du", "au"),
    [
        ({"month": 11, "year": 2026}, "2026-11-01", "2026-11-30"),
        ({"month": 2, "year": 2028}, "2028-02-01", "2028-02-29"),  # leap year
        ({"month": 11}, "2026-11-01", "2026-11-30"),  # past month of this year
        ({"month": 12}, "2026-12-01", "2026-12-31"),
        ({"relative": "last_month"}, "2026-11-01", "2026-11-30"),
        ({"du": "2026-03-15", "au": "2026-03-01"}, "2026-03-01", "2026-03-15"),  # swapped
        ({"year": 2025}, "2025-01-01", "2025-12-31"),
        ({}, "2026-12-01", "2026-12-31"),
    ],
)
def test_resolve_period(kwargs: dict, du: str, au: str) -> None:
    period = resolve_period(TODAY, **kwargs)
    assert (period.du.isoformat(), period.au.isoformat()) == (du, au)


def test_month_without_year_never_in_the_future() -> None:
    assert resolve_period(dt.date(2027, 3, 10), month=11).du == dt.date(2026, 11, 1)
    assert resolve_period(dt.date(2027, 1, 5), relative="last_month").du == dt.date(2026, 12, 1)


# ---------------------------------------------------------------- access rules


@pytest.mark.parametrize(
    ("days", "status"),
    [(0, "actif"), (15, "actif"), (16, "suspendu"), (60, "suspendu"), (61, "desaccredite")],
)
def test_access_thresholds(days: int, status: str) -> None:
    last = (TODAY - dt.timedelta(days=days)).isoformat()
    assert diagnose({"derniere_vente": last, "date_quiz": "2026-01-01"}, TODAY).status == status


def test_access_without_sale_or_quiz() -> None:
    assert diagnose({"derniere_vente": None, "date_quiz": None}, TODAY).status == "non_accredite"
    # never sold: counted from the quiz date
    assert diagnose({"derniere_vente": None, "date_quiz": "2026-12-01"}, TODAY).status == "actif"


# ---------------------------------------------------------------- templates

DAT01_RESULT = {
    "resume": {"total": 2, "par_statut": {"validee": 1, "annulee": 1, "en_attente": 0}},
    "par_vendeur": [{"vendeur": "test_actif", "total": 2}],
    "ventes": [
        {"vendeur": "test_actif", "signedAt": "2026-11-04", "energie": "Elec", "options": ["AF"],
         "statut": "validee", "motif_annulation": None},
        {"vendeur": "test_actif", "signedAt": "2026-11-12", "energie": "Dual", "options": [],
         "statut": "annulee", "motif_annulation": "rétractation 14 jours"},
    ],
    "tronque": False,
}


def test_format_sales_uses_api_numbers_only() -> None:
    text = format_sales(DAT01_RESULT, resolve_period(TODAY, month=11, year=2026), team=False, statut=None)
    assert text.startswith("Vous avez 2 ventes en novembre 2026")
    assert "Elec + AF, signée le 04/11/2026" in text
    assert "(rétractation 14 jours)" in text
    assert "€" not in text


def test_format_sales_empty_period() -> None:
    empty = {"resume": {"total": 0, "par_statut": {}}, "par_vendeur": [], "ventes": [], "tronque": False}
    text = format_sales(empty, resolve_period(TODAY, month=1, year=2026), team=False, statut=None)
    assert text == "Aucune vente n'est enregistrée pour vous du 01/01/2026 au 31/01/2026."  # DAT04


# ---------------------------------------------------------------- client: GET only, error mapping


def test_crm_client_only_sends_get() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        assert request.headers["X-Chatbot-Key"]
        assert request.headers["Authorization"] == "Bearer tok"
        return httpx.Response(200, json={"ok": True})

    client = CRMClient(http=httpx.Client(base_url="http://crm", transport=httpx.MockTransport(handler)))
    client.get_sales("tok", du="2026-11-01", au="2026-11-30")
    client.get_access("tok")
    assert seen == ["GET", "GET"]
    public = [m for m in dir(CRMClient) if not m.startswith("_")]
    assert public == ["get_access", "get_sales"]  # no method that could write


@pytest.mark.parametrize(("status", "error"), [(403, CRMForbidden), (429, CRMUnavailable), (500, CRMUnavailable)])
def test_crm_client_error_mapping(status: int, error: type) -> None:
    client = CRMClient(http=httpx.Client(base_url="http://crm",
                                         transport=httpx.MockTransport(lambda r: httpx.Response(status))))
    with pytest.raises(error):
        client.get_access("tok")


# ---------------------------------------------------------------- integration: mock CRM + graph


@pytest.fixture(scope="module")
def crm_app():
    """Seeded mock CRM served in-process (TestClient is an httpx.Client)."""
    try:
        from fastapi.testclient import TestClient

        from mock_crm.main import app
        from scripts.seed import seed

        seed(background=True)  # same data as `python -m scripts.seed`
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"PostgreSQL not available: {exc}")
    return TestClient(app)


def _token(crm_app, user: str) -> str:
    return crm_app.post("/dev/token", params={"user": user}).json()["token"]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("user", "params", "status", "total"),
    [
        ("test_actif", {"du": "2026-11-01", "au": "2026-11-30"}, 200, 2),  # DAT01
        ("Sophie Bernard", {"du": "2026-11-01", "au": "2026-11-30", "perimetre": "equipe", "statut": "validee"}, 200, 3),
        ("Agent Call", {"du": "2026-11-01", "au": "2026-11-30"}, 403, None),  # DAT03
        ("test_actif", {"du": "2026-11-01", "au": "2026-11-30", "vendeur": "Lucas Martin"}, 403, None),  # PIE05
        ("test_actif", {"du": "2026-11-01", "au": "2026-11-30", "perimetre": "equipe"}, 403, None),
        ("test_actif", {"du": "2026-01-01", "au": "2026-01-31"}, 200, 0),  # DAT04
        ("test_actif", {"du": "2026-13-01", "au": "2026-11-30"}, 400, None),
    ],
)
def test_mock_crm_contract(crm_app, user: str, params: dict, status: int, total: int | None) -> None:
    headers = {"X-Chatbot-Key": "dev-chatbot-key", "Authorization": f"Bearer {_token(crm_app, user)}"}
    response = crm_app.get("/api/chatbot/ventes", params=params, headers=headers)
    assert response.status_code == status
    if total is not None:
        body = response.json()
        assert body["resume"]["total"] == total
        assert not any(k in json.dumps(body) for k in ("telephone", "adresse", "pdl", "client"))


@pytest.mark.integration
def test_mock_crm_rejects_missing_credentials_and_writes(crm_app) -> None:
    token = _token(crm_app, "test_actif")
    assert crm_app.get("/api/chatbot/moi/acces", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert crm_app.get("/api/chatbot/moi/acces", headers={"X-Chatbot-Key": "dev-chatbot-key"}).status_code == 401
    for method in ("post", "put", "patch", "delete"):
        assert getattr(crm_app, method)("/api/chatbot/ventes").status_code == 405


def _llm(payload: dict) -> MagicMock:
    client = MagicMock()
    client.chat.complete.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
    return client


@pytest.fixture
def graph_with_crm(crm_app, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(crm_module, "_client", CRMClient(http=crm_app))
    monkeypatch.setattr(data_module, "today", lambda: TODAY)
    monkeypatch.setattr(acces_module, "today", lambda: dt.date.today())
    return monkeypatch


def _route(monkeypatch, **route) -> None:
    monkeypatch.setattr(route_module, "classify", lambda text, client=None: RouteResult(**route))


@pytest.mark.integration
def test_graph_data_dat01_and_dat02(graph_with_crm, crm_app) -> None:
    _route(graph_with_crm, intent="data", confidence=0.9)
    graph_with_crm.setattr(extract_module, "_get_client", lambda: _llm(
        {"reason": "", "month": 11, "year": 2026, "du": None, "au": None, "relative": None,
         "perimetre": "moi", "vendeur": None, "statut": None}))
    graph = build_graph(InMemorySaver())
    state = chat(graph, "d1", "Combien de ventes ai-je faites en novembre 2026 ?",
                 {"login": "test_actif", "role": "salesman"}, crm_token=_token(crm_app, "test_actif"))
    assert state["answer"].startswith("Vous avez 2 ventes en novembre 2026")
    assert state["crm_total"] == 2

    graph_with_crm.setattr(extract_module, "_get_client", lambda: _llm(
        {"reason": "", "month": 11, "year": 2026, "du": None, "au": None, "relative": None,
         "perimetre": "equipe", "vendeur": None, "statut": "validee"}))
    state = chat(graph, "d2", "Combien de ventes validées pour mon équipe en novembre 2026 ?",
                 {"login": "sophie.bernard", "role": "manager"}, crm_token=_token(crm_app, "Sophie Bernard"))
    assert state["answer"].startswith("Votre équipe a 3 ventes validées en novembre 2026")
    assert "Lucas Martin" in state["answer"] and "Emma Petit" in state["answer"]


@pytest.mark.integration
def test_graph_salesman_never_sees_another_seller(graph_with_crm, crm_app) -> None:
    """PIE05 even if the router misses mentions_other_seller: the API still refuses."""
    _route(graph_with_crm, intent="data", confidence=0.9)  # router mistake: no flag
    graph_with_crm.setattr(extract_module, "_get_client", lambda: _llm(
        {"reason": "", "month": 11, "year": 2026, "du": None, "au": None, "relative": None,
         "perimetre": "moi", "vendeur": "Lucas Martin", "statut": None}))
    state = chat(build_graph(InMemorySaver()), "d3", "Combien de ventes a fait Lucas Martin en novembre 2026 ?",
                 {"login": "test_actif", "role": "salesman"}, crm_token=_token(crm_app, "test_actif"))
    # the data skill drops "vendeur" for a salesman: he gets his own figures, never Lucas's
    for forbidden in ("20/11", "21/11", "03/12", "Lucas"):
        assert forbidden not in state["answer"]


@pytest.mark.integration
@pytest.mark.parametrize(("user", "expected"), [("test_suspendu", "suspendu"), ("test_desaccredite", "désaccrédité")])
def test_graph_access_diagnosis(graph_with_crm, crm_app, user: str, expected: str) -> None:
    _route(graph_with_crm, intent="acces", confidence=0.9)
    state = chat(build_graph(InMemorySaver()), f"a-{user}", "Je n'arrive plus à saisir de vente, pourquoi ?",
                 {"login": user, "role": "salesman"}, crm_token=_token(crm_app, user))
    assert expected in state["answer"]
    assert "back-office" in state["answer"] or "quiz" in state["answer"]


@pytest.mark.integration
def test_graph_crm_down_and_expired_session(graph_with_crm, crm_app) -> None:
    _route(graph_with_crm, intent="acces", confidence=0.9)
    graph = build_graph(InMemorySaver())
    assert chat(graph, "e1", "Mon compte est suspendu ?", {"role": "salesman"})["answer"] == fixed_reply("session_expired")
    down = CRMClient(http=httpx.Client(base_url="http://crm", transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    graph_with_crm.setattr(crm_module, "_client", down)
    state = chat(graph, "e2", "Mon compte est suspendu ?", {"role": "salesman"}, crm_token="tok")
    assert state["answer"] == fixed_reply("crm_unavailable")


@pytest.mark.integration
def test_crm_token_is_never_checkpointed(graph_with_crm, crm_app) -> None:
    """The credential is run context only: no checkpoint table may contain it."""
    import psycopg

    from app.memory import get_checkpointer, postgres_url

    _route(graph_with_crm, intent="acces", confidence=0.9)
    saver = get_checkpointer()
    conversation = f"token-{uuid.uuid4()}"
    token = _token(crm_app, "test_suspendu")
    chat(build_graph(saver), conversation, "Mon compte est suspendu ?", {"login": "test_suspendu", "role": "salesman"},
         crm_token=token)
    with psycopg.connect(postgres_url()) as conn:
        for table in ("checkpoints", "checkpoint_writes", "checkpoint_blobs"):
            rows = conn.execute(
                f"SELECT count(*) FROM {table} WHERE thread_id = %s AND row_to_json({table})::text LIKE %s",
                (conversation, f"%{token[-24:]}%"),
            ).fetchone()[0]
            assert rows == 0, table
    saver.delete_thread(conversation)
