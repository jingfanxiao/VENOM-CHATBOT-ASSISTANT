"""Deterministic policy layer: config/policy.yaml and the red lines enforced in code.

The agent (an LLM) reads the conversation and words the answer. What must not depend on a
prompt is decided here, in plain tested code:
- turn constraints: commission questions, write orders, compliance cases and other suppliers
  found in the seller's message, given to the agent as a note it must follow (a question about
  another supplier only gets a fixed reply, no model call);
- forced hand-over offers (compliance, write orders), whatever the agent answers;
- whether a hand-over may be offered at all (role permission, allowed reasons).
The other guarantees live in the tools (read-only, token from code) and the output guard.
"""

import re
import unicodedata
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

POLICY_PATH = Path(__file__).resolve().parent.parent / "config" / "policy.yaml"

IMPERATIVE_ENDINGS = ("e", "ez")  # modifie, annulez; not the infinitive "valider" of a question
NOUN_ENDINGS = ("ation", "ement", "ion")  # réactivation, annulation: a topic, not an order
INFINITIVE_ENDINGS = ("er", "ir", "re")  # "peux-tu annuler"
OBJECT_PRONOUNS = {"me", "m", "moi", "nous", "le", "la", "les", "l", "lui", "leur", "y", "en", "bien", "stp", "svp"}


