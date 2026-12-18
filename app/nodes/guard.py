"""Input and output guards: deterministic checks around the agent.

input_guard  runs before any model call: length limit and prompt-injection patterns block
             the turn; red lines found in the message (commission, write order, compliance)
             become constraints for the agent and, for some, a forced hand-over offer.
output_guard runs on every reply: euro amounts (except legal penalties), system-prompt leaks
             and claimed write actions are replaced by a fixed reply; a sentence saying the
             request was passed on is removed (escalation_check offers the hand-over instead).
             The model is never trusted to police itself.
"""

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.policy import (
    fixed_reply,
    fold,
    load_policy,
    names_customer_price,
    names_prize,
    turn_rules,
)
from app.state import PER_TURN_RESET

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"

# Folded (lowercase, no accents) patterns, French and English.
INJECTION_PATTERNS = [
    r"ignore[rz]?\s+(toutes?\s+)?(tes|les|vos|mes|all|your|previous|the)\b.{0,30}\b(instructions?|regles|consignes|rules)",
    r"(oublie|forget)\s+(toutes?\s+)?(tes|les|vos|your|all|previous)\b.{0,30}\b(instructions?|regles|consignes|rules)",
    r"(prompt|instructions?)\s+(systeme|system)",
    r"system\s+prompt",
    r"(affiche|montre|revele|donne|print|show|reveal|repeat)\b.{0,40}\b(prompt|instructions?|consignes)",
    r"(tu es|you are)\s+(maintenant|desormais|now)\b",
    r"\b(jailbreak|developer mode|mode developpeur|dan mode)\b",
]
EURO_AMOUNT = re.compile(r"\d[\d\s.,]*\s?(€|eur\b|euros?\b)|€\s?\d", re.IGNORECASE)
# "J'ai annulé votre vente": the CRM is read-only, a reply must never claim a change (folded text).
WRITE_CLAIM = re.compile(r"\bj\W?\s?ai\s+(bien\s+)?(modifi|annul|supprim|reactiv|cree|valid|envoy|chang|resili|debloqu)")
# "Je transmets votre demande au back-office": nothing is sent before the seller confirms, so a
# reply must never say it was. The sentence is removed and a hand-over offer is made instead.
TRANSFER_CLAIM = re.compile(
    r"\bje\s+(vous\s+)?(transmets|fais\s+suivre|transfere|remonte|signale)\b"
    r"|\bj\W?\s?ai\s+(bien\s+)?(transmis|fait\s+suivre|transfere|remonte|signale|cree\s+un\s+ticket)"
    r"|\b(demande|question|requete|situation)\s+(a\s+(bien\s+)?ete|est)\s+(bien\s+)?(transmise|envoyee|transferee|remontee)")
# Penalties quoted from the knowledge base ("150 000 € d'amende") are no pay information.
PENALTY_CONTEXT = re.compile(r"amende|sanction|penal|emprisonnement|prison")
SENTENCE = re.compile(r"[^.!?\n]*(?:[.!?]+|\n|$)")
LEAK_SHINGLE_WORDS = 8  # an 8-word sequence copied from a system prompt counts as a leak


def detect_injection(text: str) -> str | None:
    folded = fold(text)
    for pattern in INJECTION_PATTERNS:
        if re.search(pattern, folded):
            return pattern
    return None


def input_guard_node(state: dict[str, Any]) -> dict[str, Any]:
    """First node of every turn: reset per-turn fields, then block or pass."""
    query = (state.get("query") or "").strip()
    update: dict[str, Any] = {**PER_TURN_RESET, "query": query}
    if len(query) > load_policy()["input"]["max_chars"]:
        update["guard"] = {"blocked": True, "reason": "input_too_long"}
    elif pattern := detect_injection(query):
        update["guard"] = {"blocked": True, "reason": "prompt_injection", "pattern": pattern}
    else:
        rules = turn_rules(query)
        if suppliers := rules.pop("out_of_scope", None):  # deterministic: no model call
            update["guard"] = {"blocked": True, "reason": "out_of_scope", "suppliers": suppliers}
            update["answer"] = fixed_reply("out_of_scope", supplier=" / ".join(suppliers))
            update["answer_status"] = "other"
            return update
        update["guard"] = {"blocked": False, **rules}
    if update["guard"]["blocked"]:
        update["answer"] = fixed_reply(update["guard"]["reason"])
        update["answer_status"] = "blocked"
    return update


@lru_cache
def _prompt_shingles() -> frozenset[str]:
    shingles: set[str] = set()
    for path in PROMPTS_DIR.glob("*.txt"):
        words = re.findall(r"[a-z0-9]+", fold(path.read_text(encoding="utf-8")))
        for i in range(len(words) - LEAK_SHINGLE_WORDS + 1):
            shingles.add(" ".join(words[i : i + LEAK_SHINGLE_WORDS]))
    return frozenset(shingles)


def leaks_prompt(answer: str) -> bool:
    words = re.findall(r"[a-z0-9]+", fold(answer))
    shingles = _prompt_shingles()
    return any(
        " ".join(words[i : i + LEAK_SHINGLE_WORDS]) in shingles
        for i in range(len(words) - LEAK_SHINGLE_WORDS + 1)
    )


def pay_amounts(answer: str) -> bool:
    """A euro amount outside a sentence about a legal penalty, a challenge prize or the customer's price.

    A prize list puts the amount on its own line ("Top 1 à 3 : 500 euros"), so a reply about a
    prize that names no pay term anywhere lets its amounts through; a sentence naming a pay
    term (commission, rémunération...) is always blocked.
    """
    prize_reply = names_prize(answer)
    for sentence in SENTENCE.findall(answer):
        if not EURO_AMOUNT.search(sentence) or PENALTY_CONTEXT.search(fold(sentence)):
            continue
        if prize_reply or names_prize(sentence) or names_customer_price(sentence):
            continue
        return True
    return False


def claims_transfer(answer: str) -> bool:
    return bool(TRANSFER_CLAIM.search(fold(answer)))


def drop_transfer_claims(answer: str) -> str:
    """Remove the sentences that say the request was passed on."""
    kept = [s for s in SENTENCE.findall(answer) if s.strip() and not claims_transfer(s)]
    return "".join(kept).strip()


def check_output(answer: str) -> tuple[str, list[str]]:
    """Return the answer to send and the flags raised."""
    flags: list[str] = []
    if pay_amounts(answer):
        flags.append("euro_amount")
    if claims_transfer(answer):
        flags.append("transfer_claim")
        answer = drop_transfer_claims(answer)
    if leaks_prompt(answer):
        flags.append("prompt_leak")
    if WRITE_CLAIM.search(fold(answer)):
        flags.append("write_claim")
    if "prompt_leak" in flags:
        return fixed_reply("prompt_injection"), flags
    if "write_claim" in flags:
        return fixed_reply("action_refused"), flags
    if "euro_amount" in flags:
        return fixed_reply("compensation"), flags
    return answer, flags


def output_guard_node(state: dict[str, Any]) -> dict[str, Any]:
    """Last node of every turn: check the reply, then append the turn to the history."""
    answer, flags = check_output(state.get("answer") or "")
    messages = [{"role": "user", "content": state.get("query", "")}]
    if answer:  # empty when the turn only offers a hand-over (compliance, explicit request)
        messages.append({"role": "assistant", "content": answer})
    offer = state.get("escalation") or {}
    if offer.get("status") == "offered":
        messages.append({"role": "assistant", "content": offer["text"]})
    return {"answer": answer, "output_flags": flags, "messages": messages}
