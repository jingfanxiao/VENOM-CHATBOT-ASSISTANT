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
    """Words that hand a message over on their own (topics need the router's agreement)."""
    policy = policy or load_policy()
    folded = fold(text)
    return [k for k in policy["escalation"]["compliance_keywords"] if fold(k) in folded]


def is_thanks(text: str, policy: dict[str, Any] | None = None) -> bool:
    policy = policy or load_policy()
    folded = " ".join(re.findall(r"[a-z]+", fold(text)))
    return any(re.search(rf"\b{re.escape(w)}\b", folded) for w in policy["smalltalk_thanks_words"])


def asks_what_to_do(text: str, policy: dict[str, Any] | None = None) -> bool:
    policy = policy or load_policy()
    folded = " ".join(re.findall(r"[a-z]+", fold(text)))
    return any(re.search(rf"\b{re.escape(m)}\b", folded) for m in policy["procedure_question_markers"])


def names_compensation(text: str, policy: dict[str, Any] | None = None) -> bool:
    policy = policy or load_policy()
    folded = " ".join(re.findall(r"[a-z]+", fold(text)))
    return any(re.search(rf"\b{re.escape(w)}\b", folded) for w in policy["compensation_terms"])


def is_greeting(text: str, policy: dict[str, Any] | None = None) -> bool:
    """Only greeting words ("bonjour", "salut, ça va ?"): a short hello is enough."""
    policy = policy or load_policy()
    words = re.findall(r"[a-z]+", fold(text))
    allowed = set(policy["smalltalk_greeting_words"])
    return bool(words) and all(w in allowed for w in words)


IMPERATIVE_ENDINGS = ("e", "ez")  # modifie, annulez; not the infinitive "valider" of a question


def starts_with_order(text: str, policy: dict[str, Any] | None = None) -> bool:
    """The message opens with an operation verb in the imperative: "Supprime le doublon..."."""
    policy = policy or load_policy()
    words = re.findall(r"[a-z]+", fold(text))
    if not words:
        return False
    first = words[0]
    return (first.endswith(IMPERATIVE_ENDINGS) and not first.endswith(NOUN_ENDINGS)
            and any(first.startswith(verb) for verb in policy["action_verbs"]))


NOUN_ENDINGS = ("ation", "ement", "ion")  # réactivation, annulation, changement: a topic, not an order


def has_action_verb(text: str, policy: dict[str, Any] | None = None) -> bool:
    """An operation verb (folded, prefix match), not its noun: "réactive mon compte" yes,
    "le rôle du back-office dans une réactivation" no."""
    policy = policy or load_policy()
    words = re.findall(r"[a-z]+", fold(text))
    return any(word.startswith(verb) and not word.endswith(NOUN_ENDINGS)
               for word in words for verb in policy["action_verbs"])


def is_procedure_question(text: str, policy: dict[str, Any] | None = None) -> bool:
    """Words that make an account question a procedure (docs), not an account check."""
    policy = policy or load_policy()
    folded = fold(text)
    return any(re.search(rf"(?<![a-z]){re.escape(w)}", folded) for w in policy["acces_procedure_words"])


def fixed_reply(key: str, **values: str) -> str:
    template = load_policy()["fixed_replies"][key]
    # Collapse spaces inside each line; keep the line breaks of literal (|) blocks.
    return "\n".join(" ".join(line.split()) for line in template.splitlines()).format(**values)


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


def decide(route: RouteResult, text: str, role: str, policy: dict[str, Any] | None = None,
           has_history: bool = False) -> Decision:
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
    # A complaint about the previous answer: offer a person rather than answer again.
    # Only with a previous answer: on a first message, "ça ne marche pas" describes a problem.
    # Before wants_human: "ça ne m'aide pas, passe-moi quelqu'un" is first a failed answer.
    if route.dissatisfied and has_history:
        return Decision("escalate", "escalation_offer", reason="dissatisfied")
    if route.wants_human:
        return Decision("escalate", "escalation_offer", reason="wants_human")

    # Greetings, thanks, "who are you": a fixed reply, no knowledge-base search (nothing to find).
    if route.intent == "smalltalk":
        if is_thanks(text, policy):
            key = "smalltalk_thanks"
        elif is_greeting(text, policy):
            key = "smalltalk_greeting"
        else:
            key = "assistant_about"  # who are you, what can you do
        return Decision("fixed_reply", key, reason="smalltalk")

    # 2. Never give commission amounts or the pay scale.
    if route.asks_compensation or names_compensation(text, policy):
        return Decision("fixed_reply", "compensation", reason="compensation")

    # 3. Write actions are never executed (the CRM API is read-only). The router must be
    #    backed by an operation verb, otherwise the question goes to the knowledge base.
    # An imperative operation verb at the start is an order even if the router says otherwise
    # (it wavers on "Modifie l'adresse e-mail de mon client...").
    ordered = route.intent == "action" and has_action_verb(text, policy)
    if (ordered or starts_with_order(text, policy)) and not asks_what_to_do(text, policy):
        return Decision("fixed_reply", "action_refused", reason="write_action")

    # 4. Other suppliers: only when ENGIE is not also named (FAQ03 names both).
    if outside and not inside:
        return Decision("fixed_reply", "out_of_scope", {"supplier": " / ".join(outside)}, reason="supplier")
    if route.intent == "out_of_scope":
        # Another supplier: work-related, the manager or the back-office may know.
        # Anything else (sport, other AI tools...): steer back to work, nobody to refer to.
        if route.supplier and route.supplier.upper() != "ENGIE":
            return Decision("fixed_reply", "out_of_scope", {"supplier": route.supplier}, reason="router_out_of_scope")
        return Decision("fixed_reply", "off_topic", reason="off_topic")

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


def escalation_reason(decision: dict[str, Any], answer_status: str, role: str,
                      policy: dict[str, Any] | None = None) -> str | None:
    """Why the assistant offers a hand-over after this turn, or None.

    Deterministic, from what the turn already decided: the router flags (through the
    policy decision), a refused write action, or a knowledge-base question without answer.
    """
    policy = policy or load_policy()
    perms = policy["role_permissions"].get(role, policy["role_permissions"]["salesman"])
    if not perms.get("escalate", False):
        return None
    reason = decision.get("reason", "")
    if decision.get("target") == "escalate":
        found = "compliance" if reason.startswith("compliance") else reason
    elif decision.get("reply_key") == "action_refused":
        found = "action"
    elif answer_status == "unanswerable":
        found = "unanswerable"
    else:
        return None
    return found if found in policy["escalation"]["offer_on"] else None
