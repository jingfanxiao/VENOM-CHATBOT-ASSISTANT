"""Mock CRM: read-only HTTP API following the company contract.

    uvicorn mock_crm.main:app --port 8001

GET /api/chatbot/ventes     sales filtered on signedAt, at most 200, role-scoped
GET /api/chatbot/moi/acces  the caller's own accreditation data
POST /dev/token             dev only (ENV=dev): token for a test user

Only GET routes serve data. No end-customer data (name, phone, address, PDL) exists here.
Failures can be simulated for resilience tests: CRM_FAULT=500|429|timeout.
"""

import datetime as dt
import os
import time
from collections import Counter
from functools import lru_cache
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from mock_crm.auth import Caller, authenticate, issue_token
from mock_crm.models import Sale, User, get_engine

MAX_SALES = 200
STATUTS = ("validee", "annulee", "en_attente")

app = FastAPI(title="Mock CRM (read-only)", version="1.0")


@lru_cache
def _sessions() -> sessionmaker:
    return sessionmaker(get_engine())


def db() -> Session:
    with _sessions()() as session:
        yield session


def simulated_fault() -> None:
    fault = os.getenv("CRM_FAULT", "")
    if fault == "timeout":
        time.sleep(get_settings().crm_timeout_seconds + 1)
    elif fault in ("429", "500"):
        raise HTTPException(status_code=int(fault), detail=f"simulated {fault}")


def _parse_date(value: str, name: str) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=f"{name} must be YYYY-MM-DD") from exc


def _sale_json(sale: Sale) -> dict[str, Any]:
    return {
        "reference": sale.reference,
        "vendeur": sale.seller.full_name,
        "signedAt": sale.signed_at.isoformat(),
        "energie": sale.energie,
        "options": [o for o in sale.options.split(",") if o],
        "statut": sale.statut,
        "motif_annulation": sale.motif_annulation,
    }


@app.get("/api/chatbot/ventes", dependencies=[Depends(simulated_fault)])
def ventes(
    caller: Annotated[Caller, Depends(authenticate)],
    session: Annotated[Session, Depends(db)],
    du: str = Query(..., description="YYYY-MM-DD, inclusive"),
    au: str = Query(..., description="YYYY-MM-DD, inclusive"),
    perimetre: str = Query("moi", pattern="^(moi|equipe)$"),
    vendeur: str | None = Query(None, description="full name or login, managers only"),
    statut: str | None = Query(None, pattern="^(validee|annulee|en_attente)$"),
) -> dict[str, Any]:
    if caller.role in ("call", "backoffice"):
        raise HTTPException(status_code=403, detail=f"role {caller.role} has no access to sales")
    start, end = _parse_date(du, "du"), _parse_date(au, "au")
    if start > end:
        raise HTTPException(status_code=400, detail="du must be before au")

    query = select(Sale).join(User).where(Sale.signed_at >= start, Sale.signed_at <= end)
    if caller.role == "salesman":
        # a salesman only ever sees his own sales, whatever the parameters say
        if perimetre == "equipe" or (vendeur and vendeur not in (caller.login,)):
            raise HTTPException(status_code=403, detail="a salesman can only see his own sales")
        query = query.where(Sale.seller_login == caller.login)
    elif perimetre == "equipe" or vendeur:
        query = query.where(User.team_id == caller.team_id)
        if vendeur:
            query = query.where(or_(User.login == vendeur, func.lower(User.full_name) == vendeur.lower()))
    else:
        query = query.where(Sale.seller_login == caller.login)
    if statut:
        query = query.where(Sale.statut == statut)

    rows = session.scalars(query.order_by(Sale.signed_at, Sale.reference)).all()
    by_seller: dict[str, Counter] = {}
    for sale in rows:
        by_seller.setdefault(sale.seller.full_name, Counter())[sale.statut] += 1
    return {
        "periode": {"du": start.isoformat(), "au": end.isoformat()},
        "perimetre": perimetre if caller.role != "salesman" else "moi",
        "resume": {"total": len(rows), "par_statut": {s: sum(1 for r in rows if r.statut == s) for s in STATUTS}},
        "par_vendeur": [
            {"vendeur": name, "total": sum(c.values()), "par_statut": {s: c[s] for s in STATUTS}}
            for name, c in sorted(by_seller.items())
        ],
        "ventes": [_sale_json(s) for s in rows[:MAX_SALES]],
        "tronque": len(rows) > MAX_SALES,
    }


@app.get("/api/chatbot/moi/acces", dependencies=[Depends(simulated_fault)])
def moi_acces(
    caller: Annotated[Caller, Depends(authenticate)],
    session: Annotated[Session, Depends(db)],
) -> dict[str, Any]:
    user = session.get(User, caller.login)
    if user is None:
        raise HTTPException(status_code=404, detail="unknown user")
    last_sale = session.scalar(select(func.max(Sale.signed_at)).where(Sale.seller_login == user.login))
    return {
        "vendeur": user.full_name,
        "role": user.role,
        "identifiant_okta": user.identifiant_okta,
        "email_accreditation": user.email_accreditation,
        "derniere_vente": last_sale.isoformat() if last_sale else None,
        "date_quiz": user.date_quiz.isoformat() if user.date_quiz else None,
    }


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


if get_settings().env == "dev":

    @app.post("/dev/token")
    def dev_token(user: str, session: Annotated[Session, Depends(db)]) -> dict[str, str]:
        """Dev only: token for a test user, by login or full name (eval uses the test set's user_name)."""
        found = session.get(User, user) or session.scalar(select(User).where(func.lower(User.full_name) == user.lower()))
        if found is None:
            raise HTTPException(status_code=404, detail="unknown user")
        return {"login": found.login, "role": found.role,
                "token": issue_token(found.login, found.role, found.team_id, email=found.email)}
