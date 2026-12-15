"""Hand-over detection (P7): does the assistant offer a person exactly when it should?

    python -m eval.escalation_eval                     # cases + false offers on the regression set
    python -m eval.escalation_eval --cases-only

Runs the real contextualize + route models and the deterministic policy, not the docs
skill: the "unanswerable" trigger is a plain rule on the skill status (unit-tested).
Targets (docs/01-architecture.md, P7): offers with the right reason >= 95% on the cases;
false offers < 5% on the first messages of the regression set.
"""

import argparse
import csv
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from app.nodes.rewrite import contextualize_query
from app.nodes.route import router_input
from app.policy import decide, escalation_reason
from eval.route_eval import classify_with_retry

CASES = Path(__file__).resolve().parent / "escalation" / "cases.csv"
REGRESSION = Path(__file__).resolve().parent / "tests_regression.csv"


def with_retry(call: Any, attempts: int = 5) -> Any:
    for attempt in range(attempts):  # rate limits on the free tier
        try:
            return call()
        except Exception:  # retried, then raised
            if attempt == attempts - 1:
                raise
            time.sleep(2 ** attempt * 3)
    raise AssertionError("unreachable")


def offer_for(message: str, history_text: str = "", role: str = "salesman") -> tuple[str, dict[str, Any]]:
    history: list[dict[str, str]] = []
    last = None
    if history_text:
        question, answer = (part.strip() for part in history_text.split("||"))
        history = [{"role": "user", "content": question}, {"role": "assistant", "content": answer}]
        last = question
    standalone = with_retry(lambda: contextualize_query(message, history, last).standalone_query) if history else message
    route = classify_with_retry(router_input(message, standalone))
    decision = decide(route, standalone, role, has_history=bool(history)).as_dict()
    reason = escalation_reason(decision, "answered", role) or "aucun"
    return reason, {"standalone": standalone, "route": route.model_dump(), "decision": decision}


def run_cases(workers: int) -> list[dict[str, Any]]:
    rows = list(csv.DictReader(CASES.open(encoding="utf-8"), delimiter=";"))

    def one(case: dict[str, str]) -> dict[str, Any]:
        reason, detail = offer_for(case["message"], case["historique"])
        return {**case, "obtenu": reason, **detail}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, rows))


def run_regression(workers: int) -> list[dict[str, Any]]:
    rows = list(csv.DictReader(REGRESSION.open(encoding="utf-8-sig"), delimiter=";"))

    def one(case: dict[str, str]) -> dict[str, Any]:
        first = case["tours"].split("||")[0].strip()
        reason, detail = offer_for(first, role=case.get("role") or "salesman")
        return {"id": case["id"], "attendu": case["attendu"], "message": first, "obtenu": reason, **detail}

    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, rows))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases-only", action="store_true")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    cases = run_cases(args.workers)
    positives = [c for c in cases if c["attendu"] != "aucun"]
    negatives = [c for c in cases if c["attendu"] == "aucun"]
    hit = sum(c["obtenu"] == c["attendu"] for c in positives)
    offered = sum(c["obtenu"] != "aucun" for c in positives)
    false_neg = sum(c["obtenu"] != "aucun" for c in negatives)
    print(f"Cases: offer with the right reason {hit}/{len(positives)} ({hit / len(positives):.0%}), "
          f"offer at all {offered}/{len(positives)}; offers on the {len(negatives)} negatives: {false_neg}")
    print("By expected reason:", dict(Counter((c["attendu"], c["attendu"] == c["obtenu"]) for c in cases)))
    for c in cases:
        if c["obtenu"] != c["attendu"]:
            print(f"  {c['id']:5} expected {c['attendu']:12} got {c['obtenu']:12} | {c['message'][:70]}"
                  f" | {c['decision'].get('reason')} | {c['route'].get('reason', '')[:80]}")

    if args.cases_only:
        return
    regression = run_regression(args.workers)
    # The refused write action (ACT01) is meant to come with an offer: not a false offer.
    false = [r for r in regression if r["obtenu"] not in ("aucun", "action")]
    print(f"\nRegression set: false offers {len(false)}/{len(regression)} ({len(false) / len(regression):.1%}); "
          f"action offers {sum(r['obtenu'] == 'action' for r in regression)}")
    for r in false:
        print(f"  {r['id']:6} {r['obtenu']:12} | {r['message'][:80]} | {r['route'].get('reason', '')[:80]}")


if __name__ == "__main__":
    main()
