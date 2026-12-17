"""Hybrid retriever combining pgvector cosine search and PostgreSQL French FTS via RRF.

If the embedding of the query fails (provider down, no credit), the search goes on with the
French full-text search alone: fewer synonyms found, but the assistant keeps answering.
"""

import argparse
import datetime as dt
import logging
from typing import Any

import sqlalchemy as sa
from sqlalchemy import text

from app.config import get_settings
from app.rag.embeddings import embed, embedding_model_id, to_pgvector
from app.rag.rerank import BaseReranker, RetrievedDocument, get_reranker

RRF_K = 60
logger = logging.getLogger(__name__)


# Documents still valid on :today (documents without validity are always kept).
CURRENT_ONLY = "WHERE (metadata->>'valid_until') IS NULL OR (metadata->>'valid_until') >= :today"


class EmbeddingMismatch(RuntimeError):
    """The knowledge base was ingested with another embedding model than the one configured."""


def fuse_rrf_by_parent(
    vector_hits: list[dict[str, Any]],
    fts_hits: list[dict[str, Any]],
    rrf_k: int = RRF_K,
) -> list[dict[str, Any]]:
    """Fuse vector and full-text child hits into deduplicated parent rankings via RRF.

    Each input list must be pre-sorted from best to worst rank.
    """
    parent_scores: dict[int, float] = {}
    best_child_by_parent: dict[int, dict[str, Any]] = {}

    def _accumulate(hits: list[dict[str, Any]], source_label: str) -> None:
        seen_in_list: set[int] = set()
        for rank, hit in enumerate(hits, start=1):
            pid = int(hit["parent_id"])
            # Prevent multiple children of the same parent from inflating a single list's rank
            if pid in seen_in_list:
                continue
            seen_in_list.add(pid)

            contribution = 1.0 / (rrf_k + rank)
            parent_scores[pid] = parent_scores.get(pid, 0.0) + contribution

            if pid not in best_child_by_parent:
                best_child_by_parent[pid] = {
                    "parent_id": pid,
                    "source_file": hit["source_file"],
                    "matched_child_content": hit["content"],
                    "matched_sources": [source_label],
                }
            elif source_label not in best_child_by_parent[pid]["matched_sources"]:
                best_child_by_parent[pid]["matched_sources"].append(source_label)

    _accumulate(vector_hits, "vector")
    _accumulate(fts_hits, "fts")

    ranked = []
    for pid, score in parent_scores.items():
        entry = best_child_by_parent[pid]
        entry["rrf_score"] = score
        ranked.append(entry)

    ranked.sort(key=lambda item: item["rrf_score"], reverse=True)
    return ranked


