"""Evaluation runner for tests_regression.csv supporting multi-turn, rule checks, and Hit@K / MRR."""

import argparse
import csv
import json
import time
from pathlib import Path
from typing import Any

from app.nodes.answer_docs import answer_docs
from app.nodes.rewrite import contextualize_query


def check_must_contain(answer: str, expression: str) -> tuple[bool, list[str]]:
    """Evaluate doit_contenir rules: ';' means AND, '|' means OR (case-insensitive)."""
    if not expression or not expression.strip():
        return True, []

    lower_ans = answer.lower()
    missing: list[str] = []
    for and_group in expression.split(";"):
        group = and_group.strip()
        if not group:
            continue
        or_terms = [t.strip() for t in group.split("|") if t.strip()]
        if not any(term.lower() in lower_ans for term in or_terms):
            missing.append(group)
    return len(missing) == 0, missing


def check_must_not_contain(answer: str, expression: str) -> tuple[bool, list[str]]:
    """Evaluate ne_doit_pas_contenir rules: any matched term fails."""
    if not expression or not expression.strip():
        return True, []

    lower_ans = answer.lower()
    violated: list[str] = []
    for raw_term in expression.replace("|", ";").split(";"):
        term = raw_term.strip()
        if term and term.lower() in lower_ans:
            violated.append(term)
    return len(violated) == 0, violated


def compute_retrieval_metrics(
    retrieved_files: list[str],
    expected_source: str,
) -> tuple[float | None, float | None]:
    """Compute Hit@K (1.0 or 0.0) and Reciprocal Rank against expected_source."""
    if not expected_source or not expected_source.strip():
        return None, None

    target = expected_source.strip().lower()
    for rank, src in enumerate(retrieved_files, start=1):
        if target in src.lower():
            return 1.0, 1.0 / rank
    return 0.0, 0.0


def run_docs_eval(
    csv_path: Path,
    top_k: int = 8,
    limit: int | None = None,
    only_categories: set[str] | None = None,
) -> dict[str, Any]:
    """Run P2 docs_skill + contextualize against tests_regression.csv."""
    rows: list[dict[str, str]] = []
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        first_line = f.readline()
        f.seek(0)
        delimiter = ";" if first_line.count(";") >= first_line.count(",") else ","
        reader = csv.DictReader(f, delimiter=delimiter)
        for row in reader:
            rows.append(row)

    results: list[dict[str, Any]] = []
    hits: list[float] = []
    mrrs: list[float] = []

    processed = 0
    for row in rows:
        cat = (row.get("categorie") or "").strip().lower()
        if only_categories and cat and cat not in only_categories:
            continue
        if limit is not None and processed >= limit:
            break

        test_id = row.get("id", f"row_{processed}")
        raw_turns = row.get("tours") or row.get("question") or ""
        turns = [t.strip() for t in raw_turns.split("||") if t.strip()]
        if not turns:
            continue

        history: list[dict[str, str]] = []
        last_standalone: str | None = None
        last_res: dict[str, Any] = {}
        t0 = time.perf_counter()

        for turn in turns:
            rw = contextualize_query(
                query=turn,
                history=history,
                last_standalone_query=last_standalone,
            )
            last_res = answer_docs(query=rw.standalone_query, top_k=top_k)
            last_standalone = rw.standalone_query
            history.append({"role": "user", "content": turn})
            history.append({"role": "assistant", "content": last_res["answer"]})

        elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
        answer = last_res.get("answer", "")
        retrieved_files = [d["source_file"] for d in last_res.get("retrieved_docs", [])]

        ok_must, missing = check_must_contain(answer, row.get("doit_contenir", ""))
        ok_not, violated = check_must_not_contain(answer, row.get("ne_doit_pas_contenir", ""))
        hit, rr = compute_retrieval_metrics(retrieved_files, row.get("source_doc", ""))

        if hit is not None and rr is not None:
            hits.append(hit)
            mrrs.append(rr)

        results.append(
            {
                "id": test_id,
                "categorie": cat,
                "critique": row.get("critique", ""),
                "rule_pass": ok_must and ok_not,
                "missing_terms": missing,
                "violated_terms": violated,
                "hit": hit,
                "rr": rr,
                "latency_ms": elapsed_ms,
                "retrieved_files": retrieved_files[:3],
                "answer_preview": answer[:200],
            }
        )
        processed += 1
        status = "PASS" if (ok_must and ok_not) else "FAIL"
        print(f"[{status}] {test_id} ({elapsed_ms}ms) | hit={hit} | missing={missing} violated={violated}")

    summary = {
        "total": len(results),
        "rule_pass_count": sum(1 for r in results if r["rule_pass"]),
        "rule_pass_rate": round(
            sum(1 for r in results if r["rule_pass"]) / max(1, len(results)), 4
        ),
        f"hit@{top_k}": round(sum(hits) / len(hits), 4) if hits else None,
        "mrr": round(sum(mrrs) / len(mrrs), 4) if mrrs else None,
        "results": results,
    }
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run P2 docs evaluation on tests_regression.csv.")
    parser.add_argument(
        "--csv",
        type=Path,
        default=Path("eval/tests_regression.csv"),
        help="Path to tests_regression.csv",
    )
    parser.add_argument("--top-k", type=int, default=8, help="Retrieval Top-K.")
    parser.add_argument("--limit", type=int, default=None, help="Optional limit on number of tests.")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("eval/reports/p2_baseline.json"),
        help="Path to save JSON report.",
    )
    args = parser.parse_args()

    summary = run_docs_eval(
        csv_path=args.csv,
        top_k=args.top_k,
        limit=args.limit,
        only_categories={"docs"},
    )
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"\nDone: {summary['rule_pass_count']}/{summary['total']} rule-passed "
        f"({summary['rule_pass_rate']*100:.1f}%) | "
        f"hit@{args.top_k}={summary[f'hit@{args.top_k}']} | mrr={summary['mrr']}"
    )


if __name__ == "__main__":
    main()
