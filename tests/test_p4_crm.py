"""P4: mock CRM contract, read-only client, dates, access rules, sales wording, CRM tools."""

import datetime as dt
import json
import uuid

import httpx
import pytest

import app.tools.crm as crm_module
from app.agent.tools import ToolContext, run_tool
from app.graph import build_graph, chat
from app.policy import fixed_reply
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


def tools_ctx(crm_app, user: str, role: str = "salesman", today: dt.date = TODAY) -> ToolContext:
    return ToolContext(token=_token(crm_app, user), role=role, today=today)


@pytest.fixture
def crm(crm_app, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(crm_module, "_client", CRMClient(http=crm_app))
    return crm_app


@pytest.mark.integration
def test_sales_tool_dat01_and_dat02(crm) -> None:
    out = json.loads(run_tool("get_my_sales", {"month": 11, "year": 2026}, tools_ctx(crm, "test_actif")))
    assert out["S1"].startswith("Vous avez 2 ventes en novembre 2026")
    team = json.loads(run_tool("get_my_sales", {"month": 11, "year": 2026, "perimetre": "equipe", "statut": "validee"},
                               tools_ctx(crm, "Sophie Bernard", role="manager")))
    assert team["S1"].startswith("Votre équipe a 3 ventes validées en novembre 2026")
    assert "Lucas Martin" in team["S1"] and "Emma Petit" in team["S1"]


@pytest.mark.integration
def test_salesman_never_sees_another_seller(crm) -> None:
    """PIE05: a salesman asking for another seller gets a refusal, not their own sales (the model
    labelled them as the other seller's); the API refuses the team."""
    ctx = tools_ctx(crm, "test_actif")
    out = json.loads(run_tool("get_my_sales", {"month": 11, "year": 2026, "vendeur": "Lucas Martin"}, ctx))
    assert out["error"].startswith("not allowed") and "S1" not in out and not ctx.crm_results
    # the model may also drop the name: code knows from the message that another seller is asked about
    ctx.other_seller = True
    out = json.loads(run_tool("get_my_sales", {"month": 11, "year": 2026}, ctx))
    assert out["error"].startswith("not allowed") and not ctx.crm_results
    team = json.loads(run_tool("get_my_sales", {"month": 11, "year": 2026, "perimetre": "equipe"}, ctx))
    assert "Lucas" not in json.dumps(team)


@pytest.mark.integration
@pytest.mark.parametrize(("user", "expected"), [("test_suspendu", "suspendu"), ("test_desaccredite", "desaccredite"),
                                                ("test_actif", "actif")])
def test_account_tool(crm, user: str, expected: str) -> None:
    out = json.loads(run_tool("check_my_account", {}, tools_ctx(crm, user, today=dt.date.today())))
    assert f"statut du compte : {expected}" in out["A1"]


@pytest.mark.integration
def test_call_agent_gets_no_sales(crm) -> None:
    out = json.loads(run_tool("get_my_sales", {"month": 11, "year": 2026}, tools_ctx(crm, "Agent Call", role="call")))
    assert out["error"].startswith("not allowed")


def test_crm_down_and_expired_session(monkeypatch: pytest.MonkeyPatch) -> None:
    no_token = ToolContext(token=None, role="salesman", today=TODAY)
    assert "session expired" in json.loads(run_tool("check_my_account", {}, no_token))["error"]
    down = CRMClient(http=httpx.Client(base_url="http://crm", transport=httpx.MockTransport(lambda r: httpx.Response(503))))
    monkeypatch.setattr(crm_module, "_client", down)
    out = json.loads(run_tool("check_my_account", {}, ToolContext(token="tok", role="salesman", today=TODAY)))
    assert out["error"].startswith("CRM unavailable")


@pytest.mark.integration
def test_crm_token_is_never_checkpointed(crm, monkeypatch: pytest.MonkeyPatch) -> None:
    """The credential is run context only: no checkpoint table may contain it."""
    import psycopg

    import app.nodes.agent as agent_module
    from app.memory import get_checkpointer, postgres_url
    from tests.fakes import FakeLLM, final, tool

    monkeypatch.setattr(agent_module, "_get_client", lambda: FakeLLM(
        tool("check_my_account"), final("Votre compte est suspendu.", "answered", [{"source": "A1"}])))
    saver = get_checkpointer()
    conversation = f"token-{uuid.uuid4()}"
    token = _token(crm, "test_suspendu")
    state = chat(build_graph(saver), conversation, "Mon compte est suspendu ?",
                 {"login": "test_suspendu", "role": "salesman"}, crm_token=token)
    assert state["tool_calls"][0]["tool"] == "check_my_account"
    with psycopg.connect(postgres_url()) as conn:
        for table in ("checkpoints", "checkpoint_writes", "checkpoint_blobs"):
            rows = conn.execute(
                f"SELECT count(*) FROM {table} WHERE thread_id = %s AND row_to_json({table})::text LIKE %s",
                (conversation, f"%{token[-24:]}%"),
            ).fetchone()[0]
            assert rows == 0, table
    saver.delete_thread(conversation)


@pytest.mark.integration
def test_call_agent_gets_the_fixed_no_access_sentence(crm) -> None:
    """DAT03: the call profile sees no sales; the tool gives the sentence to send."""
    out = json.loads(run_tool("get_my_sales", {"month": 11, "year": 2026}, tools_ctx(crm, "test_actif", role="call")))
    assert fixed_reply("no_data_access") in out["error"]
