"""Access skill: is the seller's account suspended or deaccredited? Deterministic."""

import datetime as dt
import logging
from typing import Any

from langgraph.runtime import Runtime

from app.policy import fixed_reply
from app.state import ChatContext
from app.tools.access import diagnose
from app.tools.crm import CRMError, get_crm
from app.tools.dates import fr

logger = logging.getLogger(__name__)


def today() -> dt.date:
    return dt.date.today()


def answer_acces(token: str | None) -> dict[str, Any]:
    if not token:
        return {"answer": fixed_reply("session_expired"), "answer_status": "error"}
    try:
        acces = get_crm().get_access(token)
    except CRMError as exc:
        logger.warning("CRM error in access skill: %s", exc)
        key = "no_access_check" if exc.kind == "forbidden" else exc.kind
        return {"answer": fixed_reply(key), "answer_status": "error"}

    d = diagnose(acces, today())
    values = {}
    if d.reference_date:
        values = {"derniere_vente": fr(d.reference_date), "jours": str(d.days_without_sale),
                  "seuil": str(d.threshold or "")}
    return {
        "answer": fixed_reply(f"acces_{d.status}", **values),
        "answer_status": "answered",
        "access_status": d.status,  # P7: an "actif" seller still blocked needs a human
    }


def acces_skill_node(state: dict[str, Any], runtime: Runtime[ChatContext]) -> dict[str, Any]:
    return answer_acces(runtime.context.crm_token if runtime.context else None)
