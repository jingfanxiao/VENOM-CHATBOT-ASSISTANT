"""Router: one small-model call that describes the message, then the policy decision.

route_node    LLM (small, JSON) -> RouteResult. Never decides anything by itself.
policy_node   deterministic -> Decision (app/policy.py), the only place with rules.
"""

import json
import logging
from pathlib import Path
from typing import Any

from mistralai.client import Mistral
from pydantic import ValidationError

from app.config import get_settings
from app.llm import message_text, strict_json_format
from app.policy import decide
from app.state import RouteResult

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "route.txt"
_mistral_client: Mistral | None = None


def _get_client() -> Mistral:
    global _mistral_client
    if _mistral_client is None:
        _mistral_client = Mistral(api_key=get_settings().mistral_api_key)
    return _mistral_client


RESPONSE_FORMAT = strict_json_format(RouteResult, "route_result")


def classify(text: str, client: Mistral | None = None) -> RouteResult:
    """Describe one standalone message. Falls back to docs on any malformed output.

    The fallback is marked (confidence 0, reason "fallback:...") so evaluations and
    monitoring can count it instead of mistaking it for a real "docs" decision.
    """
    response = (client or _get_client()).chat.complete(
        model=get_settings().mistral_model_fast,
        messages=[
            {"role": "system", "content": PROMPT_PATH.read_text(encoding="utf-8")},
            {"role": "user", "content": text},
        ],
        temperature=0.0,
        response_format=RESPONSE_FORMAT,
    )
    raw = message_text(response.choices[0].message)
    try:
        return RouteResult.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        # docs is the safe default: the docs skill refuses when the KB has no answer
        logger.warning("router output rejected: %s | %s", str(exc)[:120], raw[:200])
        return RouteResult(reason="fallback:invalid_output", intent="docs", confidence=0.0)


def router_input(query: str, standalone: str | None) -> str:
    """The router reads the rewritten question for the intent, and the message as written
    for the flags: "ça ne répond pas à ma question" is rewritten into the previous
    question, which would hide the complaint."""
    query = query.strip()
    if not standalone or standalone.strip() == query:
        return query
    return f"Message du vendeur : {query}\nQuestion reformulée : {standalone.strip()}"


def route_node(state: dict[str, Any]) -> dict[str, Any]:
    text = router_input(state["query"], state.get("standalone_query"))
    try:
        route = classify(text)
    except Exception as exc:  # noqa: BLE001 - provider down: degrade, the policy rules still apply
        logger.warning("router unavailable, defaulting to docs: %s", str(exc)[:200])
        route = RouteResult(reason="fallback:provider_error", intent="docs", confidence=0.0)
    return {"route": {**route.model_dump(), "degraded": route.reason.startswith("fallback:")}}


def policy_node(state: dict[str, Any]) -> dict[str, Any]:
    route = RouteResult.model_validate(state.get("route") or {})
    text = state.get("standalone_query") or state["query"]
    role = (state.get("user") or {}).get("role", "salesman")
    has_history = any(m.get("role") == "assistant" for m in state.get("messages") or [])
    return {"decision": decide(route, text, role, has_history=has_history).as_dict()}
