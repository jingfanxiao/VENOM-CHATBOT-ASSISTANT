"""Embedding provider switch, kb_meta check and the full-text fallback (no model is loaded)."""

from types import SimpleNamespace
from typing import Any

import pytest

import app.rag.embeddings as emb
import app.rag.retrieve as retrieve_module
from app.config import get_settings


@pytest.fixture
def provider(monkeypatch: pytest.MonkeyPatch):
    def set_provider(name: str) -> None:
        monkeypatch.setattr(get_settings(), "embedding_provider", name)
    return set_provider


def test_model_id_follows_the_provider(provider) -> None:
    provider("local")
    assert emb.embedding_model_id() == "local:BAAI/bge-m3"
    provider("mistral")
    assert emb.embedding_model_id() == "mistral:mistral-embed"


def test_mistral_provider_batches_and_keeps_the_order(provider) -> None:
    provider("mistral")
    calls: list[list[str]] = []

    def create(model: str, inputs: list[str]) -> Any:
        calls.append(inputs)
        data = [SimpleNamespace(index=i, embedding=[float(len(t))]) for i, t in enumerate(inputs)]
        return SimpleNamespace(data=list(reversed(data)))  # the API may return them out of order

    client = SimpleNamespace(embeddings=SimpleNamespace(create=create))
    texts = [f"t{'x' * i}" for i in range(40)]
    vectors = emb.embed(texts, client=client)
    assert [len(c) for c in calls] == [32, 8]
    assert vectors == [[float(len(t))] for t in texts]


def test_local_provider_normalizes(provider, monkeypatch: pytest.MonkeyPatch) -> None:
    provider("local")
    seen: dict[str, Any] = {}

    class Model:
        def encode(self, texts: list[str], **kwargs: Any) -> Any:
            seen.update(kwargs)
            import numpy as np
            return np.ones((len(texts), 3))

    monkeypatch.setattr(emb, "_local", lambda: Model())
    assert emb.embed(["a", "b"]) == [[1.0, 1.0, 1.0]] * 2
    assert seen["normalize_embeddings"] is True


class Result:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar(self) -> Any:
        return self.value


class Conn:
    def __init__(self, stored: str | None) -> None:
        self.stored = stored

    def __enter__(self) -> "Conn":  # noqa: PYI034
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def execute(self, statement: Any, *args: Any) -> Result:
        return Result("kb_meta" if "to_regclass" in str(statement) else self.stored)


def retriever_with(stored: str | None) -> Any:
    r = retrieve_module.HybridRetriever.__new__(retrieve_module.HybridRetriever)
    r.engine = SimpleNamespace(connect=lambda: Conn(stored))
    return r


def test_retriever_refuses_vectors_of_another_model(provider) -> None:
    provider("local")
    retriever_with("local:BAAI/bge-m3")._check_embedding_model()
    retriever_with(None)._check_embedding_model()  # ingested before kb_meta existed
    with pytest.raises(retrieve_module.EmbeddingMismatch, match="mistral:mistral-embed"):
        retriever_with("mistral:mistral-embed")._check_embedding_model()


def test_failed_query_embedding_falls_back_to_full_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("402 Out of credits")

    monkeypatch.setattr(retrieve_module, "embed", broken)
    assert retriever_with(None)._embed_query("statut spam") is None
