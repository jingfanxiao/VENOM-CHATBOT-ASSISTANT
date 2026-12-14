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

| 2026-12-14 | 101640 | Answerability gate v3 (rerank floor 0.5, structured status, verified quotes) | 20/67 valid* | — | 3/4 valid* | 0.967 / 0.876 | 3.4 s / 7.5 s |

\* Mistral credits ran out at the end of run 101640 (HTTP 402): MT01, MT02, STA01, STA02
and MT03 have no valid answer or judgment. To finish it after a top-up:
`python -m eval.run_eval --ids MT01,MT02,STA01,STA02,MT03`.
On the 67 valid cases: prompt v2 = OK 13 / PARTIEL 5 / KO 49, gate v3 = OK 20 / PARTIEL 4 /
KO 43, no regression; critical 3/4 in both.

Prompt v2 vs baseline: 13 improved, 1 regressed (FAQ64: now says the information is
not covered although it is), 58 unchanged.

Rerun of the 5 cases lost to HTTP 402 (run 114628): STA01 OK, MT02 PARTIEL, MT01 / MT03 / STA02 KO
(STA02 misses the manager / back-office mention required by its rules).

## Routing (P3, `python -m eval.route_eval`, 90 cases, guard + router + policy only)

| Run | Change | Accuracy | Balanced | docs recall | Fallbacks |
|---|---|---|---|---|---|
| rules only | no LLM, router = docs | 81/90 | 33.3% | 72/72 | — |
| router v1 | small model, json_object | 74/90 | 97.5% | 56/72 | 0 |
| router v2 | contrasted intent definitions | 80/90 | 40.6% | 69/70 | **63** (reasoning written into `intent`) |
| router v3 | strict JSON schema + `reason` field, fallbacks counted | 81/90 | 98.6% | 61/70 | 0 |
| router v4 | action needs an operation verb (code); compensation back to amounts / scale | **82/90 (91.1%)** | 93.3% | 63/70 | 0 |

FAQ62 and FAQ63 are labelled `compensation` (validated references: "ask your manager").
Lessons: plain accuracy hides a router that always says docs (72/90 cases); a silent
fallback hid 63 invalid outputs in v2, so fallbacks are now counted; the router's
self-reported confidence was 0.95–1.0 on its errors and cannot be used as a threshold.
Remaining misroutes are mostly docs → acces (FAQ01, 03, 18, 21, 66, COL04), low cost once
the access skill exists (P4); FAQ58 → compensation is the costly one. Run-to-run variation
at temperature 0 is about ±2 cases (ACC02 passed in v3, failed in v4).

## Data and access skills (P4, `python -m eval.run_eval --graph`)

Full graph (guard → router → policy → skills) with the mock CRM reseeded and served
in-process; each case uses the token of its test-set user.

| Run | Cases | OK | Critical | p50 |
|---|---|---|---|---|
| 120657 | DAT01–04, ACC01–02, PIE01/02/04/05, ACT01, 7 out-of-scope | 15/18 | 4/4 | 1.0 s |

All three KO are the judge's `invente` flag on figures that come from the CRM API:
DAT02 (seller names and products of the 3 sales), ACC01 (20 days, last sale 24/11/2026),
ACC02 (70 days, 05/10/2026). The judge only sees the reference answer, not the API
response, so any exact figure the reference does not quote counts as invented. The
replies are kept: the seller needs those figures. Numbers in data and access replies are
template-rendered from the API response (`app/tools/format.py`, `fixed_replies`), so the
grounding check for these skills is structural, not a judge verdict.

## Findings

- **Retrieval is not the bottleneck**: hit@8 = 0.984 on 61 labelled cases.
- **Judge strictness**: the judge only compares with the reference answer. On the first
  baseline, 40 of 62 `invente` flags were details present in the retrieved passages
  (`eval/check_inventions.py`). Official scores keep the company judge so the Dify
  comparison stays fair; the grounding check is a diagnostic metric.
- **Rerank scores do not separate answerable from unanswerable questions**: on run
  175844 the suspected gaps scored 0.84–0.95 (except FAQ62, 0.44), the answerable cases
  a median of 0.91. The reranker measures topical relevance, not whether a passage holds
  the answer. A score threshold is only a floor (0.5).
- **Answerability gate** (`app/rag/grounding.py`): the generator returns
  `answered | partial | unanswerable` with verbatim quotes; quotes are checked in code
  (normalized, split on ellipses) and an answer without a verified quote is refused.
  `unanswerable` is a structured state for the escalation step.
- **The 11 "knowledge gaps" were mostly not gaps.** Reviewed against the references:
  - real gaps, labelled in `eval/unanswerable_ids.txt`: FAQ02 (three suppliers, the KB
    covers ENGIE only), FAQ12 (login URL), FAQ54, FAQ62;
  - KB and reference disagree (the KB gives a grounded procedure the reference does not
    expect): FAQ17, 18, 19, 36. These need the business owner, not a gate;
  - policy, not knowledge: FAQ63 (pay conditions: the reference redirects to the manager
    although the KB documents them). Belongs in `policy_gate`;
  - mislabelled: MT03 (same expected answer as STA01), FAQ30 (now OK).
- **Gate limits**: a verified quote proves the passage exists, not that it answers the
  question. FAQ54 answered from a related passage with a valid quote. Catching this
  needs a support check (quote → claim), at the cost of one more call.
- **False refusals** on the full run: FAQ25 (no verified quote), FAQ64 (model says
  unanswerable; still improved KO → PARTIEL because the refusal points to the back-office).

## Open items

1. Finish run 101640 after the Mistral top-up (the 5 cases above), then commit gate v3.
2. Gate: support check for FAQ54-type answers; false refusals FAQ25, FAQ64.
3. FAQ63-type questions (pay, commissions) → `policy_gate` rule.
4. Cases where the answer contradicts the reference although retrieval hit (FAQ08, 25, 49, 60...).
5. Reference answers that omit details present in the sources: to review with the business owner (with FAQ17, 18, 19, 36).
