"""Check the agent's final answer against what the tools returned this turn.

The agent answers with {"reply", "status", "claims"}. Code then checks:
1. knowledge-base claims: the quote is found word for word in the passage it cites (K1...);
2. every number and date written in the reply appears in a verified quote, a CRM result,
   the seller's own messages or an earlier (already checked) answer;
3. an "answered" / "partial" reply rests on something: a verified quote or a CRM result;
4. the reply does not repeat the previous answer.
Conversational sentences (a clarifying question, an apology, steering back to work) carry no
number and no rule, so they need no source: this is what the old gate (quotes only) got wrong.
"""

import json
import re
from dataclasses import dataclass, field
from typing import Any

from app.policy import fold
from app.rag.grounding import quote_in_passage

STATUSES = ("answered", "partial", "clarify", "unanswerable", "other")
# Required "handover" field: the agent decides every turn, code decides whether an offer is made.
HANDOVER_REASONS = ("wants_human", "dissatisfied", "unanswerable", "action", "compliance")
# The final answer, as a JSON Schema: structured output for providers that support it (Claude).
FINAL_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "reply": {"type": "string"},
        "status": {"type": "string", "enum": list(STATUSES)},
        "claims": {"type": "array", "items": {
            "type": "object",
            "properties": {"source": {"type": "string"}, "quote": {"type": "string"}},
            "required": ["source", "quote"], "additionalProperties": False}},
        "handover": {"type": "string", "enum": ["none", *HANDOVER_REASONS]},
    },
    "required": ["reply", "status", "claims", "handover"],
    "additionalProperties": False,
}
NUMBER = re.compile(r"\d+(?:[.,/:h]\d+)*")
LIST_MARKER = re.compile(r"(?m)^\s*\d{1,2}[.)]\s")  # "1. Vérifiez..." is not a fact
REPEAT_SIMILARITY = 0.9


def quote_found(quote: str, passage: dict[str, Any], passages: list[dict[str, Any]]) -> bool:
    """The quote is in the passage, or runs over into another chunk of the same file.

    Fixed-size chunks cut sentences, even words ("le pr|oblème"): a sentence quoted across
    the cut is found in the two chunks joined, in either order.
    """
    text = passage["content"]
    if quote_in_passage(quote, text):
        return True
    same_file = [p["content"] for p in passages
                 if p is not passage and p.get("source_file") == passage.get("source_file")]
    return any(quote_in_passage(quote, text + other) or quote_in_passage(quote, other + text) for other in same_file)


@dataclass
class Checked:
    reply: str
    status: str
    evidence: list[dict[str, Any]] = field(default_factory=list)  # verified claims
    problems: list[str] = field(default_factory=list)  # empty: the reply can be sent
    handover: str | None = None  # reason the agent gives for a hand-over offer, if any


