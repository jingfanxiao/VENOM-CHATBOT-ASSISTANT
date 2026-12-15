"""Remove end-customer personal data from text that leaves the assistant (the BO e-mail).

The workbench, behind authentication, shows the full conversation: the back-office may
need a contract reference to investigate. The e-mail goes to a mailbox and can be
forwarded, so it carries no phone number, e-mail address, meter number or IBAN.
"""

import re

MASK = "[masqué]"
PATTERNS = [
    re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"),  # e-mail address
    re.compile(r"\bFR\d{2}(?:\s?[0-9A-Z]{4}){5}\s?[0-9A-Z]{3}\b", re.IGNORECASE),  # IBAN
    re.compile(r"(?<!\d)\d{14}(?!\d)"),  # PDL / PCE meter number
    re.compile(r"(?<!\d)(?:\+33\s?|0033\s?|0)[1-9](?:[\s.-]?\d{2}){4}(?!\d)"),  # French phone number
]


def redact(text: str | None) -> str:
    if not text:
        return ""
    for pattern in PATTERNS:
        text = pattern.sub(MASK, text)
    return text
