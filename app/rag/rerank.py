"""Pluggable reranking module supporting no-op (RRF only) and local CrossEncoder."""

from dataclasses import dataclass, field
import logging
from typing import Protocol

logger = logging.getLogger(__name__)


@dataclass
class RetrievedDocument:
    """Represents a retrieved parent document with relevance metadata."""

    parent_id: int
    source_file: str
    content: str
    score: float
    matched_child_content: str = ""
    metadata: dict = field(default_factory=dict)


class BaseReranker(Protocol):
    """Protocol for reranker implementations."""

    def rerank(
        self,
        query: str,
        documents: list[RetrievedDocument],
        top_k: int,
    ) -> list[RetrievedDocument]:
        """Rerank candidate documents and return the top_k items."""
        ...


class NoOpReranker:
    """Pass-through reranker that preserves upstream RRF ordering."""

    def rerank(
        self,
        query: str,
        documents: list[RetrievedDocument],
        top_k: int,
    ) -> list[RetrievedDocument]:
        """Return top_k documents without modifying RRF scores."""
        return documents[:top_k]


class LocalCrossEncoderReranker:
    """Local CrossEncoder reranker (e.g., BAAI/bge-reranker-v2-m3)."""

    def __init__(self, model_name: str = "BAAI/bge-reranker-v2-m3") -> None:
        self.model_name = model_name
        self._model = None

    def _load_model(self):
        """Lazy-load sentence-transformers CrossEncoder on first use."""
        if self._model is None:
            try:
                from sentence_transformers import CrossEncoder
            except ImportError as exc:
                raise ImportError(
                    "Local reranker requires optional dependencies. "
                    "Install with: pip install -e '.[rerank-local]'"
                ) from exc
            logger.info("Loading local reranker model: %s", self.model_name)
            self._model = CrossEncoder(self.model_name)
        return self._model

    def rerank(
        self,
        query: str,
        documents: list[RetrievedDocument],
        top_k: int,
    ) -> list[RetrievedDocument]:
        """Score (query, document) pairs using the local CrossEncoder."""
        if not documents:
            return []

        model = self._load_model()
        pairs = [(query, doc.content) for doc in documents]
        scores = model.predict(pairs)

        reranked: list[RetrievedDocument] = []
        for doc, score in zip(documents, scores):
            reranked.append(
                RetrievedDocument(
                    parent_id=doc.parent_id,
                    source_file=doc.source_file,
                    content=doc.content,
                    score=float(score),
                    matched_child_content=doc.matched_child_content,
                    metadata={**doc.metadata, "rerank_provider": "local"},
                )
            )

        reranked.sort(key=lambda item: item.score, reverse=True)
        return reranked[:top_k]


def get_reranker(
    provider: str = "none",
    model_name: str = "BAAI/bge-reranker-v2-m3",
) -> BaseReranker:
    """Factory returning the configured reranker instance."""
    normalized = (provider or "none").strip().lower()
    if normalized == "local":
        return LocalCrossEncoderReranker(model_name=model_name)
    return NoOpReranker()
