"""Answerability gate: parse the structured docs answer and verify its evidence.

The generator returns a status (answered / partial / unanswerable), the answer and
short verbatim quotes from the excerpts. Quotes are checked in code against the
retrieved passages: an "answered" or "partial" status with no verifiable quote is
downgraded to "unanswerable", so the seller never gets an ungrounded answer.
"""

import json
import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

STATUSES = ("answered", "partial", "unanswerable")
MIN_QUOTE_CHARS = 15


def normalize(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse whitespace."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


SENTENCE_END = re.compile(r"(?<=[.!?;])\s+")
ELLIPSIS = re.compile(r"\[\s*(?:\.\.\.|…)\s*\]|\(\s*(?:\.\.\.|…)\s*\)|\.\.\.|…")


def quote_in_passage(quote: str, passage: str) -> bool:
    """True if the quote appears verbatim in the passage, after normalization.

    Models often join two parts of a passage, with an ellipsis ("[...]") or simply one
    sentence after another when they are not adjacent in the passage: each part and each
    sentence is checked on its own, and every one must be found verbatim. Parts shorter
    than MIN_QUOTE_CHARS are ignored, and at least one part must be long enough.
    """
    haystack = normalize(passage)
    pieces = [s for part in ELLIPSIS.split(quote) for s in SENTENCE_END.split(part)]
    parts = [normalize(part) for part in pieces]
    parts = [part for part in parts if len(part) >= MIN_QUOTE_CHARS]
    return bool(parts) and all(part in haystack for part in parts)


@dataclass
class GroundedAnswer:
    status: str
    answer: str
    evidence: list[dict[str, Any]] = field(default_factory=list)  # verified quotes only
    model_status: str = ""  # status before verification
    quotes_total: int = 0
    reason: str = ""


def _parse(raw: str) -> dict[str, Any] | None:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, flags=re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def verify(raw: str, passages: list[str]) -> GroundedAnswer:
    """Parse the generator output and keep only the quotes found in the cited passage."""
    data = _parse(raw)
    if data is None:
        return GroundedAnswer("unanswerable", "", reason="unparseable_output")

    status = str(data.get("status", "")).strip().lower()
    if status not in STATUSES:
        return GroundedAnswer("unanswerable", "", reason=f"unknown_status:{status[:30]}")
    answer = str(data.get("answer") or "").strip()

    quotes = data.get("evidence") or []
    verified: list[dict[str, Any]] = []
    for item in quotes if isinstance(quotes, list) else []:
        if not isinstance(item, dict):
            continue
        quote = str(item.get("quote") or "")
        try:
            doc = int(item.get("doc"))
        except (TypeError, ValueError):
            continue
        if 1 <= doc <= len(passages) and quote_in_passage(quote, passages[doc - 1]):
            verified.append({"doc": doc, "quote": quote})

    result = GroundedAnswer(status, answer, verified, model_status=status, quotes_total=len(quotes))
    if status == "unanswerable":
        result.reason = "model_unanswerable"
    elif not answer:
        result.status, result.reason = "unanswerable", "empty_answer"
    elif not verified:
        result.status, result.reason = "unanswerable", "no_verified_evidence"
    return result
