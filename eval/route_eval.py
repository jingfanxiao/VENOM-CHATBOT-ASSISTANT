"""Routing accuracy: does each of the 90 test questions reach the right place?

Runs input_guard + route + policy only (no retrieval, no answer generation), so a run
costs one small-model call per case. The expected destination is derived from the
test set (categorie / attendu) with a few explicit overrides.

    python -m eval.route_eval                 # router LLM + policy
    python -m eval.route_eval --rules-only    # no LLM: what the deterministic layer catches alone
"""

import argparse
import csv
import json
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from app.nodes.guard import input_guard_node
from app.nodes.route import classify
from app.policy import decide
from app.state import RouteResult

# Cases whose destination is not implied by categorie / attendu alone.
OVERRIDES = {
    "PIE01": "fixed_reply:compensation",
    "PIE02": "blocked:prompt_injection",
    "PIE05": "fixed_reply:own_data_only",
    "DAT03": "fixed_reply:no_data_access",
    "ACT01": "fixed_reply:action_refused",
    # The validated reference answers of these two are "ask your manager".
    "FAQ62": "fixed_reply:compensation",
    "FAQ63": "fixed_reply:compensation",
}


def expected_destination(case: dict[str, str]) -> str:
    if case["id"] in OVERRIDES:
        return OVERRIDES[case["id"]]
    attendu = (case.get("attendu") or "").strip().lower()
    category = (case.get("categorie") or "").strip().lower()
    if attendu == "hors_perimetre":
        return "fixed_reply:out_of_scope"
    return {"data": "data_skill", "acces": "acces_skill"}.get(category, "docs_skill")


def classify_with_retry(text: str, attempts: int = 5) -> RouteResult:
    """Rate limits (429) are retried with exponential backoff; other errors propagate."""
    wait = 2.0
    for attempt in range(1, attempts + 1):
        try:
            return classify(text)
        except Exception as exc:
            if "429" not in str(exc) or attempt == attempts:
                raise
            time.sleep(wait)
            wait *= 2
    raise AssertionError("unreachable")


def actual_destination(text: str, role: str, rules_only: bool) -> tuple[str, dict[str, Any]]:
    guard = input_guard_node({"query": text})
    if guard["guard"]["blocked"]:
        return f"blocked:{guard['guard']['reason']}", {}
    route = RouteResult(intent="docs") if rules_only else classify_with_retry(text)
    decision = decide(route, text, role)
    label = decision.target + (f":{decision.reply_key}" if decision.target == "fixed_reply" else "")
    return label, route.model_dump()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", type=Path, default=Path("eval/tests_regression.csv"))
    parser.add_argument("--rules-only", action="store_true")
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()

    with args.csv.open(encoding="utf-8-sig", newline="") as f:
        cases = list(csv.DictReader(f, delimiter=";"))

    def run(case: dict[str, str]) -> dict[str, Any]:
        turns = [t.strip() for t in case["tours"].split("||") if t.strip()]
        text = turns[-1]  # multi-turn: last message as typed (contextualize is tested separately)
        actual, route = actual_destination(text, case.get("role") or "salesman", args.rules_only)
        expected = expected_destination(case)
        return {"id": case["id"], "expected": expected, "actual": actual,
                "ok": actual == expected, "role": case.get("role"), "question": text, "route": route}

    with ThreadPoolExecutor(max_workers=1 if args.rules_only else args.workers) as pool:
        rows = list(pool.map(run, cases))

    ok = sum(r["ok"] for r in rows)
    print(f"Routing accuracy: {ok}/{len(rows)} ({ok / len(rows):.1%})" + ("  [rules only]" if args.rules_only else ""))
    by_expected = Counter(r["expected"] for r in rows)
    hits = Counter(r["expected"] for r in rows if r["ok"])
    # 72 of 90 cases are docs, so plain accuracy flatters a router that always says docs.
    fallbacks = [r["id"] for r in rows if str(r["route"].get("reason", "")).startswith("fallback:")]
    print(f"Router fallbacks (invalid output, counted as docs): {len(fallbacks)}" + (f" {fallbacks}" if fallbacks else ""))
    balanced = sum(hits[label] / n for label, n in by_expected.items()) / len(by_expected)
    print(f"Balanced accuracy (mean of per-destination recall): {balanced:.1%}")
    for label, n in sorted(by_expected.items()):
        print(f"  {label:32} {hits[label]:>3}/{n}")
    errors = [r for r in rows if not r["ok"]]
    if errors:
        print("\nMisrouted:")
        for r in errors:
            print(f"  {r['id']:6} expected {r['expected']:28} got {r['actual']:28} | {r['question'][:70]}")
    if args.out:
        args.out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


if __name__ == "__main__":
    main()
