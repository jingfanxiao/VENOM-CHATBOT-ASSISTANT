"""LLM helpers: Mistral client with retries, response parsing, and an Anthropic adapter.

The agent talks to one interface, Mistral's ``client.chat.complete(...)`` with OpenAI-style
messages and tools. ``AnthropicChat`` gives Claude models that same interface, so the agent
loop, the tools and the grounding check do not depend on the provider.
"""

import json
import logging
from types import SimpleNamespace
from typing import Any

from mistralai.client import Mistral
from mistralai.client.utils.retries import BackoffStrategy, RetryConfig
from pydantic import BaseModel

# Mistral answers 503 "high load" or 429 "rate limit" now and then: the SDK retries those
# (and 500/502/504, connection errors) with exponential backoff, at most RETRY_BUDGET_MS
# in total, so a seller waits a few seconds more instead of getting "indisponible".
RETRY_BUDGET_MS = 12_000
RETRIES = RetryConfig(
    "backoff",
    BackoffStrategy(initial_interval=500, max_interval=4_000, exponent=2.0, max_elapsed_time=RETRY_BUDGET_MS),
    retry_connection_errors=True,
)


OVERLOAD_STATUSES = {429, 500, 502, 503, 504, 529}  # 529: Anthropic "overloaded"


def is_overload(exc: Exception) -> bool:
    """A provider-side overload that the retries did not absorb (not a bad request)."""
    response = getattr(exc, "raw_response", None) or getattr(exc, "response", None)
    status = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
    return status in OVERLOAD_STATUSES


def complete_with_fallback(client: Any, model: str, fallback_model: str | None, **kwargs: Any) -> Any:
    """chat.complete on ``model``; if it stays overloaded after the retries, once on ``fallback_model``.

    Mistral overloads are per model: when mistral-medium answers 503 for more than the retry
    budget, mistral-small usually still answers. The seller gets an answer, still checked by
    the answer gate, instead of "indisponible".
    """
    try:
        return client.chat.complete(model=model, **kwargs)
    except Exception as exc:
        if not fallback_model or fallback_model == model or not is_overload(exc):
            raise
        logging.getLogger(__name__).warning("%s overloaded, answering with %s", model, fallback_model)
        return client.chat.complete(model=fallback_model, **kwargs)


def mistral_client() -> Mistral:
    from app.config import get_settings

    return Mistral(api_key=get_settings().mistral_api_key, retry_config=RETRIES, timeout_ms=30_000)


def message_text(message: Any) -> str:
    """Return the final text of a chat message.

    Reasoning models (e.g. recent mistral-large) return ``content`` as a list of
    chunks: thinking chunks followed by text chunks. Only text chunks are kept.
    """
    content = getattr(message, "content", message)
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for chunk in content:
        chunk_type = getattr(chunk, "type", None) or (chunk.get("type") if isinstance(chunk, dict) else None)
        if chunk_type == "text":
            text = getattr(chunk, "text", None)
            if text is None and isinstance(chunk, dict):
                text = chunk.get("text")
            parts.append(text or "")
    return "".join(parts)


def strict_json_format(model: type[BaseModel], name: str) -> dict[str, Any]:
    """Mistral response_format that constrains decoding to the pydantic model.

    Every field is required and no extra field is allowed, so enums (e.g. intent) can
    only take their listed values: invalid labels are impossible, not just detected.
    """
    schema = model.model_json_schema()
    schema["required"] = list(schema["properties"])
    schema["additionalProperties"] = False
    for prop in schema["properties"].values():
        prop.pop("default", None)
    return {"type": "json_schema", "json_schema": {"name": name, "schema": schema, "strict": True}}


