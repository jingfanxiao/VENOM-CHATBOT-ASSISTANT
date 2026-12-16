"""Verbatim quote check, used by the agent's grounding check (app/agent/grounding.py).

A knowledge-base fact may only be sent if the model quotes the passage it comes from and
the quote is found, word for word after normalization, in that passage.
"""

import re
import unicodedata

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
