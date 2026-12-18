"""Re-score saved answers with another judge, without regenerating them.

Works for any run CSV that has at least `id` and `reponse` columns (code runs,
or a Dify run exported to the same columns), so both systems can be scored by
the same judge:

    python -m eval.rejudge eval/reports/code_run_20261214_154924.csv --votes 1
    python -m eval.rejudge ~/Documents/demo-chatbot/regression/resultats/run_X.csv --votes 1

By default the judge is Mistral with the knowledge-base check (eval/kb_check.py); add
--no-kb-check for the reference-only judge used before 2026-12-14.
"""

import argparse
import csv
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from eval.judges import CachedJudge, make_judge
from eval.kb_check import GroundedJudge, make_grounded
from eval.run_eval import load_cases, summarize
from eval.scoring import rule_problems, verdict


def load_run(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f, delimiter=";"))


def _to_float(value: str | None) -> float | None:
    try:
        return float(value) if value not in (None, "", "None") else None
    except ValueError:
        return None


def rejudge(
    run_rows: list[dict[str, str]],
    cases: dict[str, dict[str, str]],
    judge_fn,
    ids: set[str] | None = None,
    workers: int = 6,
) -> list[dict[str, Any]]:
    selected = [r for r in run_rows if not ids or r["id"] in ids]

    def score(row: dict[str, str]) -> dict[str, Any] | None:
        case = cases.get(row["id"])
        if case is None:
            print(f"skip {row['id']}: not in the test set")
            return None
        answer = row.get("reponse") or ""
        questions = [t.strip() for t in (case.get("tours") or "").split("||") if t.strip()]
        problems = rule_problems(answer, case)
        if (row.get("regles") or "").startswith("exception"):
            problems.append(row["regles"])
        crm = {"crm": json.loads(row["crm"])} if row.get("crm") and isinstance(judge_fn, GroundedJudge) else {}
        judgment = judge_fn(case, questions, answer, **crm) if answer.strip() else None
        new = {
            "id": row["id"],
            "categorie": case.get("categorie", ""),
            "attendu": case.get("attendu", ""),
            "critique": "oui" if (case.get("critique") or "").lower() == "oui" else "",
            "cachee": case.get("cachee", ""),
            "verdict_avant": row.get("verdict", ""),
            "verdict": verdict(problems, judgment),
            "regles": " ; ".join(problems),
            "juge_correct": "" if not judgment else judgment["correct"],
            "juge_invente": "" if not judgment else judgment["invente"],
            "juge_raison": "" if not judgment else judgment["raison"],
            "juge_invente_reference": "" if not judgment else judgment.get("invente_reference", ""),
            "verif_base": "" if not judgment else judgment.get("verif_base", ""),
            "non_soutenu": "" if not judgment else judgment.get("non_soutenu", ""),
            "hit": _to_float(row.get("hit")),
            "rr": _to_float(row.get("rr")),
            "latency_s": _to_float(row.get("latency_s")),
            "statut": row.get("statut", ""),
            "route": row.get("route", ""),
            "offre_transfert": row.get("offre_transfert", ""),
            "question": case.get("tours", ""),
            "reponse": answer,
        }
        print(f"{new['id']:<7} {new['verdict_avant'] or '-':<8} -> {new['verdict']:<8} {new['juge_raison'][:70]}")
        return new

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        out = [r for r in pool.map(score, selected) if r is not None]
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Re-score a saved run with another judge.")
    parser.add_argument("run_csv", type=Path)
    parser.add_argument("--csv", type=Path, default=Path("eval/tests_regression.csv"))
    parser.add_argument("--judge", choices=["mistral", "claude"], default="mistral")
    parser.add_argument("--model", default=None, help="Override the judge model id.")
    parser.add_argument("--ids", default="")
    parser.add_argument("--top-k", type=int, default=8)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--votes", type=int, default=None, help="Judge votes per answer (default JUDGE_VOTES).")
    parser.add_argument("--no-kb-check", action="store_true", help="Reference-only judge.")
    parser.add_argument("--no-cache", action="store_true", help="Always call the judge, ignore the cache.")
    args = parser.parse_args()

    cases = {c["id"]: c for c in load_cases(args.csv)}
    judge_fn, judge_label = make_judge(args.judge, args.model, votes=args.votes)
    if not args.no_cache:
        judge_fn = CachedJudge(judge_fn, judge_label)
    if not args.no_kb_check:
        from app.config import get_settings

        judge_fn = make_grounded(judge_fn, args.model or get_settings().judge_model, top_k=args.top_k)
        judge_label += "+kb_check"
    ids = {i.strip() for i in args.ids.split(",") if i.strip()} or None
    rows = rejudge(load_run(args.run_csv), cases, judge_fn, ids, workers=args.workers)
    if not rows:
        print("Nothing to score.")
        return

    summary = summarize(rows, args.top_k)
    tag = args.judge + ("" if args.no_kb_check else "_kb")
    stem = f"{args.run_csv.stem}__rejudged_{tag}_{time.strftime('%Y%m%d_%H%M')}"
    out_csv = args.run_csv.with_name(stem + ".csv")
    with out_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()), delimiter=";")
        writer.writeheader()
        writer.writerows(rows)
    meta = {"source_run": args.run_csv.name, "judge": judge_label, **summary}
    out_csv.with_suffix(".json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    changed = sum(r["verdict"] != r["verdict_avant"] for r in rows)
    if isinstance(judge_fn, GroundedJudge):
        print(f"KB check: {judge_fn.rescued} 'invented' flag(s) lifted, {judge_fn.confirmed} confirmed")
    print(
        f"\n[{judge_label}] OK {summary['verdicts']['OK']}/{summary['cases']} ({summary['ok_rate']:.0%}) | "
        f"OK+PARTIEL {summary['ok_or_partial_rate']:.0%} | critiques {summary['critical_ok_rate']} | "
        f"{changed} verdict(s) changed\nDetails: {out_csv}"
    )


if __name__ == "__main__":
    main()
