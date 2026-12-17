"""The agent's tools: read-only, typed, and run by code with credentials the model never sees.

The model chooses a tool and its arguments; everything with a consequence stays here:
- the CRM token comes from the run context (``ToolContext.token``), never from arguments;
- dates are resolved and sales are counted in code, the model only quotes the result;
- a hand-over is not a tool: the agent fills the required "handover" field of its final
  answer, code decides whether an offer is made, and the seller confirms before any ticket.
There is no write tool: the CRM API used here has GET endpoints only.
"""

import datetime as dt
import json
import logging
import threading
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from app.policy import fixed_reply, load_policy
from app.tools.access import diagnose
from app.tools.crm import CRMError, get_crm
from app.tools.dates import fr, resolve_period
from app.tools.format import filter_energie, format_sales

logger = logging.getLogger(__name__)

class SearchKb(BaseModel):
    """Search the ENGIE / Venom knowledge base."""

    query: str = Field(..., min_length=3, max_length=400)
    include_past: bool = Field(False, description=(
        "true only when the seller asks about something that is over: a past challenge, an earlier "
        "boost week, a past period. Otherwise finished challenges and offers are left out."))


class GetMySales(BaseModel):
    """Sales recorded in the CRM for the seller, or for the team of a manager."""

    month: int | None = Field(None, ge=1, le=12)
    year: int | None = Field(None, ge=2000, le=2100)
    du: str | None = Field(None, description="YYYY-MM-DD, only when exact days are given")
    au: str | None = Field(None, description="YYYY-MM-DD, only when exact days are given")
    relative: Literal["today", "this_week", "last_7_days", "last_30_days",
                      "this_month", "last_month", "this_year", "last_year"] | None = None
    perimetre: Literal["moi", "equipe"] = "moi"
    vendeur: str | None = Field(None, description="Full name of one seller of the manager's team")
    statut: Literal["validee", "annulee", "en_attente"] | None = None
    energie: Literal["elec", "gaz", "dual"] | None = None


class CheckMyAccount(BaseModel):
    """Account status of the seller from the inactivity rules."""



TOOL_DESCRIPTIONS = {
    "search_kb": (
        "Search the ENGIE / Venom knowledge base: procedures, rules, offers, contract statuses, "
        "Welcome Call, FCC, accreditation, prospecting zones, tools (Partner Co, CRM Venom, My Trailhead...). "
        "Write the query as a complete French question that includes what the conversation already "
        "established (for example the tool or the step the seller is stuck on). Returns passages K1, K2..."
    ),
    "get_my_sales": (
        "Sales recorded in the CRM for the logged-in seller, or for their team if they are a manager. "
        "Only report the period and filters the seller gave; the dates and the counts are computed by "
        "the system. Returns a text S1 with the figures to quote."
    ),
    "check_my_account": (
        "Account status of the logged-in seller (active, suspended, deaccredited, not accredited) from the "
        "inactivity rules, with the date of the last sale. Use it when a seller cannot sell or cannot log in, "
        "to tell whether the account itself is blocked. It says nothing about the tools (Partner Co, CRM): "
        "for those, search the knowledge base."
    ),
}

TOOL_MODELS: dict[str, type[BaseModel]] = {
    "search_kb": SearchKb,
    "get_my_sales": GetMySales,
    "check_my_account": CheckMyAccount,
}


def tool_schemas() -> list[dict[str, Any]]:
    """Mistral function definitions, from the pydantic models (one source of truth)."""
    schemas = []
    for name, model in TOOL_MODELS.items():
        params = model.model_json_schema()
        params.pop("title", None)
        params.pop("description", None)
        for prop in params.get("properties", {}).values():
            prop.pop("title", None)
        schemas.append({"type": "function", "function": {
            "name": name, "description": TOOL_DESCRIPTIONS[name], "parameters": params}})
    return schemas


