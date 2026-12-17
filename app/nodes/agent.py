"""The agent node: one model reads the conversation, calls read-only tools, and answers.

    messages + turn note ─► model ─┬─► tool calls ─► run_tool (code) ─► model ...   (at most MAX_TOOL_ROUNDS)
                                   └─► final JSON ─► check_answer (code) ─┬─► sent
                                                                          └─► one correction round ─► sent or degraded

What the model decides: how to read the message, whether to ask, which tool to call, how to
word the answer. What code decides: the credentials and the figures (tools), whether the
answer may be sent (grounding check), and whether a hand-over is offered (escalation_check).
"""

import contextvars
import datetime as dt
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from langgraph.runtime import Runtime

from app.agent.grounding import FINAL_SCHEMA, Checked, check_answer, parse_final
from app.agent.tools import ToolContext, run_tool, tool_schemas
from app.config import get_settings
from app.llm import AnthropicChat, complete_with_fallback, message_text, mistral_client
from app.policy import fixed_reply, load_policy
from app.state import ChatContext

logger = logging.getLogger(__name__)
PROMPT_PATH = Path(__file__).resolve().parent.parent / "prompts" / "agent.txt"
CONTEXT_MESSAGES = 20  # about 10 turns of the conversation are given to the model
MAX_TOOL_ROUNDS = 4
CORRECTION_ROUNDS = 1

TOOL_LABELS = {
    "search_kb": "Recherche dans la base de connaissances",
    "get_my_sales": "Consultation du CRM",
    "check_my_account": "Vérification de votre compte",
}

_client: Any = None


# After an answer in plain text: the JSON Schema of the final answer, enforced by the API
# (Claude structured output, Mistral json_schema mode). Not on every round: see AnthropicChat.
STRICT_FORMAT = {"type": "json_schema", "json_schema": {"name": "final_answer", "schema": FINAL_SCHEMA, "strict": True}}


def _get_client() -> Any:
    global _client
    if _client is None:
        _client = AnthropicChat() if get_settings().agent_provider == "anthropic" else mistral_client()
    return _client


def agent_models() -> tuple[str, str | None]:
    """Main model and the one used when it stays overloaded (none for Anthropic)."""
    settings = get_settings()
    if settings.agent_provider == "anthropic":
        return settings.anthropic_agent_model, None
    return settings.mistral_model_main, settings.mistral_model_fast


def today() -> dt.date:
    return dt.date.today()


def _emit(label: str) -> None:
    """Progress for the chat page (SSE status), when the graph is streamed."""
    try:
        from langgraph.config import get_stream_writer

        get_stream_writer()({"label": label})
    except Exception:  # noqa: BLE001 - not streamed (invoke, tests): nothing to show
        return


MAX_CRM_MEMORY = 4  # A1 and the latest sales results


def remember_crm(results: dict[str, str]) -> dict[str, str]:
    """CRM results kept for the next turns: the account check and the last sales results."""
    sales = [k for k in results if k.startswith("S")][-(MAX_CRM_MEMORY - 1):]
    return {k: v for k, v in results.items() if k == "A1" or k in sales}


def turn_note(user: dict[str, Any], constraints: list[str], when: dt.date,
              earlier: dict[str, str] | None = None) -> str:
    role = {"salesman": "vendeur", "manager": "manager d'équipe", "call": "agent du service call"}.get(
        user.get("role", ""), user.get("role", ""))
    lines = [(f"Consignes pour ce tour (application) : interlocuteur {user.get('login', '?')}, profil {role}; "
              f"date du jour {when.strftime('%d/%m/%Y')}.")]
    texts = load_policy()["agent_constraints"]
    lines += [" ".join(texts[key].split()) for key in constraints if key in texts]
    if earlier:
        lines.append("Résultats CRM déjà obtenus plus tôt dans cette conversation (vérifiés par l'application, "
                     "citables comme sources ; appelez de nouveau l'outil seulement si le vendeur demande une "
                     "autre période ou une mise à jour) :")
        lines += [f"{label} : " + " / ".join(text.splitlines()) for label, text in earlier.items()]
    return "\n".join(lines)


def conversation(history: list[dict[str, str]], query: str) -> list[dict[str, str]]:
    """History as chat messages: consecutive messages of one role merged (the hand-over
    offer is a second assistant message), only user and assistant roles kept."""
    merged: list[dict[str, str]] = []
    for m in [*history[-CONTEXT_MESSAGES:], {"role": "user", "content": query}]:
        if m.get("role") not in ("user", "assistant") or not m.get("content"):
            continue
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1] = {"role": m["role"], "content": merged[-1]["content"] + "\n" + m["content"]}
        else:
            merged.append({"role": m["role"], "content": m["content"]})
    while merged and merged[0]["role"] != "user":  # the window may start on an answer
        merged.pop(0)
    return merged


def run_tools(calls: list[Any], ctx: ToolContext) -> list[str]:
    """Run the tool calls of one round, in parallel when there are several; outputs keep the call order."""
    if len(calls) == 1:
        return [run_tool(calls[0].function.name, calls[0].function.arguments, ctx)]
    with ThreadPoolExecutor(max_workers=min(len(calls), 4)) as pool:
        futures = [pool.submit(contextvars.copy_context().run, run_tool,  # keeps the usage tracking
                               c.function.name, c.function.arguments, ctx) for c in calls]
        return [f.result() for f in futures]


