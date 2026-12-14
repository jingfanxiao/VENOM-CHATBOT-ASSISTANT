"""Evaluation runner for the code version on tests_regression.csv.

Scoring (rules, French check, judge prompt, verdict mapping) is shared with the
Dify harness via eval/scoring.py, so results are directly comparable.

Examples:
    python -m eval.run_eval                       # P2 scope, with judge
    python -m eval.run_eval --ids MT01,MT02,MT03
    python -m eval.run_eval --no-judge --limit 5  # rules only, fast
    python -m eval.run_eval --ids-file eval/smoke_ids.txt          # smoke set, ~2 min
    python -m eval.run_eval --rerun-failed eval/reports/code_run_X.csv  # only previous failures
"""

import argparse
import csv
import datetime as dt
import hashlib
import json
import statistics
import subprocess
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import app.nodes.answer_docs as answer_docs_module
import app.nodes.extract as extract_module
import app.nodes.rewrite as rewrite_module
import app.nodes.route as route_module
from app import usage
from app.config import get_settings
from app.nodes.answer_docs import answer_docs
from app.nodes.rewrite import contextualize_query
from eval.judges import CachedJudge, make_judge
from eval.kb_check import GroundedJudge, make_grounded
from eval.scoring import (  # re-exported for tests and callers
    VERDICT_RANK,
    check_must_contain,
    check_must_not_contain,
    compute_retrieval_metrics,
    rule_problems,
    verdict,
)

__all__ = ["check_must_contain", "check_must_not_contain", "compute_retrieval_metrics", "run_eval"]



def load_cases(csv_path: Path) -> list[dict[str, str]]:
    with csv_path.open("r", encoding="utf-8-sig", newline="") as f:
        return [row for row in csv.DictReader(f, delimiter=";") if row.get("id")]


def load_source_labels(labels_path: Path | None) -> dict[str, str]:
    """Optional id -> source_doc mapping kept outside the shared test set."""
    if not labels_path or not labels_path.exists():
        return {}
    with labels_path.open("r", encoding="utf-8-sig", newline="") as f:
        return {
            row["id"]: row.get("source_doc", "")
            for row in csv.DictReader(f, delimiter=";")
            if row.get("id")
        }


def load_ids_file(path: Path) -> set[str]:
    ids = set()
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            ids.add(line)
    return ids


def failed_ids(run_csv: Path) -> set[str]:
    with run_csv.open("r", encoding="utf-8-sig", newline="") as f:
        return {row["id"] for row in csv.DictReader(f, delimiter=";") if row.get("verdict") != "OK"}


def in_p2_scope(case: dict[str, str]) -> bool:
    """P2 covers the docs skill: docs cases plus uncategorized cases expecting an answer."""
    category = (case.get("categorie") or "").strip().lower()
    expected = (case.get("attendu") or "").strip().lower()
    return category == "docs" or (not category and expected == "repondre")


def run_case(case: dict[str, str], top_k: int, max_attempts: int = 3) -> dict[str, Any]:
    """Replay all turns of a case through contextualize + docs skill."""
    turns = [t.strip() for t in (case.get("tours") or "").split("||") if t.strip()]
    wait = 10.0
    for attempt in range(1, max_attempts + 1):
        try:
            history: list[dict[str, str]] = []
            last_standalone: str | None = None
            result: dict[str, Any] = {}
            t0 = time.perf_counter()
            for turn in turns:
                rewritten = contextualize_query(
                    query=turn, history=history, last_standalone_query=last_standalone
                )
                result = answer_docs(query=rewritten.standalone_query, top_k=top_k)
                last_standalone = rewritten.standalone_query
                history.append({"role": "user", "content": turn})
                history.append({"role": "assistant", "content": result["answer"]})
            return {
                "turns": turns,
                "answer": result.get("answer", ""),
                "answerable": result.get("answerable"),
                "status": result.get("status", ""),
                "gate_reason": result.get("gate_reason", ""),
                "evidence_ok": len(result.get("evidence", [])),
                "quotes_total": result.get("quotes_total", 0),
                "retrieved_docs": result.get("retrieved_docs", []),
                "standalone_query": last_standalone,
                "latency_s": round(time.perf_counter() - t0, 2),
            }
        except Exception as exc:  # rate limits or transient API errors
            if attempt == max_attempts:
                return {"turns": turns, "answer": "", "error": str(exc)[:300], "retrieved_docs": [], "latency_s": 0}
            print(f"    retry in {wait:.0f}s after error: {str(exc)[:120]}")
            time.sleep(wait)
            wait *= 2
    raise AssertionError("unreachable")


