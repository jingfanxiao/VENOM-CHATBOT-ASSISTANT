"""Embeddings (mistral-embed), kb_meta check and the full-text fallback (no API is called)."""

from types import SimpleNamespace
from typing import Any

import pytest

import app.rag.embeddings as emb
import app.rag.retrieve as retrieve_module


def test_model_id_is_recorded_with_the_provider() -> None:
    assert emb.embedding_model_id() == "mistral:mistral-embed"


def test_embeddings_are_batched_and_keep_the_order() -> None:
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


def test_retriever_refuses_vectors_of_another_model() -> None:
    retriever_with("mistral:mistral-embed")._check_embedding_model()
    retriever_with(None)._check_embedding_model()  # ingested before kb_meta existed
    with pytest.raises(retrieve_module.EmbeddingMismatch, match="local:BAAI/bge-m3"):
        retriever_with("local:BAAI/bge-m3")._check_embedding_model()  # the old local KB


def test_failed_query_embedding_falls_back_to_full_text(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("402 Out of credits")

    monkeypatch.setattr(retrieve_module, "embed", broken)
    assert retriever_with(None)._embed_query("statut spam") is None
