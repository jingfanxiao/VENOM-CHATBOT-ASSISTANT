"""Unit tests for RRF fusion and parent deduplication logic."""

from app.rag.rerank import NoOpReranker, RetrievedDocument
from app.rag.retrieve import fuse_rrf_by_parent


def test_fuse_rrf_prioritizes_dual_hits() -> None:
    """A parent hit by both vector and FTS should outrank a single-channel hit."""
    vector_hits = [
        {"parent_id": 10, "source_file": "a.md", "content": "child 10"},
        {"parent_id": 20, "source_file": "b.md", "content": "child 20"},
    ]
    fts_hits = [
        {"parent_id": 20, "source_file": "b.md", "content": "child 20 exact"},
        {"parent_id": 30, "source_file": "c.md", "content": "child 30"},
    ]

    fused = fuse_rrf_by_parent(vector_hits, fts_hits, rrf_k=60)

    assert fused[0]["parent_id"] == 20
    assert set(fused[0]["matched_sources"]) == {"vector", "fts"}
    assert len(fused) == 3


def test_fuse_rrf_deduplicates_multiple_children_same_parent() -> None:
    """Multiple child chunks from the same parent in one list only count once."""
    vector_hits = [
        {"parent_id": 1, "source_file": "a.md", "content": "c1"},
        {"parent_id": 1, "source_file": "a.md", "content": "c2"},
        {"parent_id": 2, "source_file": "b.md", "content": "c3"},
    ]
    fused = fuse_rrf_by_parent(vector_hits, [], rrf_k=60)

    assert len(fused) == 2
    assert fused[0]["parent_id"] == 1
    assert fused[0]["rrf_score"] == 1.0 / 61.0


def test_noop_reranker_truncates_to_top_k() -> None:
    """NoOpReranker preserves upstream order and truncates to top_k."""
    docs = [
        RetrievedDocument(parent_id=i, source_file=f"{i}.md", content="x", score=1.0 / i)
        for i in range(1, 6)
    ]
    reranked = NoOpReranker().rerank("query", docs, top_k=2)
    assert [d.parent_id for d in reranked] == [1, 2]