class AnthropicChat:
    """Claude behind the Mistral ``chat.complete`` interface used by the agent.

    Conversions: the first system message becomes ``system``; later system messages (the
    turn note) stay in ``messages`` as mid-conversation system messages; assistant tool calls
    become ``tool_use`` blocks; consecutive tool results go back in ONE user message of
    ``tool_result`` blocks. ``response_format`` json_schema becomes a structured output
    (``output_config.format``): the API then guarantees valid JSON. The agent asks for it only
    when an answer came back in plain text: forced on every round, Haiku stopped calling tools
    and answered "I am checking the procedure". json_object (Mistral's JSON mode) is dropped,
    the prompt asks for the JSON. ``temperature`` is dropped (rejected by current models).
    Thinking is disabled: the loop rebuilds assistant turns from text and tool calls, so
    thinking blocks could not be passed back, and the answers are short.
    """

    MAX_TOKENS = 4_000

    def __init__(self, client: Any = None, max_retries: int = 3) -> None:
        if client is None:
            import anthropic

            from app.config import get_settings

            key = get_settings().anthropic_api_key
            client = (anthropic.Anthropic(api_key=key, max_retries=max_retries, timeout=60.0) if key
                      else anthropic.Anthropic(max_retries=max_retries, timeout=60.0))
        self.client = client
        self.chat = self

    def complete(self, *, model: str, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None,
                 tool_choice: str | None = None, response_format: dict[str, Any] | None = None,
                 **_: Any) -> Any:
        from app import usage

        stage = usage._stage()
        system, converted = to_anthropic_messages(messages)
        request: dict[str, Any] = {
            "model": model, "max_tokens": self.MAX_TOKENS, "messages": converted,
            "thinking": {"type": "disabled"},
            "cache_control": {"type": "ephemeral"},  # the loop resends the same prefix each round
        }
        if system:
            request["system"] = system
        if tools:
            request["tools"] = [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
                                 "input_schema": t["function"]["parameters"]} for t in tools]
            request["tool_choice"] = {"type": "none" if tool_choice == "none" else "auto"}
        if (response_format or {}).get("type") == "json_schema":
            request["output_config"] = {"format": {"type": "json_schema",
                                                   "schema": response_format["json_schema"]["schema"]}}
        response = self.client.messages.create(**request)
        u = response.usage
        cached = (getattr(u, "cache_read_input_tokens", 0) or 0) + (getattr(u, "cache_creation_input_tokens", 0) or 0)
        usage.meter.add(model, stage, (u.input_tokens or 0) + cached, u.output_tokens or 0)
        return from_anthropic_response(response)


def to_anthropic_messages(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    system = ""
    out: list[dict[str, Any]] = []
    for i, m in enumerate(messages):
        role = m.get("role")
        if role == "system" and i == 0:
            system = m["content"]
        elif role == "system":
            out.append({"role": "system", "content": m["content"]})
        elif role == "assistant":
            blocks: list[dict[str, Any]] = []
            if m.get("content"):
                blocks.append({"type": "text", "text": m["content"]})
            for call in m.get("tool_calls") or []:
                fn = call["function"]
                args = fn.get("arguments") or "{}"
                blocks.append({"type": "tool_use", "id": call["id"], "name": fn["name"],
                               "input": json.loads(args) if isinstance(args, str) else args})
            out.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "{}"}]})
        elif role == "tool":
            result = {"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": m["content"]}
            if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list) \
                    and out[-1]["content"] and out[-1]["content"][0].get("type") == "tool_result":
                out[-1]["content"].append(result)  # parallel calls: all results in one message
            else:
                out.append({"role": "user", "content": [result]})
        else:
            out.append({"role": "user", "content": m["content"]})
    return system, out


def from_anthropic_response(response: Any) -> Any:
    text = "".join(b.text for b in response.content if getattr(b, "type", None) == "text")
    calls = [SimpleNamespace(id=b.id, type="function",
                             function=SimpleNamespace(name=b.name, arguments=json.dumps(b.input, ensure_ascii=False)))
             for b in response.content if getattr(b, "type", None) == "tool_use"]
    message = SimpleNamespace(content=text, tool_calls=calls or None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message)], model=getattr(response, "model", ""),
                           stop_reason=getattr(response, "stop_reason", None), usage=None)
