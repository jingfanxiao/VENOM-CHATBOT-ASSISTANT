"""Embeddings of the knowledge base: one function for ingestion and for retrieval.

EMBEDDING_PROVIDER selects the model:
- "local" (default): BAAI/bge-m3 run on this machine with sentence-transformers. Free, no
  account to top up, and the seller's question never leaves the server. Multilingual (French),
  1024 dimensions, same family as the local reranker (bge-reranker-v2-m3).
- "mistral": the mistral-embed API (1024 dimensions too).

Vectors of two models are not comparable even with the same size: the knowledge base must be
searched with the model it was ingested with. Ingestion records the model in ``kb_meta`` and
the retriever refuses a mismatch instead of returning silently wrong passages.
"""

import os
import threading
from typing import Any

from app.config import get_settings

EMBEDDING_DIM = 1024
BATCH_SIZE = 32

_local_model: Any = None
_local_lock = threading.Lock()  # the eval and the API call it from several threads


def embedding_model_id() -> str:
    """'local:BAAI/bge-m3' or 'mistral:mistral-embed': what kb_meta records."""
    settings = get_settings()
    if settings.embedding_provider == "mistral":
        return f"mistral:{settings.mistral_embed_model}"
    return f"local:{settings.local_embed_model}"


def _local() -> Any:
    global _local_model
    with _local_lock:
        if _local_model is None:
            # The tokenizer's Rust thread pool deadlocked on the first encode (sampled: all
            # workers waiting on a latch); queries are short, one thread is enough.
            os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
            from sentence_transformers import SentenceTransformer

            # CPU: on Apple GPUs (MPS) every new input length recompiled kernels (21 s a query,
            # 3 min to load); on CPU the load takes ~10 s and a query under a second.
            _local_model = SentenceTransformer(get_settings().local_embed_model, device="cpu")
        return _local_model


def embed(texts: list[str], client: Any = None) -> list[list[float]]:
    """One vector per text, in order. ``client``: a Mistral client (provider "mistral" only)."""
    if not texts:
        return []
    settings = get_settings()
    if settings.embedding_provider == "mistral":
        from app.llm import mistral_client

        client = client or mistral_client()
        vectors: list[list[float]] = []
        for start in range(0, len(texts), BATCH_SIZE):
            response = client.embeddings.create(model=settings.mistral_embed_model,
                                                inputs=texts[start:start + BATCH_SIZE])
            vectors.extend(item.embedding for item in sorted(response.data, key=lambda d: d.index))
        return vectors
    model = _local()
    with _local_lock:  # one encode at a time: the model is shared
        array = model.encode(texts, batch_size=16, normalize_embeddings=True, show_progress_bar=False)
    return [row.tolist() for row in array]


def to_pgvector(vector: list[float]) -> str:
    return "[" + ",".join(f"{v:.8f}" for v in vector) + "]"
