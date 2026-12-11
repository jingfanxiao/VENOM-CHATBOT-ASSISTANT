"""Pluggable reranking module: no-op (RRF only), local CrossEncoder, or hosted DashScope."""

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


DASHSCOPE_NATIVE_URL = (
    "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
)


class DashScopeReranker:
    """Hosted reranker via Alibaba Cloud Model Studio (DashScope), e.g. qwen3-rerank.

    Supports both the native endpoint (body wrapped in ``input`` / ``parameters``)
    and the OpenAI-compatible ``/compatible-api/v1/reranks`` endpoint (flat body),
    selected from the URL. On any API failure it degrades to the upstream RRF
    order without marking documents as reranked, so no uncalibrated score is
    mistaken for a rerank score downstream.
    """

    def __init__(
        self,
        api_key: str,
        model_name: str = "qwen3-rerank",
        api_url: str = DASHSCOPE_NATIVE_URL,
        timeout_s: float = 10.0,
        max_retries: int = 1,
        http_client=None,
    ) -> None:
        if not api_key:
            raise ValueError("DASHSCOPE_API_KEY is required for the dashscope reranker.")
        self.api_key = api_key
        self.model_name = model_name
        self.api_url = api_url
        self.timeout_s = timeout_s
        self.max_retries = max_retries
        self._http = http_client

    @property
    def _is_openai_compatible(self) -> bool:
        return "compatible-api" in self.api_url

    def _build_payload(self, query: str, texts: list[str]) -> dict:
        if self._is_openai_compatible:
            return {"model": self.model_name, "query": query, "documents": texts, "top_n": len(texts)}
        return {
            "model": self.model_name,
            "input": {"query": query, "documents": texts},
            "parameters": {"top_n": len(texts), "return_documents": False},
        }

    @staticmethod
    def _parse_results(body: dict) -> list[dict]:
        results = body.get("results")
        if results is None:
            results = (body.get("output") or {}).get("results")
        if results is None:
            raise ValueError(f"Unexpected rerank response: {str(body)[:200]}")
        return results

    def _post(self, payload: dict) -> dict:
        import httpx

        client = self._http or httpx.Client(timeout=self.timeout_s)
        try:
            response = client.post(
                self.api_url,
                json=payload,
                headers={"Authorization": f"Bearer {self.api_key}"},
            )
            response.raise_for_status()
            return response.json()
        finally:
            if self._http is None:
                client.close()

    def rerank(
        self,
        query: str,
        documents: list[RetrievedDocument],
        top_k: int,
    ) -> list[RetrievedDocument]:
        """Score candidates with the hosted model; fall back to RRF order on failure."""
        if not documents:
            return []

        payload = self._build_payload(query, [doc.content for doc in documents])
        body: dict | None = None
        last_error: Exception | None = None
        for _ in range(self.max_retries + 1):
            try:
                body = self._post(payload)
                results = self._parse_results(body)
                break
            except Exception as exc:  # network, HTTP status, or schema errors
                last_error = exc
        else:
            logger.warning("DashScope rerank failed, keeping RRF order: %s", last_error)
            return documents[:top_k]

        usage = (body or {}).get("usage", {})
        reranked: list[RetrievedDocument] = []
        for item in results:
            doc = documents[int(item["index"])]
            reranked.append(
                RetrievedDocument(
                    parent_id=doc.parent_id,
                    source_file=doc.source_file,
                    content=doc.content,
                    score=float(item["relevance_score"]),
                    matched_child_content=doc.matched_child_content,
                    metadata={
                        **doc.metadata,
                        "rerank_provider": "dashscope",
                        "rerank_model": self.model_name,
                        "rerank_tokens": usage.get("total_tokens"),
                    },
                )
            )

        reranked.sort(key=lambda item: item.score, reverse=True)
        return reranked[:top_k]


def get_reranker(
    provider: str = "none",
    model_name: str = "BAAI/bge-reranker-v2-m3",
) -> BaseReranker:
    """Factory returning the configured reranker instance.

    provider: "none" (RRF only), "local" (bge CrossEncoder), or "dashscope" (qwen3-rerank).
    """
    normalized = (provider or "none").strip().lower()
    if normalized == "local":
        return LocalCrossEncoderReranker(model_name=model_name)
    if normalized == "dashscope":
        from app.config import get_settings

        settings = get_settings()
        return DashScopeReranker(
            api_key=settings.dashscope_api_key,
            model_name=settings.dashscope_rerank_model,
            api_url=settings.dashscope_rerank_url,
        )
    return NoOpReranker()
