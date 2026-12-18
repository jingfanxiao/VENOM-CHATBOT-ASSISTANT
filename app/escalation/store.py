"""Tickets, their audit events and the outbox, in the assistant's own PostgreSQL.

Ticket life (P8): OPEN ─(BO replies in the workbench)─► RESOLVED ─(seller: solved)─► CLOSED
                                                            └─(seller: not solved)─► OPEN again, same ticket
Every change of status writes its event and its notification in the same transaction.

Creating a ticket and queueing its notification happen in one transaction (transactional
outbox): either both are saved or neither is, so a ticket can never exist without its
notification, and a notification is never sent for a ticket that was rolled back.
The CRM database is not touched: the hand-over only records text for a human.
"""

import json
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import sqlalchemy as sa
from sqlalchemy import text

from app.config import get_settings

SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS support_tickets (
        id SERIAL PRIMARY KEY,
        ref TEXT UNIQUE,
        idempotency_key TEXT NOT NULL UNIQUE,
        conversation_id TEXT NOT NULL,
        user_login TEXT NOT NULL,
        role TEXT NOT NULL,
        reason TEXT NOT NULL,
        question TEXT NOT NULL,
        ai_summary TEXT NOT NULL,
        ai_attempt TEXT,
        sources JSONB NOT NULL DEFAULT '[]'::jsonb,
        status TEXT NOT NULL DEFAULT 'OPEN',
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    "CREATE INDEX IF NOT EXISTS support_tickets_status_idx ON support_tickets (status, created_at DESC)",
    # The seller's message as written, next to the AI's reformulation (added after P7).
    "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS seller_message TEXT NOT NULL DEFAULT ''",
    # P8: where the reply goes when the seller is not online, and the reply itself
    "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS seller_email TEXT",
    "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS human_reply TEXT",
    "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS resolved_by TEXT",
    "ALTER TABLE support_tickets ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMPTZ",
    """
    CREATE TABLE IF NOT EXISTS ticket_events (
        id SERIAL PRIMARY KEY,
        ticket_id INTEGER NOT NULL REFERENCES support_tickets(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        actor TEXT NOT NULL,
        data JSONB NOT NULL DEFAULT '{}'::jsonb,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS outbox (
        id SERIAL PRIMARY KEY,
        kind TEXT NOT NULL,
        payload JSONB NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'PENDING',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        last_error TEXT,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        sent_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS outbox_pending_idx ON outbox (status, next_attempt_at)",
]

TICKET_COLUMNS = ("id, ref, conversation_id, user_login, role, reason, seller_message, question, ai_summary, ai_attempt, "
                  "sources, status, seller_email, human_reply, resolved_by, resolved_at, created_at, updated_at")


class TicketStateError(Exception):
    """The action does not apply to the ticket's current status (answered already, closed...)."""


@dataclass(frozen=True)
class NewTicket:
    idempotency_key: str  # one offer = at most one ticket, even if the node runs twice
    conversation_id: str
    user_login: str
    role: str
    reason: str
    question: str
    ai_summary: str
    ai_attempt: str | None = None
    sources: tuple[str, ...] = ()
    seller_message: str = ""  # as written, redacted
    seller_email: str | None = None  # from the seller's token: where an offline seller gets the reply


def _row(row: Any) -> dict[str, Any]:
    data = dict(row._mapping)
    for key in ("created_at", "updated_at", "sent_at", "next_attempt_at", "resolved_at"):
        if data.get(key) is not None:
            data[key] = data[key].isoformat()
    return data


class TicketStore:
    def __init__(self, engine: sa.Engine) -> None:
        self.engine = engine

    def init_schema(self) -> None:
        with self.engine.begin() as conn:
            for statement in SCHEMA:
                conn.execute(text(statement))

    def create(self, ticket: NewTicket) -> dict[str, Any]:
        """Insert the ticket, its "created" event and its BO notification, atomically.

        Idempotent: the same key returns the existing ticket and queues nothing new.
        """
        with self.engine.begin() as conn:
            row = conn.execute(text("""
                INSERT INTO support_tickets (idempotency_key, conversation_id, user_login, role, reason,
                                             seller_message, seller_email, question, ai_summary, ai_attempt, sources)
                VALUES (:key, :conversation_id, :user_login, :role, :reason,
                        :seller_message, :seller_email, :question, :ai_summary, :ai_attempt, CAST(:sources AS jsonb))
                ON CONFLICT (idempotency_key) DO NOTHING
                RETURNING id
            """), {"key": ticket.idempotency_key, "conversation_id": ticket.conversation_id,
                   "user_login": ticket.user_login, "role": ticket.role, "reason": ticket.reason,
                   "seller_message": ticket.seller_message, "seller_email": ticket.seller_email,
                   "question": ticket.question, "ai_summary": ticket.ai_summary,
                   "ai_attempt": ticket.ai_attempt, "sources": json.dumps(list(ticket.sources))}).first()
            if row is None:  # already created by a previous run of the same offer
                existing = conn.execute(text(f"SELECT {TICKET_COLUMNS} FROM support_tickets "
                                             "WHERE idempotency_key = :key"), {"key": ticket.idempotency_key}).one()
                return _row(existing) | {"created": False}
            ticket_id = row.id
            ref = f"VN-{1000 + ticket_id}"
            conn.execute(text("UPDATE support_tickets SET ref = :ref WHERE id = :id"), {"ref": ref, "id": ticket_id})
            conn.execute(text("INSERT INTO ticket_events (ticket_id, kind, actor, data) "
                              "VALUES (:id, 'created', :actor, CAST(:data AS jsonb))"),
                         {"id": ticket_id, "actor": ticket.user_login, "data": json.dumps({"reason": ticket.reason})})
            conn.execute(text("INSERT INTO outbox (kind, payload, idempotency_key) "
                              "VALUES ('email_bo', CAST(:payload AS jsonb), :key)"),
                         {"payload": json.dumps({"ref": ref}), "key": f"email_bo:{ref}"})
            created = conn.execute(text(f"SELECT {TICKET_COLUMNS} FROM support_tickets WHERE id = :id"),
                                   {"id": ticket_id}).one()
        return _row(created) | {"created": True}

    # ------------------------------------------------------------------ P8: reply, close, reopen

    def _lock(self, conn: Any, ref: str) -> Any:
        row = conn.execute(text("SELECT id, status, user_login FROM support_tickets WHERE ref = :ref FOR UPDATE"),
                           {"ref": ref}).first()
        if row is None:
            raise LookupError(f"ticket {ref} not found")
        return row

    @staticmethod
    def _event(conn: Any, ticket_id: int, kind: str, actor: str, data: dict[str, Any]) -> None:
        conn.execute(text("INSERT INTO ticket_events (ticket_id, kind, actor, data) "
                          "VALUES (:id, :kind, :actor, CAST(:data AS jsonb))"),
                     {"id": ticket_id, "kind": kind, "actor": actor, "data": json.dumps(data, ensure_ascii=False)})

    @staticmethod
    def _queue(conn: Any, kind: str, payload: dict[str, Any], key: str) -> None:
        conn.execute(text("INSERT INTO outbox (kind, payload, idempotency_key) VALUES (:kind, CAST(:payload AS jsonb), :key) "
                          "ON CONFLICT (idempotency_key) DO NOTHING"),
                     {"kind": kind, "payload": json.dumps(payload), "key": key})

    def reply(self, ref: str, reply: str, actor: str) -> dict[str, Any]:
        """The back-office answers: ticket RESOLVED and the delivery to the seller queued, atomically.

        Only an OPEN ticket can be answered (a second click, or two agents at once, get
        TicketStateError). The n-th reply of a ticket (after a reopening) has its own delivery.
        """
        with self.engine.begin() as conn:
            row = self._lock(conn, ref)
            if row.status not in ("OPEN", "IN_PROGRESS"):
                raise TicketStateError(f"ticket {ref} is {row.status}")
            reply_no = 1 + conn.execute(text("SELECT COUNT(*) FROM ticket_events WHERE ticket_id = :id AND kind = 'replied'"),
                                        {"id": row.id}).scalar_one()
            conn.execute(text("""UPDATE support_tickets SET status = 'RESOLVED', human_reply = :reply, resolved_by = :actor,
                                 resolved_at = NOW(), updated_at = NOW() WHERE id = :id"""),
                         {"reply": reply, "actor": actor, "id": row.id})
            self._event(conn, row.id, "replied", actor, {"text": reply, "reply_no": reply_no})
            self._queue(conn, "deliver_reply", {"ref": ref, "reply_no": reply_no}, f"deliver_reply:{ref}:{reply_no}")
        return self.get(ref)

    def close(self, ref: str, login: str) -> dict[str, Any]:
        """The seller says the reply solved it."""
        with self.engine.begin() as conn:
            row = self._lock(conn, ref)
            if row.user_login != login:
                raise LookupError(f"ticket {ref} not found")  # someone else's ticket: as if it did not exist
            if row.status != "RESOLVED":
                raise TicketStateError(f"ticket {ref} is {row.status}")
            conn.execute(text("UPDATE support_tickets SET status = 'CLOSED', updated_at = NOW() WHERE id = :id"),
                         {"id": row.id})
            self._event(conn, row.id, "closed", login, {})
        return self.get(ref)

    def reopen(self, ref: str, login: str, message: str) -> dict[str, Any]:
        """The seller says it is not solved: the same ticket goes back to the back-office."""
        with self.engine.begin() as conn:
            row = self._lock(conn, ref)
            if row.user_login != login:
                raise LookupError(f"ticket {ref} not found")
            if row.status != "RESOLVED":
                raise TicketStateError(f"ticket {ref} is {row.status}")
            reopen_no = 1 + conn.execute(text("SELECT COUNT(*) FROM ticket_events WHERE ticket_id = :id AND kind = 'reopened'"),
                                         {"id": row.id}).scalar_one()
            conn.execute(text("UPDATE support_tickets SET status = 'OPEN', updated_at = NOW() WHERE id = :id"),
                         {"id": row.id})
            self._event(conn, row.id, "reopened", login, {"message": message})
            self._queue(conn, "email_bo", {"ref": ref, "reopened": True}, f"email_bo:{ref}:reopen:{reopen_no}")
        return self.get(ref)

    def add_event(self, ref: str, kind: str, actor: str, data: dict[str, Any]) -> None:
        with self.engine.begin() as conn:
            self._event(conn, self._lock(conn, ref).id, kind, actor, data)

    def list_for_seller(self, login: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.engine.connect() as conn:
            return [_row(r) for r in conn.execute(text(
                f"SELECT {TICKET_COLUMNS} FROM support_tickets WHERE user_login = :login "
                "ORDER BY updated_at DESC LIMIT :limit"), {"login": login, "limit": limit})]

    def list(self, status: str | None = None, limit: int = 200) -> list[dict[str, Any]]:
        query = f"SELECT {TICKET_COLUMNS} FROM support_tickets"
        params: dict[str, Any] = {"limit": limit}
        if status:
            query += " WHERE status = :status"
            params["status"] = status
        query += " ORDER BY created_at DESC LIMIT :limit"
        with self.engine.connect() as conn:
            return [_row(r) for r in conn.execute(text(query), params)]

    def get(self, ref: str) -> dict[str, Any] | None:
        with self.engine.connect() as conn:
            row = conn.execute(text(f"SELECT {TICKET_COLUMNS} FROM support_tickets WHERE ref = :ref"),
                               {"ref": ref}).first()
            if row is None:
                return None
            ticket = _row(row)
            ticket["events"] = [_row(e) for e in conn.execute(text(
                "SELECT kind, actor, data, created_at FROM ticket_events WHERE ticket_id = :id ORDER BY id"),
                {"id": ticket["id"]})]
            ticket["notifications"] = [_row(o) for o in conn.execute(text(
                "SELECT kind, status, attempts, last_error, created_at, sent_at FROM outbox "
                "WHERE payload->>'ref' = :ref ORDER BY id"), {"ref": ref})]
        return ticket


@lru_cache
def get_ticket_store() -> TicketStore:
    """Process-wide store on the assistant database; creates its tables once."""
    store = TicketStore(sa.create_engine(get_settings().database_url, pool_pre_ping=True))
    store.init_schema()
    return store
