"""Assistant API.

    uvicorn app.api.main:app --port 8000      (mock CRM on :8001)

POST /chat                       one turn, streamed as Server-Sent Events
POST /chat/escalation            the seller's answer to a hand-over offer (same stream)
GET  /conversations/{id}         history of one of the caller's conversations
GET  /bo, /bo/api/tickets[/ref]  back-office workbench (role "backoffice")
POST /bo/api/tickets/{ref}/reply the back-office answers; delivered to the seller by the outbox
GET  /events                     the seller's notification stream (SSE): back-office replies
GET  /tickets                    the caller's tickets
POST /tickets/{ref}/close        the seller: the reply solved it
POST /tickets/{ref}/reopen       the seller: not solved, back to the back-office (same ticket)
GET  /bo/api/kb, POST .../{id}/approve|reject|withdraw   knowledge capture review (P9)
GET  /bo/api/metrics             operations figures for the workbench
GET  /health                     database and CRM reachability
POST /dev/login                  dev only: CRM token for a test user (demo page)
GET  /                           demo chat page

Streaming protocol (event: data):
  meta    {"conversation_id"}                      immediately
  status  {"step", "label"}                        when each graph node finishes
  answer  {"text"}                                 pieces of the final, checked answer
  escalation {"offer_id", "reason", "text"}        the assistant offers a hand-over and waits
  done    ChatResult                               last event
  error   {"message"}                              instead of done, on failure

The answer is streamed only after output_guard has checked it. Token-by-token streaming
from the model would show text that the grounding gate or the guard may still reject.
"""

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from langgraph.types import Command
from sqlalchemy import create_engine, text

from app.api.auth import Seller, current_seller
from app.api.schemas import (
    BoReply,
    ChatRequest,
    ChatResult,
    ConversationHistory,
    EscalationReply,
    KbApproval,
    Message,
    Reopen,
)
from app.api.sse import chunks, sse
from app.config import get_settings
from app.escalation import store as ticket_store
from app.escalation.presence import SellerChannels
from app.escalation.store import TicketStateError
from app.escalation.summary import context_window
from app.graph import build_graph
from app.policy import fixed_reply
from app.state import ChatContext

logger = logging.getLogger(__name__)
WEB_DIR = Path(__file__).resolve().parent.parent.parent / "web"