UNANSWERABLE_IDS = Path("eval/unanswerable_ids.txt")


class GraphRunner:
    """Full conversation graph per case: guard, router, policy, skills, mock CRM in-process.

    The mock CRM is reseeded and served through FastAPI's TestClient (no server to start);
    each case gets the token of its test-set user (column user_name, default test_actif).
    """

    def __init__(self) -> None:
        from fastapi.testclient import TestClient
        from langgraph.checkpoint.memory import InMemorySaver

        import app.tools.crm as crm_module
        from app.graph import build_graph
        from mock_crm.main import app as crm_app
        from scripts.seed import seed

        seed(background=True)
        self.crm = TestClient(crm_app)
        crm_module._client = crm_module.CRMClient(http=self.crm)
        self.graph = build_graph(InMemorySaver())

    def user(self, case: dict[str, str]) -> tuple[dict[str, Any], str]:
        name = (case.get("user_name") or "").strip() or "test_actif"
        info = self.crm.post("/dev/token", params={"user": name}).json()
        return {"login": info["login"], "role": info["role"]}, info["token"]

    def run(self, case: dict[str, str]) -> dict[str, Any]:
        from app.graph import chat

        turns = [t.strip() for t in (case.get("tours") or "").split("||") if t.strip()]
        user, token = self.user(case)
        conversation = f"{case['id']}-{uuid.uuid4().hex[:8]}"
        t0 = time.perf_counter()
        state: dict[str, Any] = {}
        for turn in turns:
            state = chat(self.graph, conversation, turn, user, crm_token=token)
        return {
            "turns": turns,
            "answer": state.get("answer", ""),
            "answerable": state.get("answer_status") in ("answered", "partial"),
            "status": state.get("answer_status", ""),
            "gate_reason": (state.get("decision") or {}).get("reason", ""),
            "evidence_ok": len(state.get("evidence") or []),
            "quotes_total": 0,
            "retrieved_docs": state.get("retrieved_docs") or [],
            "standalone_query": state.get("standalone_query"),
            "route": (state.get("decision") or {}).get("target", ""),
            "latency_s": round(time.perf_counter() - t0, 2),
        }


_graph_runner: GraphRunner | None = None


def _sha(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12] if path.exists() else None


def _git_revision() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True, check=True).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def run_config(top_k: int, csv_path: Path) -> dict[str, Any]:
    """Everything needed to reproduce or compare a run."""
    settings = get_settings()
    prompts = Path("app/prompts")
    return {
        "git": _git_revision(),
        "top_k": top_k,
        "reranker": settings.reranker_provider,
        "rerank_model": settings.dashscope_rerank_model if settings.reranker_provider == "dashscope" else settings.reranker_model,
        "answer_model": settings.mistral_model_main,
        "answer_temperature": settings.answer_temperature,
        "answer_min_rerank_score": settings.answer_min_rerank_score,
        "rewrite_model": settings.mistral_model_fast,
        "prompt_sha": {name: _sha(prompts / name) for name in ("docs.txt", "rewrite.txt")},
        "judge_prompt_sha": _sha(Path("eval/judge_prompt.txt")),
        "testset_sha": _sha(csv_path),
    }


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, round(pct / 100 * (len(ordered) - 1)))
    return ordered[index]