def parse_final(raw: str) -> dict[str, Any] | None:
    text = (raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def numbers(text: str) -> set[str]:
    """Numeric tokens, normalized: '14', '12/11/2026', '9h30' -> '9h30'."""
    text = LIST_MARKER.sub(" ", text)
    return {n.replace(",", ".") for n in NUMBER.findall(text)}


def _number_atoms(text: str) -> set[str]:
    """Every digit run: a date 12/11/2026 is allowed if its parts were all seen."""
    return set(re.findall(r"\d+", text))


SEGMENT = re.compile(r"\n|[,;]\s|\.\s")  # a table row, or an item of a row the model put on one line
CONTENT_WORD = re.compile(r"[a-z]{4,}")


def _tokens(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", fold(text)))


def _row_supported(segment: str, passages: list[str]) -> bool:
    """A reply segment that restates a cited passage:
    - word for word, punctuation and case aside ("1er : 350" in "1er : 350 ; 2e : 300"), or
    - one line of it with all the segment's figures and content words (4+ letters): "1 vente duale
      = 2 points" matches the row "- 1 vente duale = 2 points".
    "Top 1 à 3 : 300 euros" matches neither "Top 1 à 3 : 500 euros" nor "Top 4 à 7 : 300 euros"."""
    atoms = _number_atoms(LIST_MARKER.sub(" ", segment))
    if not atoms:
        return False
    tokens = _tokens(segment)
    if len(tokens.split()) >= 2 and any(f" {tokens} " in f" {_tokens(p)} " for p in passages):
        return True
    content = set(CONTENT_WORD.findall(fold(segment)))
    if not content:
        return False
    for passage in passages:
        for line in passage.splitlines():
            if atoms <= _number_atoms(line) and content <= set(CONTENT_WORD.findall(fold(line))):
                return True
    return False


def rows_supported(reply: str, unsupported: list[str], passages: list[str]) -> list[str]:
    """The figures still unsupported once table rows restated from cited passages are accepted."""
    rescued: set[str] = set()
    for segment in SEGMENT.split(reply):
        segment = segment.strip(" -*•\t").replace("**", "")
        if _row_supported(segment, passages):
            rescued |= {n for n in unsupported if _number_atoms(n) <= _number_atoms(segment)}
    return [n for n in unsupported if n not in rescued]


def words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", fold(text)))


def similarity(a: str, b: str) -> float:
    wa, wb = words(a), words(b)
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def check_answer(data: dict[str, Any] | None, passages: list[dict[str, Any]], crm_results: dict[str, str],
                 known_texts: list[str], previous_answer: str = "",
                 earlier_crm: dict[str, str] | None = None) -> Checked:
    """``known_texts``: the seller's messages and earlier answers of the conversation.
    ``earlier_crm``: CRM results carried over from earlier turns; citable, but they do not make
    an uncited answer grounded (only a CRM call of this turn does)."""
    if data is None:
        return Checked("", "unanswerable", problems=["the final answer is not the JSON object asked for"])
    reply = str(data.get("reply") or "").strip()
    status = str(data.get("status") or "").strip().lower()
    if status not in STATUSES:
        status = "other"
    handover = str(data.get("handover") or "none").strip().lower()
    result = Checked(reply, status, handover=handover if handover in HANDOVER_REASONS else None)
    if not reply:
        result.problems.append("the reply is empty")
        return result

    by_id = {p["id"]: p for p in passages}
    cited_crm = False
    for claim in data.get("claims") or []:
        if not isinstance(claim, dict):
            continue
        source = str(claim.get("source") or "").strip().upper()
        quote = str(claim.get("quote") or "").strip()
        if source in crm_results:
            cited_crm = True
            continue
        passage = by_id.get(source)
        if passage and quote and quote_found(quote, passage, passages):
            result.evidence.append({"doc": int(source[1:]), "quote": quote})
        elif passage:
            result.problems.append(f"the quote given for {source} is not found word for word in {source}: "
                                   "copy the passage exactly or remove this claim and the sentence it supports")
        else:
            result.problems.append(f"claim source {source or '(none)'} is not a passage or CRM result of this turn")

    allowed = set()
    for text in [*(e["quote"] for e in result.evidence), *crm_results.values(), *known_texts]:
        allowed |= _number_atoms(text)
    unsupported = sorted(n for n in numbers(reply) if not _number_atoms(n) <= allowed)
    if unsupported:  # rule tables (points, prizes): a row restated from a passage the answer cites
        cited = [by_id[f"K{e['doc']}"]["content"] for e in result.evidence if f"K{e['doc']}" in by_id]
        unsupported = rows_supported(reply, unsupported, cited)
    if unsupported:
        result.problems.append(
            f"these figures or dates have no source in this turn: {', '.join(unsupported)}. Only write figures "
            "that appear in a quoted passage or a CRM result; otherwise remove them")

    fresh_crm = [k for k, v in crm_results.items() if (earlier_crm or {}).get(k) != v]
    if status in ("answered", "partial") and not result.evidence and not cited_crm and not fresh_crm:
        result.problems.append(
            "an answer must rest on a quoted passage (claims with a K source) or a CRM result. Search the "
            "knowledge base, or say that you did not find the information (status unanswerable)")

    if previous_answer and similarity(reply, previous_answer) >= REPEAT_SIMILARITY:
        result.problems.append("the reply repeats your previous answer: answer what the seller says now, "
                               "differently (rephrase your understanding, ask a precise question)")
    return result
