"""Outbox worker: sends the queued notifications, with retries.

Rows are claimed with FOR UPDATE SKIP LOCKED, so two workers never send the same row.
A failed send is retried with exponential backoff (30 s, 60 s, 120 s...); after
MAX_ATTEMPTS the row is marked DEAD and stays visible on the ticket in the workbench.
Sending is at-least-once: if the process dies after the SMTP send and before the
commit, the e-mail is sent again on restart. A duplicate notification is harmless.
"""

import asyncio
import logging
from typing import Any

from sqlalchemy import text

from app.escalation.notifier import Notifier
from app.escalation.store import TicketStore

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 5
BASE_DELAY_SECONDS = 30


def process_once(store: TicketStore, notifier: Notifier, batch: int = 10) -> dict[str, int]:
    counts = {"sent": 0, "retry": 0, "dead": 0}
    with store.engine.begin() as conn:
        rows = conn.execute(text("""
            SELECT id, kind, payload, attempts FROM outbox
            WHERE status = 'PENDING' AND next_attempt_at <= NOW()
            ORDER BY id LIMIT :batch FOR UPDATE SKIP LOCKED
        """), {"batch": batch}).all()
        for row in rows:
            try:
                deliver(store, notifier, row.kind, row.payload)
            except Exception as exc:  # noqa: BLE001 - any failure is retried, then marked DEAD
                attempts = row.attempts + 1
                dead = attempts >= MAX_ATTEMPTS
                conn.execute(text("""
                    UPDATE outbox SET attempts = :attempts, last_error = :error,
                        status = CASE WHEN :dead THEN 'DEAD' ELSE 'PENDING' END,
                        next_attempt_at = NOW() + make_interval(secs => :delay)
                    WHERE id = :id
                """), {"attempts": attempts, "error": f"{type(exc).__name__}: {exc}"[:300], "dead": dead,
                       "delay": BASE_DELAY_SECONDS * 2 ** (attempts - 1), "id": row.id})
                counts["dead" if dead else "retry"] += 1
                logger.warning("outbox %s %s failed (attempt %s): %s", row.id, row.kind, attempts, exc)
                continue
            conn.execute(text("UPDATE outbox SET status = 'SENT', attempts = attempts + 1, sent_at = NOW(), "
                              "last_error = NULL WHERE id = :id"), {"id": row.id})
            counts["sent"] += 1
    return counts


def deliver(store: TicketStore, notifier: Notifier, kind: str, payload: dict[str, Any]) -> None:
    if kind == "email_bo":
        ticket = store.get(payload["ref"])
        if ticket is None:
            raise LookupError(f"ticket {payload['ref']} not found")
        notifier.notify_bo(ticket)
    else:
        raise ValueError(f"unknown outbox kind {kind!r}")


async def run_forever(store: TicketStore, notifier: Notifier, every_seconds: float = 5) -> None:
    """Background loop started with the API (one process is enough for the demo)."""
    while True:
        try:
            counts = await asyncio.to_thread(process_once, store, notifier)
            if any(counts.values()):
                logger.info("outbox: %s", counts)
        except Exception:  # the loop must survive a database restart
            logger.exception("outbox worker iteration failed")
        await asyncio.sleep(every_seconds)