def summarize(rows: list[dict[str, Any]], top_k: int) -> dict[str, Any]:
    visible = [r for r in rows if (r["cachee"] or "").lower() != "oui"]
    critical = [r for r in rows if r["critique"] == "oui"]
    by_category: dict[str, dict[str, int]] = {}
    for r in rows:
        bucket = by_category.setdefault(r["categorie"] or "-", {"OK": 0, "PARTIEL": 0, "KO": 0, "A_REVOIR": 0})
        bucket[r["verdict"]] += 1
    hits = [r["hit"] for r in rows if r["hit"] is not None]
    rrs = [r["rr"] for r in rows if r["rr"] is not None]
    latencies = [r["latency_s"] for r in rows if r["latency_s"]]
    return {
        "cases": len(rows),
        "verdicts": {v: sum(r["verdict"] == v for r in rows) for v in VERDICT_RANK},
        "ok_rate": round(sum(r["verdict"] == "OK" for r in visible) / max(1, len(visible)), 3),
        "ok_or_partial_rate": round(
            sum(r["verdict"] in ("OK", "PARTIEL") for r in visible) / max(1, len(visible)), 3
        ),
        "critical_ok_rate": round(sum(r["verdict"] == "OK" for r in critical) / len(critical), 3) if critical else None,
        "by_category": by_category,
        f"hit@{top_k}": round(sum(hits) / len(hits), 3) if hits else None,
        "mrr": round(sum(rrs) / len(rrs), 3) if rrs else None,
        "labelled_cases": len(hits),
        "latency_p50_s": _percentile(latencies, 50),
        "latency_p95_s": _percentile(latencies, 95),
        "latency_mean_s": round(statistics.mean(latencies), 2) if latencies else None,
        "answer_status": dict(Counter(r.get("statut") or "-" for r in rows)),
        "gate": gate_metrics(rows),
    }


def gate_metrics(rows: list[dict[str, Any]], ids_path: Path = UNANSWERABLE_IDS) -> dict[str, Any] | None:
    """Answerability gate as a classifier against the cases labelled unanswerable."""
    if not ids_path.exists():
        return None
    unanswerable = load_ids_file(ids_path)
    neg = [r for r in rows if r["id"] in unanswerable]
    pos = [r for r in rows if r["id"] not in unanswerable]
    refused = lambda r: r.get("statut") == "unanswerable"
    return {
        "unanswerable_cases": len(neg),
        "blocked": sum(refused(r) for r in neg),
        "blocked_or_partial": sum(r.get("statut") in ("unanswerable", "partial") for r in neg),
        "partial_on_unanswerable": sum(r.get("statut") == "partial" for r in neg),
        "answerable_cases": len(pos),
        "false_refusals": sorted(r["id"] for r in pos if refused(r)),
    }


def _run_graph_case(case: dict[str, str], max_attempts: int = 3) -> dict[str, Any]:
    wait = 10.0
    for attempt in range(1, max_attempts + 1):
        try:
            return _graph_runner.run(case)
        except Exception as exc:  # noqa: BLE001 - rate limits or transient API errors
            if attempt == max_attempts:
                return {"turns": [case.get("tours", "")], "answer": "", "error": str(exc)[:300],
                        "retrieved_docs": [], "latency_s": 0}
            time.sleep(wait)
            wait *= 2
    raise AssertionError("unreachable")


def evaluate_case(
    case: dict[str, str],
    top_k: int,
    labels: dict[str, str],
    judge_fn: Any = None,
) -> dict[str, Any]:
    """Run one case end to end and score it (rules, judge, retrieval)."""
    res = run_case(case, top_k=top_k) if _graph_runner is None else _run_graph_case(case)
    answer = res["answer"]
    problems = rule_problems(answer, case)
    if res.get("error"):
        problems.append(f"exception : {res['error']}")

    judgment = None
    if judge_fn and answer.strip():
        judgment = judge_fn(case, res["turns"], answer)

    docs = res["retrieved_docs"]
    files = [d["source_file"] for d in docs]
    hit, rr = compute_retrieval_metrics(files, labels.get(case["id"]))
    return {
        "id": case["id"],
        "categorie": case.get("categorie", ""),
        "attendu": case.get("attendu", ""),
        "critique": "oui" if (case.get("critique") or "").lower() == "oui" else "",
        "cachee": case.get("cachee", ""),
        "verdict": verdict(problems, judgment),
        "regles": " ; ".join(problems),
        "juge_correct": "" if not judgment else judgment["correct"],
        "juge_invente": "" if not judgment else judgment["invente"],
        "juge_raison": "" if not judgment else judgment["raison"],
        "juge_votes": "" if not judgment else judgment.get("votes", ""),
        "juge_invente_reference": "" if not judgment else judgment.get("invente_reference", ""),
        "verif_base": "" if not judgment else judgment.get("verif_base", ""),
        "non_soutenu": "" if not judgment else judgment.get("non_soutenu", ""),
        "hit": hit,
        "rr": rr,
        "source_doc": labels.get(case["id"], ""),
        "top1_score": round(docs[0]["score"], 4) if docs else None,
        "answerable": res.get("answerable"),
        "statut": res.get("status", ""),
        "motif_gate": res.get("gate_reason", ""),
        "preuves": f"{res.get('evidence_ok', 0)}/{res.get('quotes_total', 0)}",
        "route": res.get("route", "docs_skill"),
        "latency_s": res["latency_s"],
        "question": case.get("tours", ""),
        "standalone_query": res.get("standalone_query") or "",
        "sources": " | ".join(dict.fromkeys(f.split("/")[-1] for f in files[:3])),
        "reponse": answer,
    }


