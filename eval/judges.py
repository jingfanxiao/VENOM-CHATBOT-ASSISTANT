"""Judge backends for the evaluation: Mistral (same as the Dify harness) or Claude.

Every backend receives the same French judge prompt (eval/judge_prompt.txt) and
returns the same dict: {"correct": 0|1|2 (-1 on failure), "complet", "invente", "raison"}.
"""

import hashlib
import json
import statistics
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from app.config import get_settings
from eval.scoring import build_judge_prompt
from eval.scoring import judge as mistral_judge

DEFAULT_CACHE_PATH = Path("eval/.cache/judge_cache.jsonl")

JudgeFn = Callable[[dict[str, str], list[str], str], dict[str, Any]]

JUDGMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "correct": {"type": "integer", "enum": [0, 1, 2]},
        "complet": {"type": "boolean"},
        "invente": {"type": "boolean"},
        "raison": {"type": "string"},
    },
    "required": ["correct", "complet", "invente", "raison"],
    "additionalProperties": False,
}


def _unavailable(reason: str) -> dict[str, Any]:
    return {"correct": -1, "complet": False, "invente": False, "raison": f"juge indisponible : {reason}"[:400]}


class ClaudeJudge:
    """Claude as judge, with a JSON schema on the output and server-side refusal fallback."""

    def __init__(self, model: str = "claude-opus-5-5", effort: str = "medium", client: Any = None) -> None:
        if client is None:
            import anthropic

            client = anthropic.Anthropic()  # ANTHROPIC_API_KEY or an `ant auth login` profile
        self.client = client
        self.model = model
        self.effort = effort

    def __call__(self, case: dict[str, str], questions: list[str], answer: str) -> dict[str, Any]:
        prompt = build_judge_prompt(case, questions, answer)
        try:
            response = self.client.beta.messages.create(
                model=self.model,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
                output_config={
                    "effort": self.effort,
                    "format": {"type": "json_schema", "schema": JUDGMENT_SCHEMA},
                },
                messages=[{"role": "user", "content": prompt}],
            )
        except Exception as exc:  # the SDK already retries transient errors
            return _unavailable(str(exc))

        if response.stop_reason == "refusal":
            return _unavailable("refus du modèle")
        text = next((b.text for b in response.content if b.type == "text"), "")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            return _unavailable(f"JSON invalide ({exc})")
        return {
            "correct": int(data["correct"]),
            "complet": bool(data["complet"]),
            "invente": bool(data["invente"]),
            "raison": str(data["raison"])[:400],
        }


class VotingJudge:
    """Ask the judge several times in parallel and keep the majority.

    A single LLM judgment flips on borderline cases (measured: 4/20 smoke cases
    changed verdict when the same answer was judged 3 times, always on `invente`).
    correct = median of the votes, complet / invente = majority; failed votes are
    ignored, and the result is a failure only if every vote failed.
    """

    def __init__(self, judge_fn: JudgeFn, votes: int = 3) -> None:
        self.judge_fn, self.votes = judge_fn, max(1, votes)

    def __call__(self, case: dict[str, str], questions: list[str], answer: str) -> dict[str, Any]:
        if self.votes == 1:
            return self.judge_fn(case, questions, answer)
        with ThreadPoolExecutor(max_workers=self.votes) as pool:
            results = list(pool.map(lambda _: self.judge_fn(case, questions, answer), range(self.votes)))
        return aggregate_votes(results)


def aggregate_votes(results: list[dict[str, Any]]) -> dict[str, Any]:
    valid = [r for r in results if r.get("correct", -1) != -1]
    if not valid:
        return results[0]
    correct = int(statistics.median_low(r["correct"] for r in valid))
    invente = sum(r["invente"] for r in valid) * 2 > len(valid)
    complet = sum(r["complet"] for r in valid) * 2 > len(valid)
    # explain with a vote that agrees with the outcome
    reason = next((r["raison"] for r in valid if r["correct"] == correct and r["invente"] == invente), valid[0]["raison"])
    votes = ",".join(f"{r['correct']}{'i' if r['invente'] else ''}" for r in valid)
    return {"correct": correct, "complet": complet, "invente": invente, "raison": reason, "votes": votes}


def make_judge(
    provider: str | None = None, model: str | None = None, votes: int | None = None
) -> tuple[JudgeFn, str]:
    """Return (judge function, label) for "mistral" or "claude", with majority voting."""
    settings = get_settings()
    votes = settings.judge_votes if votes is None else votes
    judge_fn, label = _base_judge(provider, model)
    if votes > 1:
        return VotingJudge(judge_fn, votes), f"{label}x{votes}"
    return judge_fn, label


def _base_judge(provider: str | None, model: str | None) -> tuple[JudgeFn, str]:
    settings = get_settings()
    provider = (provider or settings.judge_provider).strip().lower()
    if provider == "claude":
        chosen = model or settings.claude_judge_model
        return ClaudeJudge(model=chosen, effort=settings.claude_judge_effort), f"claude:{chosen}"
    if provider == "mistral":
        from mistralai.client import Mistral

        client = Mistral(api_key=settings.mistral_api_key)
        chosen = model or settings.judge_model

        def judge_fn(case: dict[str, str], questions: list[str], answer: str) -> dict[str, Any]:
            return mistral_judge(client, chosen, case, questions, answer)

        return judge_fn, f"mistral:{chosen}"
    raise ValueError(f"Unknown judge provider: {provider!r} (expected 'mistral' or 'claude')")


def judge_with_pause(judge_fn: JudgeFn, pause_s: float) -> JudgeFn:
    """Wrap a judge to sleep between calls (rate-limited plans)."""

    def wrapped(case: dict[str, str], questions: list[str], answer: str) -> dict[str, Any]:
        if pause_s:
            time.sleep(pause_s)
        return judge_fn(case, questions, answer)

    return wrapped


class CachedJudge:
    """Reuse a judgment when the same judge already scored the exact same prompt.

    The key hashes the judge label and the fully filled prompt (template, question,
    reference, answer), so any change to one of them triggers a fresh judgment.
    Failed judgments (correct == -1) are never cached. Thread-safe.
    """

    def __init__(self, judge_fn: JudgeFn, label: str, path: Path = DEFAULT_CACHE_PATH) -> None:
        self.judge_fn, self.label, self.path = judge_fn, label, path
        self.lock = threading.Lock()
        self.hits = self.misses = 0
        self.store: dict[str, dict[str, Any]] = {}
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    entry = json.loads(line)
                    self.store[entry["key"]] = entry["judgment"]
                except (json.JSONDecodeError, KeyError):
                    continue

    def key(self, case: dict[str, str], questions: list[str], answer: str) -> str:
        payload = self.label + "\n" + build_judge_prompt(case, questions, answer)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def __call__(self, case: dict[str, str], questions: list[str], answer: str) -> dict[str, Any]:
        key = self.key(case, questions, answer)
        with self.lock:
            if key in self.store:
                self.hits += 1
                return dict(self.store[key])
        judgment = self.judge_fn(case, questions, answer)
        with self.lock:
            self.misses += 1
            if judgment.get("correct", -1) != -1:
                self.store[key] = judgment
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as f:
                    f.write(json.dumps({"key": key, "id": case.get("id"), "judge": self.label,
                                        "judgment": judgment}, ensure_ascii=False) + "\n")
        return judgment
