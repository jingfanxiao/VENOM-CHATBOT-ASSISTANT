"""Input and output guards: deterministic checks around the LLM steps.

input_guard  runs before any model call: length limit and prompt-injection patterns.
output_guard runs on every reply: euro amounts and system-prompt leaks are replaced
             by a fixed reply. The model is never trusted to police itself.
"""

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.policy import fixed_reply, fold, load_policy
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
        update["guard"] = {"blocked": False}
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


def check_output(answer: str) -> tuple[str, list[str]]:
    """Return the answer to send and the flags raised."""
    flags: list[str] = []
    if EURO_AMOUNT.search(answer):
        flags.append("euro_amount")
    if leaks_prompt(answer):
        flags.append("prompt_leak")
    if "prompt_leak" in flags:
        return fixed_reply("prompt_injection"), flags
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
    update: dict[str, Any] = {"answer": answer, "output_flags": flags, "messages": messages}
    if state.get("standalone_query"):
        update["last_standalone_query"] = state["standalone_query"]
    return update
