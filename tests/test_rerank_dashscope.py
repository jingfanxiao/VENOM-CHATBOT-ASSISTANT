"""Unit tests for the hosted DashScope (qwen3-rerank) reranker, without network calls."""

from app.rag.rerank import DashScopeReranker, RetrievedDocument


class _FakeResponse:
    def __init__(self, body: dict, status: int = 200) -> None:
        self._body = body
        self.status_code = status

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self) -> dict:
        return self._body


class _FakeClient:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self.responses = responses
        self.calls: list[dict] = []

    def post(self, url: str, json: dict, headers: dict) -> _FakeResponse:
        self.calls.append({"url": url, "json": json, "headers": headers})
        return self.responses.pop(0)


def _docs() -> list[RetrievedDocument]:
    return [
        RetrievedDocument(parent_id=1, source_file="a.md", content="doc a", score=0.03),
        RetrievedDocument(parent_id=2, source_file="b.md", content="doc b", score=0.02),
        RetrievedDocument(parent_id=3, source_file="c.md", content="doc c", score=0.01),
    ]


def test_native_payload_and_reordering() -> None:
    body = {
        "output": {"results": [{"index": 2, "relevance_score": 0.91}, {"index": 0, "relevance_score": 0.40}, {"index": 1, "relevance_score": 0.05}]},
        "usage": {"total_tokens": 42},
    }
    client = _FakeClient([_FakeResponse(body)])
    reranker = DashScopeReranker(api_key="k", http_client=client)

    out = reranker.rerank("question", _docs(), top_k=2)

    sent = client.calls[0]["json"]
    assert sent["model"] == "qwen3-rerank"
    assert sent["input"] == {"query": "question", "documents": ["doc a", "doc b", "doc c"]}
    assert client.calls[0]["headers"]["Authorization"] == "Bearer k"
    assert [d.parent_id for d in out] == [3, 1]
    assert out[0].score == 0.91
    assert out[0].metadata["rerank_provider"] == "dashscope"
    assert out[0].metadata["rerank_tokens"] == 42


def test_openai_compatible_payload_and_top_level_results() -> None:
    body = {"results": [{"index": 1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}, {"index": 2, "relevance_score": 0.1}]}
    client = _FakeClient([_FakeResponse(body)])
    reranker = DashScopeReranker(
        api_key="k",
        api_url="https://ws.cn-beijing.maas.aliyuncs.com/compatible-api/v1/reranks",
        http_client=client,
    )

    out = reranker.rerank("question", _docs(), top_k=3)

    sent = client.calls[0]["json"]
    assert "input" not in sent
    assert sent["query"] == "question" and sent["documents"] == ["doc a", "doc b", "doc c"]
    assert [d.parent_id for d in out] == [2, 1, 3]


def test_failure_retries_once_then_keeps_rrf_order_unmarked() -> None:
    client = _FakeClient([_FakeResponse({}, status=500), _FakeResponse({}, status=503)])
    reranker = DashScopeReranker(api_key="k", http_client=client, max_retries=1)

    out = reranker.rerank("question", _docs(), top_k=2)

    assert len(client.calls) == 2
    assert [d.parent_id for d in out] == [1, 2]
    assert "rerank_provider" not in out[0].metadata


def test_empty_candidates_skip_api_call() -> None:
    client = _FakeClient([])
    assert DashScopeReranker(api_key="k", http_client=client).rerank("q", [], top_k=8) == []
    assert client.calls == []
