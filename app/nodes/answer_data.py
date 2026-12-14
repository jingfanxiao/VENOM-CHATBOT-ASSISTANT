"""Data skill: sales figures from the CRM.

    extract (LLM, small)  ->  resolve_period (code)  ->  CRM GET /ventes  ->  template (code)

The model only reads the question. Dates, the API call, every count and the wording of
the figures are deterministic, so a number in the reply is always a number from the API.
"""

import datetime as dt
import logging
from typing import Any

from langgraph.runtime import Runtime

from app.nodes.extract import extract_data_query
from app.policy import fixed_reply
from app.state import ChatContext
from app.tools.crm import CRMError, get_crm
from app.tools.dates import resolve_period
from app.tools.format import filter_energie, format_sales

logger = logging.getLogger(__name__)


def today() -> dt.date:
    return dt.date.today()


def answer_data(text: str, user: dict[str, Any], token: str | None) -> dict[str, Any]:
    role = user.get("role", "salesman")
    if not token:
        return {"answer": fixed_reply("session_expired"), "answer_status": "error"}

    query = extract_data_query(text)
    if query.reason.startswith("fallback:"):
        return {"answer": fixed_reply("data_unclear"), "answer_status": "fixed", "data_query": query.model_dump()}
    try:
        period = resolve_period(today(), year=query.year, month=query.month,
                                du=query.du, au=query.au, relative=query.relative)
    except ValueError:
        return {"answer": fixed_reply("data_unclear"), "answer_status": "fixed", "data_query": query.model_dump()}

    team = role == "manager" and (query.perimetre == "equipe" or bool(query.vendeur))
    try:
        result = get_crm().get_sales(
            token, du=period.du.isoformat(), au=period.au.isoformat(),
            perimetre="equipe" if team else "moi",
            vendeur=query.vendeur if role == "manager" else None,
            statut=query.statut,
        )
    except CRMError as exc:
        logger.warning("CRM error in data skill: %s", exc)
        key = {"forbidden": "no_data_access" if role == "call" else "own_data_only"}.get(exc.kind, exc.kind)
        return {"answer": fixed_reply(key), "answer_status": "error", "data_query": query.model_dump()}

    if query.energie:
        if result.get("tronque"):  # counts would be computed on a partial list
            return {"answer": fixed_reply("data_filter_truncated"), "answer_status": "fixed",
                    "data_query": query.model_dump()}
        result = filter_energie(result, query.energie)

    return {
        "answer": format_sales(result, period, team=team, statut=query.statut,
                               energie=query.energie, non_gere=query.non_gere),
        "answer_status": "answered",
        "data_query": query.model_dump(),
        "crm_total": result["resume"]["total"],
    }


def data_skill_node(state: dict[str, Any], runtime: Runtime[ChatContext]) -> dict[str, Any]:
    text = state.get("standalone_query") or state["query"]
    try:
        return answer_data(text, state.get("user") or {}, runtime.context.crm_token if runtime.context else None)
    except Exception as exc:  # noqa: BLE001 - model provider down: tell the seller, do not crash
        logger.warning("data skill unavailable: %s", str(exc)[:200])
        return {"answer": fixed_reply("service_unavailable"), "answer_status": "error"}
