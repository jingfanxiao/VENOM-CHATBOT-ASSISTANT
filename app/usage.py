"""Token usage of every Mistral call, for cost estimates in evaluations.

``install()`` wraps the SDK's chat and embeddings methods once; every call made by any
node then adds its ``usage`` to a thread-safe meter, keyed by model and by the module
that made the call (rewrite, route, answer_docs, judges...). Evaluations set the case
id with ``current_case`` so usage can also be read per case.
"""

import contextvars
import sys
import threading
from collections import defaultdict
from typing import Any

current_case: contextvars.ContextVar[str] = contextvars.ContextVar("current_case", default="")

_lock = threading.Lock()
_installed = False


def _empty() -> dict[str, int]:
    return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0}


class UsageMeter:
    def __init__(self) -> None:
        self.by_model: dict[str, dict[str, int]] = defaultdict(_empty)
        self.by_stage: dict[str, dict[str, int]] = defaultdict(_empty)
        self.by_case: dict[str, dict[str, int]] = defaultdict(_empty)

    def add(self, model: str, stage: str, prompt: int, completion: int) -> None:
        case = current_case.get()
        with _lock:
            for bucket in (self.by_model[model], self.by_stage[f"{stage}:{model}"],
                           *([self.by_case[case]] if case else [])):
                bucket["calls"] += 1
                bucket["prompt_tokens"] += prompt
                bucket["completion_tokens"] += completion

    def reset(self) -> None:
        with _lock:
            self.by_model.clear()
            self.by_stage.clear()
            self.by_case.clear()

    def report(self, prices: dict[str, dict[str, float]] | None = None) -> dict[str, Any]:
        """Totals; with ``prices`` ({model: {input, output}} per 1M tokens), also costs."""
        def cost(model: str, b: dict[str, int]) -> float | None:
            price = (prices or {}).get(model.split("=", 1)[0])  # requested name, not served
            if not price:
                return None
            return round(b["prompt_tokens"] / 1e6 * price["input"]
                         + b["completion_tokens"] / 1e6 * price.get("output", 0), 4)

        models = {m: {**b, "cost": cost(m, b)} for m, b in sorted(self.by_model.items())}
        known = [v["cost"] for v in models.values() if v["cost"] is not None]
        return {
            "by_model": models,
            "by_stage": {s: {**b, "cost": cost(s.split(":", 1)[1], b)} for s, b in sorted(self.by_stage.items())},
            "total_cost": round(sum(known), 4) if known else None,
            "cases": len(self.by_case),
        }


meter = UsageMeter()


def _stage() -> str:
    """Module of the first caller frame inside this project (e.g. ``agent``)."""
    frame = sys._getframe(2)
    while frame is not None:
        module = frame.f_globals.get("__name__", "")
        # app.llm only wraps the call (retries, fallback): the stage is its caller
        if module.startswith(("app.", "eval.")) and module not in (__name__, "app.llm"):
            return module.rsplit(".", 1)[-1]
        frame = frame.f_back
    return "other"


def _record(response: Any, model: str, stage: str) -> None:
    usage = getattr(response, "usage", None)
    if usage is None:
        return
    # the served model (e.g. mistral-medium-2604) shows what an alias such as
    # mistral-medium-latest currently points to
    meter.add(
        f"{model}={getattr(response, 'model', '') or '?'}" if model.endswith("-latest") else model,
        stage,
        getattr(usage, "prompt_tokens", 0) or 0,
        getattr(usage, "completion_tokens", 0) or 0,
    )


def install() -> UsageMeter:
    """Wrap the Mistral SDK once (idempotent) and return the shared meter."""
    global _installed
    with _lock:
        if _installed:
            return meter
        from mistralai.client.chat import Chat
        from mistralai.client.embeddings import Embeddings

        for cls, name in ((Chat, "complete"), (Embeddings, "create")):
            original = getattr(cls, name)

            def wrapper(self: Any, *args: Any, __original: Any = original, **kwargs: Any) -> Any:
                stage = _stage()
                response = __original(self, *args, **kwargs)
                _record(response, kwargs.get("model", "?"), stage)
                return response

            setattr(cls, name, wrapper)
        _installed = True
    return meter
