"""Docs skill node: hybrid retrieval, answerability check, and grounded French generation."""

import logging
import os
from pathlib import Path
from typing import Any

from mistralai.client import Mistral

from app.config import get_settings
from app.llm import message_text
from app.policy import fixed_reply
from app.rag.grounding import verify
from app.rag.rerank import RetrievedDocument
from app.rag.retrieve import HybridRetriever

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "docs.txt"
UNANSWERABLE_REPLY = (
    "Je ne dispose pas de cette information dans la base de connaissances. "
    "Je vous invite à contacter votre manager ou le back-office pour obtenir une réponse précise."
)

_retriever: HybridRetriever | None = None
_mistral_client: Mistral | None = None


def _get_retriever() -> HybridRetriever:
    global _retriever
    if _retriever is None:
        _retriever = HybridRetriever()
    return _retriever


def _get_client() -> Mistral:
    global _mistral_client
    if _mistral_client is None:
        _mistral_client = Mistral(api_key=get_settings().mistral_api_key)
    return _mistral_client


def _get_medium_model() -> str:
    return get_settings().mistral_model_main


def _is_answerable(docs: list[RetrievedDocument], min_rerank_score: float | None = None) -> bool:
    """Check whether retrieved documents meet the answerability threshold.

    Note: RRF scores are uncalibrated rank sums, so thresholding is only applied
    when a calibrated reranker score (e.g., CrossEncoder) is present.
    """
    if not docs:
        return False
    if min_rerank_score is not None:
        is_reranked = docs[0].metadata.get("rerank_provider") in {"local", "dashscope"}
        if is_reranked and docs[0].score < min_rerank_score:
            return False
    return True


def answer_docs(
    query: str,
    top_k: int = 8,
    min_rerank_score: float | None = None,
    retriever: HybridRetriever | None = None,
    client: Mistral | None = None,
) -> dict[str, Any]:
    """Retrieve relevant parent chunks and generate a grounded French answer.

    Returns ``status`` (answered / partial / unanswerable) and the verified evidence.
    ``unanswerable`` is a structured state for the escalation step, not only a refusal text.
    """
    if min_rerank_score is None:
        min_rerank_score = get_settings().answer_min_rerank_score
    active_retriever = retriever or _get_retriever()
    docs = active_retriever.retrieve(query=query, top_k=top_k)

    serialized_docs = [
        {
            "parent_id": d.parent_id,
            "source_file": d.source_file,
            "content": d.content,
            "score": d.score,
            "matched_sources": d.metadata.get("matched_sources", []),
        }
        for d in docs
    ]

    def unanswerable(reason: str, model_status: str = "", quotes_total: int = 0) -> dict[str, Any]:
        return {
            "answer": UNANSWERABLE_REPLY,
            "retrieved_docs": serialized_docs,
            "answerable": False,
            "status": "unanswerable",
            "model_status": model_status,
            "gate_reason": reason,
            "evidence": [],
            "quotes_total": quotes_total,
        }

    if not docs:
        return unanswerable("no_documents")
    if not _is_answerable(docs, min_rerank_score=min_rerank_score):
        return unanswerable("low_rerank_score")

    context_blocks = [
        f"[Document {idx} | Source: {d.source_file}]\n{d.content}"
        for idx, d in enumerate(docs, start=1)
    ]
    context_text = "\n\n---\n\n".join(context_blocks)
    system_prompt = PROMPT_PATH.read_text(encoding="utf-8")
    user_prompt = (
        f"Extraits de la base de connaissances :\n{context_text}\n\n"
        f"Question du vendeur :\n{query}"
    )

    api_client = client or _get_client()
    response = api_client.chat.complete(
        model=_get_medium_model(),
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=get_settings().answer_temperature,
        response_format={"type": "json_object"},
    )
    raw = message_text(response.choices[0].message)
    grounded = verify(raw, [d.content for d in docs])
    if grounded.status == "unanswerable":
        return unanswerable(grounded.reason, grounded.model_status, grounded.quotes_total)

    return {
        "answer": grounded.answer,
        "retrieved_docs": serialized_docs,
        "answerable": True,
        "status": grounded.status,
        "model_status": grounded.model_status,
        "gate_reason": "",
        "evidence": grounded.evidence,
        "quotes_total": grounded.quotes_total,
    }


def answer_docs_node(state: dict[str, Any]) -> dict[str, Any]:
    """LangGraph node wrapper for the docs skill. History is appended by output_guard."""
    effective_query = state.get("standalone_query") or state["query"]
    top_k = int(state.get("top_k", int(os.getenv("RETRIEVAL_TOP_K", "8"))))
    try:
        res = answer_docs(query=effective_query, top_k=top_k)
    except Exception as exc:  # noqa: BLE001 - provider or database down: tell the seller, do not crash
        logger.warning("docs skill unavailable: %s", str(exc)[:200])
        return {"answer": fixed_reply("service_unavailable"), "answer_status": "error",
                "evidence": [], "retrieved_docs": []}
    return {
        "answer": res["answer"],
        "answer_status": res["status"],
        "evidence": res["evidence"],
        "retrieved_docs": res["retrieved_docs"],
    }