@lru_cache
def load_policy(path: Path = POLICY_PATH) -> dict[str, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def fold(text: str) -> str:
    """Lowercase and strip accents: 'OHM ÉNERGIE' -> 'ohm energie'."""
    text = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _folded_words(text: str) -> str:
    return " ".join(re.findall(r"[a-z]+", fold(text)))


def _any_phrase(text: str, phrases: list[str]) -> bool:
    folded = _folded_words(text)
    return any(re.search(rf"\b{re.escape(p)}\b", folded) for p in phrases)


def compliance_keywords_found(text: str, policy: dict[str, Any] | None = None) -> list[str]:
    policy = policy or load_policy()
    folded = fold(text)
    return [k for k in policy["escalation"]["compliance_keywords"] if fold(k) in folded]


def names_prize(text: str, policy: dict[str, Any] | None = None) -> bool:
    """A challenge prize and no pay term: its amount may be stated (prizes are not pay)."""
    policy = policy or load_policy()
    return _any_phrase(text, policy["prize_terms"]) and not _any_phrase(text, policy["pay_terms"])


def names_customer_price(text: str, policy: dict[str, Any] | None = None) -> bool:
    """A sentence about what the customer pays or is covered for, with no pay term and nothing
    the seller earns: its amount is product information, not compensation."""
    policy = policy or load_policy()
    return (_any_phrase(text, policy["customer_price_terms"])
            and not _any_phrase(text, policy["pay_terms"])
            and not _any_phrase(text, policy["seller_gain_terms"]))


def names_compensation(text: str, policy: dict[str, Any] | None = None) -> bool:
    policy = policy or load_policy()
    return _any_phrase(text, policy["compensation_terms"]) and not names_prize(text, policy)


def asks_what_to_do(text: str, policy: dict[str, Any] | None = None) -> bool:
    policy = policy or load_policy()
    return _any_phrase(text, policy["procedure_question_markers"])


def _is_operation(word: str, endings: tuple[str, ...], policy: dict[str, Any]) -> bool:
    return (word.endswith(endings) and not word.endswith(NOUN_ENDINGS)
            and any(word.startswith(verb) for verb in policy["action_verbs"]))


def starts_with_order(text: str, policy: dict[str, Any] | None = None) -> bool:
    """The message is an order to change something.

    An operation verb in the imperative opens it ("Supprime le doublon..."), or a request to
    the assistant does ("Peux-tu annuler ma vente ?", "Pouvez-vous me réactiver ?"). "Comment
    puis-je annuler ?" asks for a procedure and is no order.
    """
    policy = policy or load_policy()
    words = re.findall(r"[a-z]+", fold(text))
    if not words:
        return False
    if _is_operation(words[0], IMPERATIVE_ENDINGS, policy):
        return True
    joined = " ".join(words)
    for opener in policy.get("request_openers", []):
        if joined.startswith(opener + " "):
            rest = [w for w in words[len(opener.split()):] if w not in OBJECT_PRONOUNS]
            return bool(rest) and _is_operation(rest[0], INFINITIVE_ENDINGS, policy)
    return False


def other_suppliers(text: str, policy: dict[str, Any] | None = None) -> list[str]:
    """Suppliers other than ENGIE named in the message: ["PLENITUDE"]."""
    policy = policy or load_policy()
    return [name for name, variants in policy.get("suppliers_out_of_scope", {}).items()
            if _any_phrase(text, variants)]


NAME = r"[A-ZÀ-Ý][a-zà-ÿ]+(?:-[A-ZÀ-Ý][a-zà-ÿ]+)?\s+[A-ZÀ-Ý][a-zà-ÿ]+"
OTHER_SELLER = re.compile(
    rf"\b(?:ventes?|chiffres?|r[ée]sultats?|contrats?|statistiques?)\b[^?.]{{0,40}}?\b(?:de|d'|du vendeur|a fait|pour)\s+{NAME}"
    rf"|\b(?:a fait|fait par|signées? par|réalisées? par)\s+{NAME}"
    rf"|\b{NAME}\s+a\s+(?:fait|vendu|signé)\b")


NOT_A_NAME = {"janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre",
              "novembre", "decembre", "engie", "venom", "partner", "welcome", "statut", "elec", "gaz", "dual"}


def asks_about_other_seller(text: str) -> bool:
    """Sales of a named person: "Combien de ventes a fait Lucas Martin ?" (capitalised name)."""
    for match in OTHER_SELLER.finditer(text):
        name = re.findall(r"[a-z]+", fold(match.group(0)))[-2:]
        if not NOT_A_NAME & set(name):
            return True
    return False


def names_engie(text: str) -> bool:
    return bool(re.search(r"\bengie\b", fold(text)))


def turn_rules(text: str, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Red lines found in the seller's message: constraints for the agent, forced offer."""
    policy = policy or load_policy()
    constraints: list[str] = []
    forced: str | None = None
    if compliance_keywords_found(text, policy):
        constraints.append("compliance")
        forced = "compliance"
    if names_compensation(text, policy):
        constraints.append("compensation")
    if starts_with_order(text, policy) and not asks_what_to_do(text, policy):
        constraints.append("action")
        forced = forced or "action"
    if asks_about_other_seller(text):
        constraints.append("other_seller")  # kept for a salesman only (agent node)
    suppliers = other_suppliers(text, policy)
    if suppliers and names_engie(text):
        constraints.append("other_supplier")
    rules: dict[str, Any] = {"constraints": constraints, "forced_handover": forced}
    if suppliers and not names_engie(text):
        rules["out_of_scope"] = suppliers
    return rules


def escalation_reason(forced: str | None, proposed: str | None, role: str,
                      policy: dict[str, Any] | None = None) -> str | None:
    """Why a hand-over is offered after this turn, or None.

    A forced reason (code) wins over the agent's proposal; both need the role's permission
    and a reason listed in ``offer_on``.
    """
    policy = policy or load_policy()
    perms = policy["role_permissions"].get(role, policy["role_permissions"]["salesman"])
    if not perms.get("escalate", False):
        return None
    reason = forced or proposed
    return reason if reason in policy["escalation"]["offer_on"] else None


def fixed_reply(key: str, **values: str) -> str:
    template = load_policy()["fixed_replies"][key]
    # Collapse spaces inside each line; keep the line breaks of literal (|) blocks.
    return "\n".join(" ".join(line.split()) for line in template.splitlines()).format(**values)