STEP_LABELS = {
    "input_guard": "Vérification du message",
    "agent": "Analyse de votre message",  # tool steps are streamed by the agent itself
    "escalation_check": "Préparation de la réponse",
    "output_guard": "Contrôle de la réponse",
    "escalation_offer": "Réponse prise en compte",
    "create_ticket": "Transmission au back-office",
    "escalation_declined": "Préparation de la réponse",
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    worker = None
    if not hasattr(app.state, "graph"):  # tests inject their own graph and run no worker
        from app.escalation.delivery import ReplyDelivery
        from app.escalation.notifier import EmailNotifier
        from app.escalation.outbox import run_forever
        from app.memory import get_checkpointer

        app.state.graph = build_graph(get_checkpointer())
        store, notifier = ticket_store.get_ticket_store(), EmailNotifier()
        replies = ReplyDelivery(app.state.graph, app.state.channels, notifier, store)
        worker = asyncio.create_task(run_forever(store, notifier, get_settings().outbox_poll_seconds, replies))
    yield
    if worker:
        worker.cancel()


app = FastAPI(title="Venom AI Assistant", version="0.6", lifespan=lifespan)
app.state.channels = SellerChannels()  # open /events streams: who is online (P8)
HEARTBEAT_SECONDS = 20.0


def get_graph(request: Request) -> Any:
    return request.app.state.graph


def _config(conversation_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": conversation_id}}


def _owned_state(graph: Any, conversation_id: str, seller: Seller) -> dict[str, Any]:
    """State of an existing conversation; 404 if it belongs to someone else.

    404 rather than 403: a caller must not learn that another seller's conversation exists.
    """
    values = graph.get_state(_config(conversation_id)).values or {}
    owner = (values.get("user") or {}).get("login")
    if owner is not None and owner != seller.login:
        raise HTTPException(status_code=404, detail="conversation not found")
    return values


def _sources(state: dict[str, Any]) -> list[str]:
    """Files of the passages the answer actually quoted (verified evidence only)."""
    docs = state.get("retrieved_docs") or []
    files = []
    for item in state.get("evidence") or []:
        index = item.get("doc", 0) - 1
        if 0 <= index < len(docs):
            files.append(docs[index]["source_file"].split("/")[-1])
    return list(dict.fromkeys(files))


def pending_offer(graph: Any, conversation_id: str) -> dict[str, Any] | None:
    """The hand-over offer the conversation is paused on, if any."""
    interrupts = graph.get_state(_config(conversation_id)).interrupts
    return interrupts[0].value if interrupts else None


def run_turn(graph: Any, conversation_id: str, message: str, seller: Seller,
             resume: dict[str, Any] | None = None) -> Iterator[str]:
    """One graph run, streamed. ``resume`` answers a pending offer instead of a new message."""
    t0 = time.perf_counter()
    timings: dict[str, int] = {}

    def ms() -> int:
        return int((time.perf_counter() - t0) * 1000)

    yield sse("meta", {"conversation_id": conversation_id})
    last_label = ""
    context = ChatContext(crm_token=seller.token, seller_email=seller.email)
    if resume is not None:
        graph_input: Any = Command(resume=resume)
    else:
        graph_input = {"query": message, "user": {"login": seller.login, "role": seller.role}}
    try:
        if resume is None and pending_offer(graph, conversation_id):
            # A new message instead of an answer to the offer: drop the offer silently.
            graph.invoke(Command(resume={"confirm": False, "silent": True}), _config(conversation_id),
                         context=context)
        for mode, chunk in graph.stream(graph_input, _config(conversation_id), context=context,
                                        stream_mode=["custom", "updates"]):
            if mode == "custom":  # a tool the agent is calling (app/nodes/agent.py)
                steps = [("agent", chunk.get("label", ""))]
            else:
                steps = [(node, STEP_LABELS.get(node, node)) for node in chunk if node != "__interrupt__"]
            for node, label in steps:
                timings.setdefault("first_status", ms())
                if label and label != last_label:  # two steps with the same label show as one
                    yield sse("status", {"step": node, "label": label})
                last_label = label
        state = graph.get_state(_config(conversation_id)).values
        offer = pending_offer(graph, conversation_id)
    except Exception:  # never leak internals to the client (logged with the traceback)
        logger.exception("chat turn failed (conversation %s)", conversation_id)
        yield sse("error", {"message": fixed_reply("service_unavailable")})
        return

    answer = state.get("answer", "")
    timings["answer_ready"] = ms()
    for piece in chunks(answer):
        yield sse("answer", {"text": piece})
    if offer:
        yield sse("escalation", offer)
    timings["total"] = ms()
    result = ChatResult(
        conversation_id=conversation_id,
        answer=answer,
        status=state.get("answer_status", ""),
        route=("input_guard" if (state.get("guard") or {}).get("blocked")
               else "agent" + "".join(f" · {t}" for t in dict.fromkeys(c["tool"] for c in state.get("tool_calls") or []))),
        sources=_sources(state),
        flags=state.get("output_flags") or [],
        escalation={k: v for k, v in (state.get("escalation") or {}).items()
                    if k in ("reason", "status", "ref", "offer_id")} or None,
        timings_ms=timings,
    )
    logger.info("turn %s route=%s status=%s timings=%s", conversation_id, result.route, result.status, timings)
    yield sse("done", result.model_dump())


@app.post("/chat")
def chat_endpoint(
    body: ChatRequest,
    seller: Annotated[Seller, Depends(current_seller)],
    graph: Annotated[Any, Depends(get_graph)],
) -> StreamingResponse:
    conversation_id = body.conversation_id or uuid.uuid4().hex
    if body.conversation_id:
        _owned_state(graph, conversation_id, seller)  # checked before streaming starts
    return StreamingResponse(
        run_turn(graph, conversation_id, body.message, seller),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/chat/escalation")
def escalation_endpoint(
    body: EscalationReply,
    seller: Annotated[Seller, Depends(current_seller)],
    graph: Annotated[Any, Depends(get_graph)],
) -> StreamingResponse:
    """The seller's yes or no to the offer the conversation is paused on."""
    _owned_state(graph, body.conversation_id, seller)
    offer = pending_offer(graph, body.conversation_id)
    if not offer or offer.get("offer_id") != body.offer_id:
        raise HTTPException(status_code=409, detail="no pending offer")  # answered already, or expired
    return StreamingResponse(
        run_turn(graph, body.conversation_id, "", seller, resume={"confirm": body.confirm}),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def back_office(seller: Annotated[Seller, Depends(current_seller)]) -> Seller:
    if seller.role != "backoffice":
        raise HTTPException(status_code=403, detail="back-office only")
    return seller


@app.get("/bo/api/tickets")
def list_tickets(_: Annotated[Seller, Depends(back_office)], status: str | None = None) -> list[dict[str, Any]]:
    return ticket_store.get_ticket_store().list(status=status)


@app.get("/bo/api/tickets/{ref}")
def ticket_detail(
    ref: str,
    _: Annotated[Seller, Depends(back_office)],
    graph: Annotated[Any, Depends(get_graph)],
    full: bool = False,
) -> dict[str, Any]:
    """The ticket; its conversation is cut to the turns before the hand-over unless ``full``."""
    ticket = ticket_store.get_ticket_store().get(ref)
    if ticket is None:
        raise HTTPException(status_code=404, detail="ticket not found")
    values = graph.get_state(_config(ticket["conversation_id"])).values or {}
    messages = values.get("messages", [])
    ticket["conversation"] = messages if full else context_window(messages, ref=ref)
    ticket["conversation_total"] = len(messages)
    return ticket


@app.post("/bo/api/tickets/{ref}/reply")
def reply_ticket(ref: str, body: BoReply, bo: Annotated[Seller, Depends(back_office)]) -> dict[str, Any]:
    """Saves the reply and queues its delivery; the outbox worker delivers it within seconds."""
    try:
        return ticket_store.get_ticket_store().reply(ref, body.text.strip(), bo.login, propose_kb=body.kb)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="ticket not found") from exc
    except TicketStateError as exc:
        raise HTTPException(status_code=409, detail="ticket already answered or closed") from exc


@app.get("/bo/api/kb")
def kb_candidates(_: Annotated[Seller, Depends(back_office)], status: str | None = None) -> list[dict[str, Any]]:
    return ticket_store.get_ticket_store().candidates(status=status)


def _review(candidate_id: int, status: str, reviewer: str, body: KbApproval | None = None) -> dict[str, Any]:
    from app.escalation import knowledge

    store = ticket_store.get_ticket_store()
    if body is not None:
        try:
            knowledge.check_no_personal_data(body.question, body.answer)
        except knowledge.PersonalDataError as exc:
            raise HTTPException(status_code=422, detail="remove the customer's contact data first") from exc
    on_change = None
    if status == "APPROVED":
        on_change = knowledge.add_to_kb
    elif status == "WITHDRAWN":
        def on_change(conn: Any, candidate: dict[str, Any]) -> None:
            knowledge.remove_from_kb(conn, candidate["id"])
    try:
        return store.review(candidate_id, status, reviewer, body.question.strip() if body else None,
                            body.answer.strip() if body else None, on_approve=on_change)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="candidate not found") from exc
    except TicketStateError as exc:
        raise HTTPException(status_code=409, detail="already reviewed") from exc


@app.post("/bo/api/kb/{candidate_id}/approve")
def approve_candidate(candidate_id: int, body: KbApproval,
                      bo: Annotated[Seller, Depends(back_office)]) -> dict[str, Any]:
    """Searchable at once: the passage is embedded and written with the approval."""
    return _review(candidate_id, "APPROVED", bo.login, body)


@app.post("/bo/api/kb/{candidate_id}/reject")
def reject_candidate(candidate_id: int, bo: Annotated[Seller, Depends(back_office)]) -> dict[str, Any]:
    return _review(candidate_id, "REJECTED", bo.login)


@app.post("/bo/api/kb/{candidate_id}/withdraw")
def withdraw_candidate(candidate_id: int, bo: Annotated[Seller, Depends(back_office)]) -> dict[str, Any]:
    return _review(candidate_id, "WITHDRAWN", bo.login)


@app.get("/bo/api/metrics")
def metrics(_: Annotated[Seller, Depends(back_office)], days: int = 30) -> dict[str, Any]:
    return ticket_store.get_ticket_store().metrics(days=max(1, min(days, 365)))


@app.get("/tickets")
def my_tickets(seller: Annotated[Seller, Depends(current_seller)]) -> list[dict[str, Any]]:
    keep = ("ref", "conversation_id", "status", "question", "human_reply", "created_at", "resolved_at")
    return [{k: t[k] for k in keep} for t in ticket_store.get_ticket_store().list_for_seller(seller.login)]


@app.post("/tickets/{ref}/close")
def close_ticket(ref: str, seller: Annotated[Seller, Depends(current_seller)]) -> dict[str, str]:
    try:
        ticket = ticket_store.get_ticket_store().close(ref, seller.login)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="ticket not found") from exc
    except TicketStateError as exc:
        raise HTTPException(status_code=409, detail="ticket not waiting for your answer") from exc
    return {"ref": ref, "status": ticket["status"]}


@app.post("/tickets/{ref}/reopen")
def reopen_ticket(
    ref: str,
    body: Reopen,
    seller: Annotated[Seller, Depends(current_seller)],
    graph: Annotated[Any, Depends(get_graph)],
) -> dict[str, str]:
    """Not solved: the same ticket goes back to the back-office with the seller's message."""
    try:
        ticket = ticket_store.get_ticket_store().reopen(ref, seller.login, body.message.strip())
    except LookupError as exc:
        raise HTTPException(status_code=404, detail="ticket not found") from exc
    except TicketStateError as exc:
        raise HTTPException(status_code=409, detail="ticket not waiting for your answer") from exc
    note = fixed_reply("ticket_reopened", ref=ref)
    graph.update_state(_config(ticket["conversation_id"]), {"messages": [
        {"role": "user", "content": body.message.strip(), "ticket": ref},
        {"role": "assistant", "content": note, "ticket": ref}]}, as_node="output_guard")
    return {"ref": ref, "status": ticket["status"], "message": note}


@app.get("/events")
async def events(request: Request, seller: Annotated[Seller, Depends(current_seller)]) -> StreamingResponse:
    """The seller's notification stream. Open = online: a reply is pushed here, not e-mailed.

    A comment line every HEARTBEAT_SECONDS keeps proxies from closing it and lets the server
    notice a closed page (the write fails, the stream is dropped).
    """
    channels: SellerChannels = request.app.state.channels

    async def stream() -> AsyncIterator[str]:
        queue = channels.connect(seller.login)
        try:
            yield sse("ready", {"login": seller.login})
            while True:
                try:
                    event, data = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield ": ping\n\n"
                    continue
                yield sse(event, data)
        finally:
            channels.disconnect(seller.login, queue)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/bo", include_in_schema=False)
def workbench_page() -> FileResponse:
    return FileResponse(WEB_DIR / "bo.html")


@app.get("/conversations/{conversation_id}")
def conversation(
    conversation_id: str,
    seller: Annotated[Seller, Depends(current_seller)],
    graph: Annotated[Any, Depends(get_graph)],
) -> ConversationHistory:
    values = _owned_state(graph, conversation_id, seller)
    if not values:
        raise HTTPException(status_code=404, detail="conversation not found")
    return ConversationHistory(
        conversation_id=conversation_id,
        messages=[Message(**m) for m in values.get("messages", [])],
    )


@app.get("/health")
def health() -> dict[str, Any]:
    settings = get_settings()
    checks: dict[str, str] = {}
    try:
        with create_engine(settings.database_url).connect() as conn:
            conn.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception as exc:  # noqa: BLE001 - any failure is reported as a failed check
        checks["database"] = f"error: {type(exc).__name__}"
    try:
        response = httpx.get(f"{settings.crm_base_url}/health", timeout=2)
        checks["crm"] = "ok" if response.status_code == 200 else f"error: {response.status_code}"
    except httpx.HTTPError as exc:
        checks["crm"] = f"error: {type(exc).__name__}"
    status = "ok" if all(v == "ok" for v in checks.values()) else "degraded"
    return {"status": status, "checks": checks}


@app.get("/", include_in_schema=False)
def demo_page() -> FileResponse:
    return FileResponse(WEB_DIR / "index.html")


if get_settings().env == "dev":

    @app.post("/dev/login")
    def dev_login(user: str) -> dict[str, str]:
        """Dev only: stands in for the company portal, which signs the token in production."""
        try:
            response = httpx.post(f"{get_settings().crm_base_url}/dev/token", params={"user": user}, timeout=5)
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=503, detail="mock CRM not reachable") from exc
        if response.status_code != 200:
            raise HTTPException(status_code=response.status_code, detail=response.text[:200])
        return response.json()
