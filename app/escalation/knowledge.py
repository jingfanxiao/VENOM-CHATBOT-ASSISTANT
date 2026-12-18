"""Knowledge capture (P9): an approved back-office answer becomes a searchable passage.

    BO replies, ticks "for the knowledge base" ─► kb_candidates DRAFT (same transaction as the reply)
    reviewer rewrites it as a general rule, no case details ─► APPROVED
        └─► one document "FAQ back-office VN-1042" in kb_parents / kb_children (same transaction)
    withdrawn ─► its passages are deleted; the candidate and the audit events stay

The approved text is kept in kb_candidates: a full re-ingestion (which empties the KB tables)
puts every approved entry back (``reingest_approved``). The regression case of an entry is its
seller's question with the approved answer as reference (``regression_cases``).
"""

import json
from collections.abc import Callable
from typing import Any

from sqlalchemy import text

from app.escalation.redact import redact
from app.rag.chunking import chunk_markdown
from app.rag.embeddings import embed, to_pgvector

FAQ_SOURCE = "support_faq"
FAQ_PREFIX = "FAQ back-office"


class PersonalDataError(ValueError):
    """The text still holds customer contact data (phone, e-mail, PDL, IBAN)."""


def check_no_personal_data(*texts: str) -> None:
    for value in texts:
        if redact(value) != value:
            raise PersonalDataError("customer contact data left in the text")


def source_name(candidate: dict[str, Any]) -> str:
    return f"{FAQ_PREFIX} {candidate['ref']}" + (f"-{candidate['reply_no']}" if candidate["reply_no"] > 1 else "")


def document(candidate: dict[str, Any]) -> str:
    return f"Question : {candidate['question']}\nRéponse du back-office : {candidate['answer']}"


def add_to_kb(conn: Any, candidate: dict[str, Any], embed_fn: Callable[[list[str]], list[list[float]]] = embed) -> int:
    """Insert the entry as one small document; returns the number of passages written."""
    name = source_name(candidate)
    meta = {"source": FAQ_SOURCE, "candidate_id": candidate["id"], "ticket": candidate["ref"],
            "kb_version": candidate["kb_version"], "reviewed_by": candidate["reviewer"],
            "reviewed_at": str(candidate["reviewed_at"])}
    parents = chunk_markdown(document(candidate), source_name=name, mode="standard")
    texts = [child.content for parent in parents for child in parent.children]
    vectors = iter(embed_fn(texts))
    written = 0
    for parent in parents:
        parent_id = conn.execute(text("""
            INSERT INTO kb_parents (source_file, parent_index, content, metadata)
            VALUES (:source, :index, :content, CAST(:meta AS jsonb)) RETURNING id
        """), {"source": name, "index": parent.index, "content": parent.content,
               "meta": json.dumps(parent.metadata | meta)}).scalar_one()
        for child in parent.children:
            conn.execute(text("""
                INSERT INTO kb_children (parent_id, source_file, child_index, content, embedding, metadata)
                VALUES (:parent_id, :source, :index, :content, CAST(:embedding AS vector), CAST(:meta AS jsonb))
            """), {"parent_id": parent_id, "source": name, "index": child.index, "content": child.content,
                   "embedding": to_pgvector(next(vectors)), "meta": json.dumps(child.metadata | meta)})
            written += 1
    return written


def remove_from_kb(conn: Any, candidate_id: int) -> int:
    """Delete the entry's passages (children go with their parent)."""
    return conn.execute(text("DELETE FROM kb_parents WHERE metadata->>'source' = :source "
                             "AND (metadata->>'candidate_id')::int = :id"),
                        {"source": FAQ_SOURCE, "id": candidate_id}).rowcount


def reingest_approved(conn: Any, embed_fn: Callable[[list[str]], list[list[float]]] = embed) -> int:
    """After a full re-ingestion: put back every approved entry."""
    rows = conn.execute(text("SELECT id, ref, reply_no, question, answer, reviewer, reviewed_at, kb_version "
                             "FROM kb_candidates WHERE status = 'APPROVED' ORDER BY kb_version")).all()
    return sum(add_to_kb(conn, dict(r._mapping), embed_fn) for r in rows)


REGRESSION_COLUMNS = ["id", "categorie", "role", "user_name", "tours", "attendu", "reponse_reference",
                      "doit_contenir", "ne_doit_pas_contenir", "critique", "cachee", "notes"]


def regression_cases(candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    """One case per approved entry, in the format of eval/tests_regression.csv.

    The question is the seller's own wording (redacted), not the reviewer's rewrite: the case
    checks that the question which needed a person is now answered by the assistant.
    """
    cases = []
    for c in candidates:
        if c["status"] != "APPROVED":
            continue
        cases.append({"id": f"KBF-{c['ref']}-{c['reply_no']}", "categorie": "kb_faq", "role": "salesman",
                      "user_name": "", "tours": redact(c["seller_question"]), "attendu": "repondre",
                      "reponse_reference": c["answer"], "doit_contenir": "", "ne_doit_pas_contenir": "",
                      "critique": "", "cachee": "",
                      "notes": f"FAQ back-office v{c['kb_version']}, validée par {c['reviewer']}"})
    return cases