def run_agent(query: str, history: list[dict[str, str]], user: dict[str, Any], ctx: ToolContext,
              constraints: list[str] | None = None, client: Any = None) -> tuple[Checked, list[str]]:
    """Run the tool loop and the grounding check. Returns the checked answer and flags."""
    settings = get_settings()
    client = client or _get_client()
    earlier_crm = dict(ctx.crm_results)  # carried over from earlier turns (agent_node)
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": PROMPT_PATH.read_text(encoding="utf-8")},
        *conversation(history, query),
        {"role": "system", "content": turn_note(user, constraints or [], ctx.today, earlier_crm)},
    ]
    previous = next((m["content"] for m in reversed(history) if m.get("role") == "assistant"), "")
    known = [m.get("content", "") for m in history] + [query]
    schemas = tool_schemas()
    flags: list[str] = []
    tool_rounds = corrections = 0
    format_retried = False
    checked = Checked("", "unanswerable", problems=["no answer"])

    for _ in range(MAX_TOOL_ROUNDS + CORRECTION_ROUNDS + 3):
        response = complete_with_fallback(
            client, *agent_models(),
            messages=messages, tools=schemas,
            tool_choice="auto" if tool_rounds < MAX_TOOL_ROUNDS else "none",
            temperature=settings.answer_temperature,
            response_format=STRICT_FORMAT if format_retried else {"type": "json_object"},
        )
        message = response.choices[0].message
        calls = getattr(message, "tool_calls", None) or []
        if calls and tool_rounds < MAX_TOOL_ROUNDS:
            tool_rounds += 1
            messages.append({"role": "assistant", "content": message_text(message) or "", "tool_calls": [
                {"id": c.id, "type": "function", "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in calls]})
            for call in calls:
                _emit(TOOL_LABELS.get(call.function.name, "Recherche"))
            for call, output in zip(calls, run_tools(calls, ctx)):
                messages.append({"role": "tool", "name": call.function.name, "tool_call_id": call.id,
                                 "content": output})
            continue

        raw = message_text(message)
        data = parse_final(raw)
        checked = check_answer(data, ctx.passages, ctx.crm_results, known + ctx.notes, previous, earlier_crm)
        if not checked.problems:
            return checked, flags
        flags.append("correction:" + " | ".join(p[:60] for p in checked.problems))
        if data is None and not format_retried:
            format_retried = True  # a format slip does not use up the correction of the content
        elif corrections >= CORRECTION_ROUNDS:
            break
        else:
            corrections += 1
        messages.append({"role": "assistant", "content": raw or "{}"})
        messages.append({"role": "user", "content": (
            "[Contrôle automatique de l'application, pas du vendeur] Your answer cannot be sent yet: "
            + " ; ".join(checked.problems)
            + ". Fix it (you may call a tool again), then give the final JSON object again.")})

    return degrade(checked), flags


def degrade(checked: Checked) -> Checked:
    """After the correction round: send what is safe, never an unchecked fact."""
    blocking = [p for p in checked.problems if not p.startswith("the reply repeats")
                and not p.startswith("the quote given for")]
    if checked.reply and not blocking:  # left: a repetition or one unverified extra quote
        return Checked(checked.reply, checked.status, checked.evidence, [], checked.handover)
    return Checked(fixed_reply("agent_unverified"), "unanswerable", [], ["degraded"])


def agent_node(state: dict[str, Any], runtime: Runtime[ChatContext]) -> dict[str, Any]:
    user = state.get("user") or {}
    role = user.get("role", "salesman")
    constraints = list((state.get("guard") or {}).get("constraints") or [])
    if role == "manager" and "other_seller" in constraints:
        constraints.remove("other_seller")  # a manager may ask about a seller of the team
    ctx = ToolContext(token=runtime.context.crm_token if runtime.context else None,
                      role=role, today=today(), other_seller="other_seller" in constraints)
    ctx.crm_results.update(state.get("crm_memory") or {})  # earlier turns: citable, shown in the turn note
    try:
        checked, flags = run_agent(state["query"], state.get("messages") or [], user, ctx,
                                   constraints=constraints)
    except Exception as exc:  # noqa: BLE001 - provider down after retries and fallback
        logger.warning("agent unavailable: %s", str(exc)[:200])
        return {"answer": fixed_reply("service_unavailable"), "answer_status": "error",
                "tool_calls": ctx.calls, "retrieved_docs": [], "evidence": []}
    handover = {"reason": checked.handover, "question": state["query"]} if checked.handover else None
    if checked.problems == ["degraded"]:
        flags.append("degraded")
        handover = {"reason": "unanswerable", "question": state["query"]}
    return {
        "answer": checked.reply,
        "answer_status": checked.status,
        "evidence": checked.evidence,
        "retrieved_docs": [{"source_file": p["source_file"], "content": p["content"], "score": p["score"],
                            "parent_id": p["parent_id"]} for p in ctx.passages],
        "tool_calls": ctx.calls,
        "handover": handover,
        "agent_flags": flags,
        "crm_memory": remember_crm(ctx.crm_results),
    }


def debug_dump(state: dict[str, Any]) -> str:  # pragma: no cover - used from a REPL
    keys = ("answer_status", "tool_calls", "handover", "agent_flags", "evidence")
    return json.dumps({k: state.get(k) for k in keys}, ensure_ascii=False, indent=1)
