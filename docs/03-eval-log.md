# Evaluation log (code version, P2 docs skill)

Detailed reports live in `eval/reports/` (not in git). Each entry records the run
ids so the CSV/JSON can be found locally; the JSON holds the full configuration
(git revision, models, temperature, prompt and test-set hashes).

## Protocol

- **Scope**: P2 = 72 cases (`categorie=docs`, or uncategorized with `attendu=repondre`).
- **Judge**: same prompt and verdict mapping as the company Dify harness
  (`eval/judge_prompt.txt`, `mistral-large-latest`), **3 votes per answer, majority**.
  A single judgment flipped 4/20 smoke verdicts on identical answers, always on `invente`.
- **Generation** pinned to temperature 0 for evaluation runs.
- **Noise floor** (single judgment, same config): ±2–3 cases on the 20-case smoke set.
  A change counts as an improvement only above that.
- **Loop**: smoke set (`eval/smoke_ids.txt`, ~3 min) while iterating, then the full set
  (~8 min) as the gate before a change is committed. Compare runs case by case with
  `python -m eval.compare_runs BEFORE.csv AFTER.csv`.

## Runs

| Date | Run | Change | OK | OK+PARTIEL | Critical OK | hit@8 / MRR | p50 / p95 |
|---|---|---|---|---|---|---|---|
| 2026-12-11 | 174750 | Baseline v2: hybrid + RRF + qwen3-rerank, top-8, contextualize; prompt v1 | 8/72 (11%) | 12% | 3/7 (43%) | 0.984 / 0.893 | 3.8 s / 6.8 s |
| 2026-12-11 | 175844 | Prompt v2 (no invented escalation, exact terms, no file names in the answer, answer the question asked) | 15/72 (21%) | 29% | 5/7 (71%) | 0.984 / 0.893 | 2.9 s / 5.2 s |

Prompt v2 vs baseline: 13 improved, 1 regressed (FAQ64: now says the information is
not covered although it is), 58 unchanged.

## Findings

- **Retrieval is not the bottleneck**: hit@8 = 0.984 on 61 labelled cases.
- **Judge strictness**: the judge only compares with the reference answer. On the first
  baseline, 40 of 62 `invente` flags were details present in the retrieved passages
  (`eval/check_inventions.py`). Official scores keep the company judge so the Dify
  comparison stays fair; the grounding check is a diagnostic metric.
- **Knowledge gaps**: 11 cases have no supporting passage in the knowledge base
  (FAQ02, 12, 17, 18, 19, 30, 36, 54, 62, 63, MT03); the answerability gate is still off.

## Open items

1. Answerability gate (say "not in the knowledge base" when no passage supports the answer).
2. FAQ64 regression (over-cautious refusal).
3. Cases where the answer contradicts the reference although retrieval hit (FAQ08, 25, 49, 60...).
4. Reference answers that omit details present in the sources: to review with the business owner.
