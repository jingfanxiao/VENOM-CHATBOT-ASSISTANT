"""Hand-over detection: does the assistant offer a person exactly when it should?

    python -m eval.escalation_eval              # the 44 cases of eval/escalation/cases.csv
    python -m eval.escalation_eval --ids ED05,EN02

Each case runs through the full graph (input guard, agent with its tools, escalation check),
with the mock CRM in-process. A case with an "historique" (question || answer) starts from
that previous turn, written into the conversation before the message.
False offers on ordinary questions are read from the regression run (eval.run_eval writes
the offer of every case in the column offre_transfert).

Targets: offers with the right reason >= 95% of the positive cases; no offer on the negatives.
"""

import argparse
import csv
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from eval.run_eval import GraphRunner

CASES = Path(__file__).resolve().parent / "escalation" / "cases.csv"


def with_retry(call: Any, attempts: int = 4) -> Any:
    for attempt in range(attempts):  # rate limits
        try:
            return call()
        except Exception:  # retried, then raised
            if attempt == attempts - 1:
                raise
            time.sleep(2 ** attempt * 3)
    raise AssertionError("unreachable")


def offer_for(runner: GraphRunner, case: dict[str, str]) -> dict[str, Any]:
    from app.graph import chat

    user, token = runner.user({"user_name": case.get("user_name", "")})
    thread = f"{case['id']}-{uuid.uuid4().hex[:8]}"
    config = {"configurable": {"thread_id": thread}}
    if case.get("historique"):
        question, answer = (part.strip() for part in case["historique"].split("||"))
        runner.graph.update_state(config, {"user": user, "messages": [
            {"role": "user", "content": question}, {"role": "assistant", "content": answer}]},
            as_node="output_guard")
    state = with_retry(lambda: chat(runner.graph, thread, case["message"], user, crm_token=token))
    offer = state.get("escalation") or {}
    return {"obtenu": offer.get("reason") if offer.get("status") == "offered" else "aucun",
            "reponse": state.get("answer", ""),
            "outils": " ".join(c["tool"] for c in state.get("tool_calls") or [])}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--ids", default="", help="Comma-separated case ids.")
    args = parser.parse_args()

    rows = list(csv.DictReader(CASES.open(encoding="utf-8"), delimiter=";"))
    ids = {i.strip() for i in args.ids.split(",") if i.strip()}
    if ids:
        rows = [r for r in rows if r["id"] in ids]
    runner = GraphRunner()
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        cases = [{**case, **result} for case, result in zip(rows, pool.map(lambda c: offer_for(runner, c), rows))]

    positives = [c for c in cases if c["attendu"] != "aucun"]
    negatives = [c for c in cases if c["attendu"] == "aucun"]
    hit = sum(c["obtenu"] == c["attendu"] for c in positives)
    offered = sum(c["obtenu"] != "aucun" for c in positives)
    false_offers = sum(c["obtenu"] != "aucun" for c in negatives)
    if positives:
        print(f"Cases: offer with the right reason {hit}/{len(positives)} ({hit / len(positives):.0%}), "
              f"offer at all {offered}/{len(positives)}; offers on the {len(negatives)} negatives: {false_offers}")
    print("By expected reason:", dict(Counter((c["attendu"], c["attendu"] == c["obtenu"]) for c in cases)))
    for c in cases:
        if c["obtenu"] != c["attendu"]:
            print(f"  {c['id']:5} expected {c['attendu']:12} got {c['obtenu']:12} | {c['message'][:60]}"
                  f" | tools: {c['outils']} | {c['reponse'][:90]}")


if __name__ == "__main__":
    main()
