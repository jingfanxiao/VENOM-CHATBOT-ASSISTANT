"""How the back-office is told that a ticket is waiting.

The workbench is where the back-office reads and answers tickets; the e-mail is only a
notification with a link. ``Notifier`` is the seam: Teams, Slack or the company's own
CRM notifications would be another implementation, with no change to the ticket code.
"""

import smtplib
from email.message import EmailMessage
from typing import Any, Protocol

from app.config import get_settings
from app.escalation.redact import redact

REASON_LABELS = {
    "unanswerable": "l'assistant n'a pas trouvé la réponse",
    "dissatisfied": "le vendeur n'est pas satisfait de la réponse",
    "wants_human": "le vendeur demande le back-office",
    "compliance": "situation sensible (réclamation, litige, client vulnérable)",
    "action": "demande d'opération dans le CRM",
}


class Notifier(Protocol):
    def notify_bo(self, ticket: dict[str, Any]) -> None: ...


def bo_email(ticket: dict[str, Any]) -> EmailMessage:
    """The notification: no end-customer data, a link to the ticket in the workbench."""
    settings = get_settings()
    question = redact(ticket["question"])
    msg = EmailMessage()
    msg["From"] = settings.mail_from
    msg["To"] = settings.bo_mailbox
    msg["Subject"] = f"[{ticket['ref']}] Question vendeur : {question[:60]}"
    attempt = redact(ticket.get("ai_attempt"))
    lines = [
        f"Nouveau ticket {ticket['ref']} de {ticket['user_login']} ({ticket['role']}).",
        f"Motif : {REASON_LABELS.get(ticket['reason'], ticket['reason'])}.",
        "",
        f"Question : {question}",
        "",
        f"Résumé : {redact(ticket['ai_summary'])}",
    ]
    if attempt:
        lines += ["", f"Réponse déjà donnée par l'assistant : {attempt}"]
    lines += ["", f"Traiter le ticket : {settings.public_base_url}/bo#{ticket['ref']}"]
    msg.set_content("\n".join(lines))
    return msg


class EmailNotifier:
    def __init__(self, host: str | None = None, port: int | None = None, timeout: float = 10) -> None:
        settings = get_settings()
        self.host, self.port, self.timeout = host or settings.smtp_host, port or settings.smtp_port, timeout

    def notify_bo(self, ticket: dict[str, Any]) -> None:
        with smtplib.SMTP(self.host, self.port, timeout=self.timeout) as smtp:
            smtp.send_message(bo_email(ticket))