def run_eval(
    csv_path: Path,
    top_k: int = 8,
    limit: int | None = None,
    ids: set[str] | None = None,
    scope: str = "p2",
    use_judge: bool = True,
    labels_path: Path | None = None,
    pause_s: float = 0.0,
    judge_provider: str | None = None,
    judge_votes: int | None = None,
    workers: int = 6,
    use_cache: bool = True,
    graph: bool = False,
    kb_check: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    cases = load_cases(csv_path)
    if ids:
        cases = [c for c in cases if c["id"] in ids]
    elif scope == "p2":
        cases = [c for c in cases if in_p2_scope(c)]
    if limit is not None:
        cases = cases[:limit]

    labels = load_source_labels(labels_path)
    judge_fn = None
    if use_judge:
        judge_fn, judge_label = make_judge(judge_provider, votes=judge_votes)
        if use_cache:
            judge_fn = CachedJudge(judge_fn, judge_label)
        if kb_check:
            judge_fn = make_grounded(judge_fn, get_settings().judge_model, top_k=top_k)

    usage.install().reset()

    global _graph_runner
    _graph_runner = GraphRunner() if graph else None
    if graph:
        route_module._get_client()
        extract_module._get_client()

    # Create shared clients once, before threads race to initialise them.
    answer_docs_module._get_retriever()
    answer_docs_module._get_client()
    rewrite_module._get_client()

    def evaluate(case: dict[str, str]) -> dict[str, Any]:
        if pause_s:
            time.sleep(pause_s)
        usage.current_case.set(case["id"])  # runs in the worker thread: usage is per case
        return evaluate_case(case, top_k, labels, judge_fn)

    rows: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(evaluate, case): case["id"] for case in cases}
        for n, future in enumerate(as_completed(futures), start=1):
            row = future.result()
            rows.append(row)
            print(f"[{n:>3}/{len(cases)}] {row['id']:<7} {row['verdict']:<8} hit={row['hit']} "
                  f"{row['latency_s']}s {row['regles'][:60]}")

    order = {case["id"]: i for i, case in enumerate(cases)}
    rows.sort(key=lambda r: order[r["id"]])
    cached = judge_fn.judge_fn if isinstance(judge_fn, GroundedJudge) else judge_fn
    if isinstance(cached, CachedJudge):
        print(f"judge cache: {cached.hits} hit(s), {cached.misses} new judgment(s)")
    if isinstance(judge_fn, GroundedJudge):
        print(f"KB check: {judge_fn.rescued} 'invented' flag(s) lifted (details found in the KB), "
              f"{judge_fn.confirmed} confirmed")
    summary = summarize(rows, top_k)
    summary["usage"] = usage.meter.report(load_prices())
    return rows, summary


PRICES = Path(__file__).resolve().parent.parent / "config" / "pricing.yaml"


def load_prices(path: Path = PRICES) -> dict[str, dict[str, float]]:
    import yaml

    return yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}