@dataclass
class ToolContext:
    """What the tools of one turn share. Built by code; the model sees none of it."""

    token: str | None
    role: str
    today: dt.date
    retriever: Any = None
    other_seller: bool = False  # the seller's message names another seller (code, not the model)
    top_k: int = 6
    # Filled while the turn runs: what the answer may cite and what was decided.
    passages: list[dict[str, Any]] = field(default_factory=list)  # K1..Kn, in order
    crm_results: dict[str, str] = field(default_factory=dict)  # S1 / A1 -> text the model saw
    calls: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)  # texts made by code (validity periods): figures allowed
    # Tools of one round run in parallel threads: the slow part (search, CRM) runs outside the
    # lock, the numbering of K / S labels and the call log inside it.
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)


def run_tool(name: str, raw_arguments: str | dict[str, Any] | None, ctx: ToolContext) -> str:
    """Validate the arguments, run the tool, and return the text the model reads (JSON)."""
    model = TOOL_MODELS.get(name)
    if model is None:
        return _result(ctx, name, {}, {"error": f"unknown tool {name}"})
    try:
        if isinstance(raw_arguments, str):
            raw_arguments = json.loads(raw_arguments or "{}")
        args = model.model_validate(raw_arguments or {})
    except (json.JSONDecodeError, ValidationError) as exc:
        return _result(ctx, name, {}, {"error": f"invalid arguments: {str(exc)[:300]}"})
    handler = {"search_kb": _search_kb, "get_my_sales": _get_my_sales,
               "check_my_account": _check_my_account}[name]
    try:
        output = handler(args, ctx)
    except CRMError as exc:
        output = {"error": _crm_error(exc, ctx.role)}
    except Exception as exc:  # noqa: BLE001 - a failed tool is reported to the model, not raised
        logger.warning("tool %s failed: %s", name, str(exc)[:200])
        output = {"error": "tool unavailable, try again later"}
    return _result(ctx, name, args.model_dump(exclude_none=True), output)


def _result(ctx: ToolContext, name: str, args: dict[str, Any], output: dict[str, Any]) -> str:
    call: dict[str, Any] = {"tool": name, "args": args, "error": output.get("error")}
    crm_text = output.get("S1") or output.get("A1")
    if crm_text:  # the seller's own CRM data, kept with the turn for the trace and the evaluation
        call["crm"] = crm_text
    with ctx.lock:
        ctx.calls.append(call)
    return json.dumps(output, ensure_ascii=False)


def _crm_error(exc: CRMError, role: str) -> str:
    if exc.kind == "forbidden":
        return ("not allowed for this profile: a seller only sees their own sales, a call agent sees no "
                "sales and no account check" if role != "manager" else "not allowed for this profile")
    if exc.kind == "session_expired":
        return "session expired: the seller must log in again"
    return "CRM unavailable, try again in a few minutes"


_retriever: Any = None


def get_retriever() -> Any:
    """One retriever per process (database engine, embedding client)."""
    global _retriever
    if _retriever is None:
        from app.rag.retrieve import HybridRetriever

        _retriever = HybridRetriever()
    return _retriever


def _search_kb(args: SearchKb, ctx: ToolContext) -> dict[str, Any]:
    current_on = None if args.include_past else ctx.today
    docs = (ctx.retriever or get_retriever()).retrieve(query=args.query, top_k=ctx.top_k, current_on=current_on)
    found: dict[str, str] = {}
    periods: dict[str, str] = {}
    with ctx.lock:
        known = {p["parent_id"]: p["id"] for p in ctx.passages}
        for doc in docs:
            if doc.parent_id in known:  # same passage as an earlier search: same label
                found[known[doc.parent_id]] = doc.content
                continue
            label = f"K{len(ctx.passages) + 1}"
            ctx.passages.append({"id": label, "parent_id": doc.parent_id, "source_file": doc.source_file,
                                 "content": doc.content, "score": doc.score})
            known[doc.parent_id] = label
            found[label] = doc.content
    for label in found:
        period = validity_note(next(d for d in docs if known.get(d.parent_id) == label).metadata, ctx.today)
        if period:
            periods[label] = period
    if periods:
        with ctx.lock:
            ctx.notes.extend(periods.values())
    if not found:
        return {"passages": {}, "note": "no passage found"}
    if periods:  # say it in the reply: a finished challenge is not presented as current
        return {"passages": found, "periods": periods}
    return {"passages": found}


