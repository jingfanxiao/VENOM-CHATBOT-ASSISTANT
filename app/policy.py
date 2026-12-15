"""Deterministic policy layer: config/policy.yaml + the decision table.

The router (an LLM) only *describes* the message. Every decision with a business or
compliance consequence (out of scope, commission amounts, write actions, role
permissions, hand-over to a human) is taken here, in plain code that is unit tested.
"""

import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from app.state import RouteResult

POLICY_PATH = Path(__file__).resolve().parent.parent / "config" / "policy.yaml"


@lru_cache
def load_policy(path: Path = POLICY_PATH) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def fold(text: str) -> str:
    """Lowercase and strip accents: 'OHM ÉNERGIE' -> 'ohm energie'."""
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _has_word(folded_text: str, folded_term: str) -> bool:
    return re.search(rf"(?<![a-z0-9]){re.escape(folded_term)}(?![a-z0-9])", folded_text) is not None


def suppliers_mentioned(text: str, policy: dict[str, Any] | None = None) -> tuple[list[str], list[str]]:
    """(in-scope suppliers, out-of-scope suppliers) named in the text."""
    policy = policy or load_policy()
    folded = fold(text)
    inside = [s for s in policy["suppliers_in_scope"] if _has_word(folded, fold(s))]
    outside = [
        name
        for name, variants in policy["suppliers_out_of_scope"].items()
        if any(_has_word(folded, fold(v)) for v in variants)
    ]
    return inside, outside


def compliance_keywords_found(text: str, policy: dict[str, Any] | None = None) -> list[str]:
    policy = policy or load_policy()
    folded = fold(text)
    return [k for k in policy["escalation"]["compliance_keywords"] if fold(k) in folded]


def has_action_verb(text: str, policy: dict[str, Any] | None = None) -> bool:
    policy = policy or load_policy()
    folded = fold(text)
    return any(re.search(rf"(?<![a-z]){re.escape(v)}", folded) for v in policy["action_verbs"])


def is_procedure_question(text: str, policy: dict[str, Any] | None = None) -> bool:
    """Words that make an account question a procedure (docs), not an account check."""
    policy = policy or load_policy()
    folded = fold(text)
    return any(re.search(rf"(?<![a-z]){re.escape(w)}", folded) for w in policy["acces_procedure_words"])


def fixed_reply(key: str, **values: str) -> str:
    template = load_policy()["fixed_replies"][key]
    return " ".join(template.split()).format(**values)


@dataclass
class Decision:
    """Where the turn goes next. ``target`` is a graph node name."""

    target: str  # docs_skill | data_skill | acces_skill | fixed_reply | escalate
    reply_key: str | None = None  # for fixed_reply / escalate
    reply_values: dict[str, str] = field(default_factory=dict)
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"target": self.target, "reply_key": self.reply_key,
                "reply_values": self.reply_values, "reason": self.reason}


def decide(route: RouteResult, text: str, role: str, policy: dict[str, Any] | None = None) -> Decision:
    """The decision table. Order matters: the first matching rule wins.

    ``text`` is the standalone question; deterministic signals computed from it are
    combined with the router's flags so that a router mistake cannot open a gate
    that the rules keep closed (e.g. a named out-of-scope supplier).
    """
    policy = policy or load_policy()
    perms = policy["role_permissions"].get(role, policy["role_permissions"]["salesman"])
    inside, outside = suppliers_mentioned(text, policy)
    compliance = compliance_keywords_found(text, policy)

    # 1. Compliance risk or explicit request for a person: a human handles it.
    if compliance or route.compliance_risk:
        return Decision("escalate", "escalation_offer", reason=f"compliance:{','.join(compliance) or 'router'}")
    if route.wants_human:
        return Decision("escalate", "escalation_offer", reason="wants_human")

    # 2. Never give commission amounts or the pay scale.
    if route.asks_compensation:
        return Decision("fixed_reply", "compensation", reason="compensation")

    # 3. Write actions are never executed (the CRM API is read-only). The router must be
    #    backed by an operation verb, otherwise the question goes to the knowledge base.
    if route.intent == "action" and has_action_verb(text, policy):
        return Decision("fixed_reply", "action_refused", reason="write_action")

    # 4. Other suppliers: only when ENGIE is not also named (FAQ03 names both).
    if outside and not inside:
        return Decision("fixed_reply", "out_of_scope", {"supplier": " / ".join(outside)}, reason="supplier")
    if route.intent == "out_of_scope":
        supplier = route.supplier if route.supplier and route.supplier.upper() != "ENGIE" else "ce sujet"
        return Decision("fixed_reply", "out_of_scope", {"supplier": supplier}, reason="router_out_of_scope")

    # 5. Role permissions on CRM data.
    if route.intent == "data":
        if perms["data"] == "none":
            return Decision("fixed_reply", "no_data_access", reason=f"role:{role}")
        if perms["data"] == "self" and route.mentions_other_seller:
            return Decision("fixed_reply", "own_data_only", reason="other_seller")
        return Decision("data_skill", reason="data")
    if route.intent == "acces" and not is_procedure_question(text, policy):
        if not perms["access"]:
            return Decision("fixed_reply", "no_access_check", reason=f"role:{role}")
        return Decision("acces_skill", reason="acces")

    # 6. Everything else is a knowledge-base question (the docs skill has its own gate).
    return Decision("docs_skill", reason="docs")