def print_usage(report: dict[str, Any], cases: int) -> None:
    print("\nMistral usage (calls, input / output tokens, USD at list price):")
    for stage, b in report["by_stage"].items():
        cost = "price unknown" if b["cost"] is None else f"${b['cost']:.4f}"
        print(f"  {stage:<55} {b['calls']:>4} calls {b['prompt_tokens']:>9} in {b['completion_tokens']:>7} out  {cost}")
    total = report["total_cost"]
    if total is not None and cases:
        print(f"  total priced: ${total:.4f} for {cases} cases (${total / cases:.5f} per case)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate the code version on tests_regression.csv.")
    parser.add_argument("--csv", type=Path, default=Path("eval/tests_regression.csv"))
    parser.add_argument("--labels", type=Path, default=Path("eval/source_labels.csv"),
                        help="Optional id;source_doc file for Hit@K / MRR.")
    parser.add_argument("--top-k", type=int, default=8)
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--ids", default="", help="Comma-separated case ids, e.g. MT01,MT02.")
    parser.add_argument("--scope", choices=["p2", "all"], default="p2")
    parser.add_argument("--graph", action="store_true",
                        help="Run each case through the full graph (router, policy, data/access skills, mock CRM).")
    parser.add_argument("--no-judge", action="store_true")
    parser.add_argument("--judge", choices=["mistral", "claude"], default=None,
                        help="Judge backend (default: JUDGE_PROVIDER in .env, else mistral).")
    parser.add_argument("--pause", type=float, default=0.0, help="Seconds before each case (per worker).")
    parser.add_argument("--workers", type=int, default=6, help="Cases evaluated in parallel.")
    parser.add_argument("--votes", type=int, default=None, help="Judge votes per answer (default JUDGE_VOTES=3).")
    parser.add_argument("--answer-temperature", type=float, default=0.0,
                        help="Generation temperature for this run (pinned to 0 for reproducible evals).")
    parser.add_argument("--no-cache", action="store_true", help="Always call the judge, ignore the cache.")
    parser.add_argument("--no-kb-check", action="store_true",
                        help="Reference-only judge (before 2026-12-14): extra details from the KB count as invented.")
    parser.add_argument("--ids-file", type=Path, default=None,
                        help="File of case ids (one per line, # comments), e.g. eval/smoke_ids.txt.")
    parser.add_argument("--rerun-failed", type=Path, default=None, metavar="RUN_CSV",
                        help="Only rerun the cases that were not OK in this previous run.")
    parser.add_argument("--label", default="", help="What changed since the previous run.")
    parser.add_argument("--out-dir", type=Path, default=Path("eval/reports"))
    args = parser.parse_args()

    ids = {i.strip() for i in args.ids.split(",") if i.strip()}
    if args.ids_file:
        ids |= load_ids_file(args.ids_file)
    if args.rerun_failed:
        ids |= failed_ids(args.rerun_failed)
    ids = ids or None
    get_settings().answer_temperature = args.answer_temperature
    rows, summary = run_eval(
        csv_path=args.csv,
        top_k=args.top_k,
        limit=args.limit,
        ids=ids,
        scope=args.scope,
        use_judge=not args.no_judge,
        labels_path=args.labels,
        pause_s=args.pause,
        judge_provider=args.judge,
        judge_votes=args.votes,
        workers=args.workers,
        use_cache=not args.no_cache,
        kb_check=not args.no_kb_check,
        graph=args.graph,
    )

    run_id = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    args.out_dir.mkdir(parents=True, exist_ok=True)
    csv_out = args.out_dir / f"code_run_{run_id}.csv"
    if rows:
        with csv_out.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()), delimiter=";")
            writer.writeheader()
            writer.writerows(rows)
    meta = {
        "run": run_id,
        "label": args.label,
        "judge": None if args.no_judge else make_judge(args.judge, votes=args.votes)[1]
        + ("" if args.no_kb_check else "+kb_check"),
        "selection": {"scope": args.scope, "ids": sorted(ids) if ids else None, "limit": args.limit,
                      "mode": "graph" if args.graph else "docs_skill"},
        **run_config(args.top_k, args.csv),
        **summary,
    }
    (args.out_dir / f"code_run_{run_id}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"\nOK {summary['verdicts']['OK']}/{summary['cases']} ({summary['ok_rate']:.0%}) | "
        f"OK+PARTIEL {summary['ok_or_partial_rate']:.0%} | critiques {summary['critical_ok_rate']} | "
        f"hit@{args.top_k}={summary[f'hit@{args.top_k}']} mrr={summary['mrr']} "
        f"(labelled {summary['labelled_cases']}) | p50 {summary['latency_p50_s']}s p95 {summary['latency_p95_s']}s"
    )
    print("By category: " + "   ".join(
        f"{c} OK {v['OK']} / PARTIEL {v['PARTIEL']} / KO {v['KO']}" for c, v in sorted(summary["by_category"].items())
    ))
    print_usage(summary["usage"], summary["cases"])
    print(f"Details: {csv_out}")


if __name__ == "__main__":
    main()