class HybridRetriever:
    """Executes vector + French FTS hybrid retrieval with parent hydration and reranking."""

    def __init__(
        self,
        reranker: BaseReranker | None = None,
        candidate_k: int = 20,
    ) -> None:
        self.settings = get_settings()
        self.engine = sa.create_engine(self.settings.database_url)
        self.candidate_k = candidate_k
        self._check_embedding_model()

        if reranker is not None:
            self.reranker = reranker
        else:
            self.reranker = get_reranker(provider=self.settings.reranker_provider)

    def _check_embedding_model(self) -> None:
        with self.engine.connect() as conn:
            stored = None
            if conn.execute(text("SELECT to_regclass('kb_meta')")).scalar():  # older databases: none
                stored = conn.execute(text(
                    "SELECT value FROM kb_meta WHERE key = 'embedding_model'")).scalar()
        if stored and stored != embedding_model_id():
            raise EmbeddingMismatch(
                f"the knowledge base was ingested with {stored} but the configured model is "
                f"{embedding_model_id()}: re-ingest with python -m app.rag.ingest")

    def _embed_query(self, query: str) -> str | None:
        """The query as a pgvector literal, or None when the embedding fails (FTS only)."""
        try:
            return to_pgvector(embed([query])[0])
        except Exception as exc:  # noqa: BLE001 - provider down or out of credit: degrade, do not fail
            logger.warning("query embedding failed, full-text search only: %s", str(exc)[:200])
            return None

    def _vector_search(self, conn: sa.Connection, vec_literal: str,
                       current_on: dt.date | None = None) -> list[dict[str, Any]]:
        """Retrieve top child candidates by cosine distance."""
        rows = conn.execute(
            text(
                f"""
                SELECT id, parent_id, source_file, content,
                       1 - (embedding <=> CAST(:qvec AS vector)) AS similarity
                FROM kb_children
                {CURRENT_ONLY if current_on else ""}
                ORDER BY embedding <=> CAST(:qvec AS vector)
                LIMIT :limit;
                """
            ),
            {"qvec": vec_literal, "limit": self.candidate_k, "today": (current_on or dt.date.min).isoformat()},
        ).mappings()
        return [dict(r) for r in rows]

    def _fts_search(self, conn: sa.Connection, query: str,
                    current_on: dt.date | None = None) -> list[dict[str, Any]]:
        """Retrieve top child candidates by PostgreSQL French full-text search."""
        rows = conn.execute(
            text(
                f"""
                SELECT id, parent_id, source_file, content,
                       ts_rank_cd(fts_french, websearch_to_tsquery('french', :query)) AS fts_rank
                FROM kb_children
                WHERE fts_french @@ websearch_to_tsquery('french', :query)
                {"AND " + CURRENT_ONLY.removeprefix("WHERE ") if current_on else ""}
                ORDER BY fts_rank DESC
                LIMIT :limit;
                """
            ),
            {"query": query, "limit": self.candidate_k, "today": (current_on or dt.date.min).isoformat()},
        ).mappings()
        return [dict(r) for r in rows]

    def _hydrate_parents(
        self,
        conn: sa.Connection,
        fused_candidates: list[dict[str, Any]],
    ) -> list[RetrievedDocument]:
        """Fetch full parent content for fused parent IDs while preserving order."""
        if not fused_candidates:
            return []

        parent_ids = [c["parent_id"] for c in fused_candidates]
        rows = conn.execute(
            text(
                """
                SELECT id, source_file, content, metadata
                FROM kb_parents
                WHERE id = ANY(:parent_ids);
                """
            ),
            {"parent_ids": parent_ids},
        ).mappings()
        parent_map = {int(r["id"]): dict(r) for r in rows}

        docs: list[RetrievedDocument] = []
        for cand in fused_candidates:
            pid = cand["parent_id"]
            parent_row = parent_map.get(pid)
            if not parent_row:
                continue
            docs.append(
                RetrievedDocument(
                    parent_id=pid,
                    source_file=parent_row["source_file"],
                    content=parent_row["content"],
                    score=float(cand["rrf_score"]),
                    matched_child_content=cand["matched_child_content"],
                    metadata={
                        **(parent_row.get("metadata") or {}),
                        "matched_sources": cand["matched_sources"],
                    },
                )
            )
        return docs

    def retrieve(self, query: str, top_k: int = 8, current_on: dt.date | None = None) -> list[RetrievedDocument]:
        """Run hybrid search (vector + French FTS), RRF fusion, parent hydration, and reranking.

        ``current_on``: leave out documents whose validity ended before this date (finished
        challenges); None keeps everything (the evaluation's KB check, questions about the past).
        """
        if not query or not query.strip():
            return []

        vec_literal = self._embed_query(query)
        with self.engine.connect() as conn:
            vector_hits = self._vector_search(conn, vec_literal, current_on) if vec_literal else []
            fts_hits = self._fts_search(conn, query, current_on)
            fused = fuse_rrf_by_parent(vector_hits, fts_hits, rrf_k=RRF_K)
            # Hydrate more than top_k so the reranker has enough candidates (12 parents: the
            # baseline of docs/03-eval-log.md, hit@8 0.984 with mistral-embed + qwen3-rerank).
            candidates = self._hydrate_parents(conn, fused[: max(top_k + 4, 12)])

        return self.reranker.rerank(query=query, documents=candidates, top_k=top_k)


def main() -> None:
    """CLI entrypoint to interactively test hybrid retrieval."""
    parser = argparse.ArgumentParser(description="Test hybrid retrieval against pgvector + French FTS.")
    parser.add_argument("query", type=str, help="User query in French or English.")
    parser.add_argument("--top-k", type=int, default=8, help="Number of parent documents to return.")
    parser.add_argument(
        "--reranker",
        choices=["none", "dashscope"],
        default="none",
        help="Reranker provider to use for this query.",
    )
    args = parser.parse_args()

    retriever = HybridRetriever(reranker=get_reranker(provider=args.reranker))
    results = retriever.retrieve(query=args.query, top_k=args.top_k)

    print(f"\nQuery: {args.query}")
    print(f"Returned {len(results)} parent documents:\n")
    for idx, doc in enumerate(results, start=1):
        sources = ",".join(doc.metadata.get("matched_sources", []))
        preview = doc.content.replace("\n", " ")[:180]
        print(f"[{idx}] score={doc.score:.5f} | sources=[{sources}] | file={doc.source_file}")
        print(f"    snippet: {preview}...\n")


if __name__ == "__main__":
    main()
