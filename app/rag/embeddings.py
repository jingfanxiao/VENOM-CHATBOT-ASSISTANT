"""Embeddings of the knowledge base: one function for ingestion and for retrieval.

The mistral-embed API (1024 dimensions). Vectors of two models are not comparable: the
knowledge base must be searched with the model it was ingested with. Ingestion records the
model in ``kb_meta`` and the retriever refuses a mismatch instead of returning silently
wrong passages.
"""

from typing import Any

from app.config import get_settings

EMBEDDING_DIM = 1024
BATCH_SIZE = 32


def embedding_model_id() -> str:
    """'mistral:mistral-embed': what kb_meta records."""
    return f"mistral:{get_settings().mistral_embed_model}"


def embed(texts: list[str], client: Any = None) -> list[list[float]]:
    """One vector per text, in order. ``client``: a Mistral client (tests pass a fake)."""
    if not texts:
        return []
    from app.llm import mistral_client

    client = client or mistral_client()
    model = get_settings().mistral_embed_model
    vectors: list[list[float]] = []
    for start in range(0, len(texts), BATCH_SIZE):
        response = client.embeddings.create(model=model, inputs=texts[start:start + BATCH_SIZE])
        vectors.extend(item.embedding for item in sorted(response.data, key=lambda d: d.index))
    return vectors


def to_pgvector(vector: list[float]) -> str:
    return "[" + ",".join(f"{v:.8f}" for v in vector) + "]"