def validity_note(metadata: dict[str, Any], today: dt.date) -> str:
    """'finished on 15/12/2026' / 'upcoming, from 01/01/2027' / 'valid until ...' for dated documents."""
    start, end = metadata.get("valid_from"), metadata.get("valid_until")
    if not (start or end):
        return ""
    def fr(iso: str) -> str:
        return dt.date.fromisoformat(iso).strftime("%d/%m/%Y")

    if end and end < today.isoformat():
        return f"finished on {fr(end)} (valid from {fr(start)})" if start else f"finished on {fr(end)}"
    if start and start > today.isoformat():
        return f"upcoming, valid from {fr(start)}" + (f" to {fr(end)}" if end else "")
    return f"current, valid until {fr(end)}" if end else ""



def _get_my_sales(args: GetMySales, ctx: ToolContext) -> dict[str, Any]:
    if not ctx.token:
        return {"error": "session expired: the seller must log in again"}
    try:
        period = resolve_period(ctx.today, year=args.year, month=args.month,
                                du=args.du, au=args.au, relative=args.relative)
    except ValueError:
        return {"error": "invalid period: ask the seller which period"}
    perms = load_policy()["role_permissions"].get(ctx.role, {})
    if perms.get("data", "self") == "none":
        return {"error": "not allowed: this profile has no access to sales. Reply with this sentence only: "
                         + fixed_reply("no_data_access")}
    if (args.vendeur or ctx.other_seller) and ctx.role != "manager":
        # Never read the seller's own sales instead: the model would label them as the other's.
        return {"error": "not allowed: a salesman only sees their own sales. Refuse in one sentence; "
                         "give no figure about another seller and do not show the seller's own sales"}
    team = ctx.role == "manager" and (args.perimetre == "equipe" or bool(args.vendeur))
    result = get_crm().get_sales(
        ctx.token, du=period.du.isoformat(), au=period.au.isoformat(),
        perimetre="equipe" if team else "moi",
        vendeur=args.vendeur if ctx.role == "manager" else None,
        statut=args.statut,
    )
    if args.energie:
        if result.get("tronque"):
            return {"error": "too many sales to filter by energy: ask for a shorter period"}
        result = filter_energie(result, args.energie)
    text = format_sales(result, period, team=team, statut=args.statut, energie=args.energie)
    with ctx.lock:
        label = f"S{sum(1 for k in ctx.crm_results if k.startswith('S')) + 1}"
        ctx.crm_results[label] = text
    return {label: text}


def _check_my_account(_: CheckMyAccount, ctx: ToolContext) -> dict[str, Any]:
    if not ctx.token:
        return {"error": "session expired: the seller must log in again"}
    acces = get_crm().get_access(ctx.token)
    d = diagnose(acces, ctx.today)
    rules = load_policy()["access"]
    lines = [f"statut du compte : {d.status}"]
    if d.reference_date:
        lines.append(f"dernière vente (ou date du quiz si aucune vente) : {fr(d.reference_date)}")
        lines.append(f"jours sans vente : {d.days_without_sale}")
    lines.append(f"règle : suspension au-delà de {rules['suspension_days']} jours consécutifs sans vente, "
                 f"désaccréditation au-delà de {rules['deaccreditation_days']} jours")
    lines.append({
        "actif": "le compte n'est pas bloqué par l'inactivité",
        "suspendu": "réactivation à demander au back-office",
        "desaccredite": "réaccréditation : refaire la formation et repasser le quiz",
        "non_accredite": "aucun quiz validé : se rapprocher du manager",
    }[d.status])
    text = "\n".join(lines)
    with ctx.lock:
        ctx.crm_results["A1"] = text
    return {"A1": text}

