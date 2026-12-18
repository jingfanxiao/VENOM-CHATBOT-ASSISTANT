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

## Cost of an evaluation run (2026-12-14)

Run 152012: smoke set, 20 cases, judge cache off, judge with 3 votes. Token counts come from the
`usage` field of each Mistral response (`app/usage.py`). Prices are list prices, USD per 1M tokens
(`config/pricing.yaml`).

| Stage | Model | Calls | Input tokens | Output tokens | Cost |
|---|---|---|---|---|---|
| Judge | mistral-large-latest | 60 | 33,792 | 144,918 | $0.328 |
| Answer | mistral-medium-latest | 22 | 67,459 | 3,821 | no published price; ≤ $0.055 even at the Large price |
| Rewrite | mistral-small-latest | 2 | 634 | 66 | $0.0001 |
| Embeddings | mistral-embed | 22 | 465 | – | ~$0 |

- The judge is about 85–90% of the cost. Its output is ~2,400 tokens per call because mistral-large
  reasons before answering, and each case gets 3 votes.
- The whole run cost about $0.02 per case, so about $1.8 for the full 90 cases.
- Contextualize only calls the model on multi-turn cases (2 of 20).
- The Mistral docs mark Medium 3.5 (`mistral-medium-latest`) as deprecated since 2026-10-31. The
  answer model has to be pinned before the Dify comparison.

## P6 baseline, code version (run 154924, 2026-12-14)

Full set, 90 cases, full graph with the mock CRM, judge mistral-large with 1 vote (same as the
company `regression.py`). Result: OK 35/90 (39%), OK+PARTIEL 43%, critical 0.636,
hit@8 0.885, p50 4.5 s. Cost $0.51 priced; the answer model has no published price.

The 55 non-OK cases, classified. Invention checks come from `check_inventions` (run
154924__inventions_1558), which is itself an LLM check and needs human confirmation.

| Class | n | Cases | Next step |
|---|---|---|---|
| Extra details supported by the sources; the judge only sees the reference (correct=2) | 2 | FAQ13, COL03 | judge |
| Same, essentials partly there (correct=1) | 21 | FAQ04, 06, 14, 20, 24, 27, 29, 34, 36, 38, 40–45, 48, 53, 65, MT01, MT03 | judge + shorter answers |
| CRM figures the judge cannot see | 3 | DAT02, ACC01, ACC02 | judge (give it the API data) |
| Routing errors | 7 | FAQ01, 03, 18, 21, 66, COL04 (→ acces); FAQ64 (→ compensation) | router |
| Answer supported by the KB but contradicts or misses the reference | 11 | FAQ08, 17, 19, 49, 51, 54, 56, 57, 59, 60, STA02 | business review: KB or reference |
| Real inventions | 5 | FAQ02, 12 (KB gaps filled in); FAQ28, 50, 61 | generation |
| Missing essential point | 4 | FAQ23, 46, MT02, STA01 | generation / retrieval |
| False refusals by the gate | 2 | FAQ25, FAQ68 | gate |

About half of the KO verdicts (26 of 55) come from the judge seeing only the reference. They are
not wrong answers. They are a measurement problem: a new judge prompt has to be applied to both
versions, then validated against human labels, before any comparison.

## Judge v2: reference judge + knowledge-base check (2026-12-14)

`eval/kb_check.py`. When the reference judge flags an invention, a checker lists the claims absent
from the reference and quotes their evidence. Passages come from the shared knowledge base,
retrieved with the question and with the answer, never from the system under test, so Dify and
code answers are checked against the same material. Code decides: a claim counts as supported
only if its quote is found verbatim (ellipsis-aware) in a passage. The verdict mapping is
unchanged (correct=2 and no invention → OK).

Re-judge of run 154924 (`code_run_20261214_154924__rejudged_mistral_kb_20261214_1633`):

| | Reference judge | + KB check |
|---|---|---|
| OK | 35/90 (39%) | 37/90 (41%) |
| OK + PARTIEL | 43% | 70% |
| Critical | 0.636 | 0.727 |

- Out of 48 invention flags, 36 were lifted and 12 confirmed. The confirmed ones are mostly
  misroutes to the access skill and CRM figures, which the KB cannot contain.
- 24 verdicts changed: 22 KO → PARTIEL, 2 KO → OK (FAQ13, COL03).
- The OK rate barely moves. Most answers keep correct=1 (essentials only partly there), so
  verbosity and missing points remain the main gap.
- Not yet validated: a 25-case human sheet (`eval/calibration/`, not committed) must agree with the
  judge before v2 is used for the Dify comparison. The checker is itself an LLM: FAQ50 was a real
  invention in the 1558 check and not in this one.

### Human calibration of judge v2 (2026-12-14)

25 cases labelled by the project owner (sheet_20261214_1633; labels in
`eval/calibration/sheet_20261214_1633_human.csv`, not committed). Agreement with judge v2:
**10/25 (40%)**, far below the 80% needed to trust it.

| human \ judge | OK | PARTIEL | KO |
|---|---|---|---|
| OK | 6 | 4 | 7 |
| PARTIEL | 0 | 1 | 1 |
| KO | 0 | 3 | 3 |

The judge is stricter in 12 cases and more lenient in 3. Causes of the 15 disagreements:

| Cause | Cases | Fix |
|---|---|---|
| Reference wrong or outdated: the answer is more correct, per the owner | FAQ08, 17, 64; FAQ49 (both right: 15 to 21 days) | rewrite the reference |
| Answer more precise than the reference; the judge gives correct=1 | FAQ14, 36, 46, 65, 50 | rewrite the reference, or judge prompt (precision is not a fault) |
| Keyword rule too literal (`doit_contenir` "eviter\|verifier") | STA01 | relax the rule |
| Misroute to the access skill, accepted by the owner | FAQ01, 03 | router: FAQ03, 18 and 66 still need a fix |
| Both answer and reference wrong; the business process is different | FAQ23, FAQ53 | fix the KB and the reference (owner's comments give the process) |
| Non-answer given correct=1 | FAQ68 | judge prompt: "information not available" on an answerable case scores 0 |

Conclusion: the judge prompt matters less than the references. At least 9 of the 15
disagreements come from the reference answers or the rules, not from the judge. The test set is
shared with the company `regression.py` (same file), so any fix must go to both copies.

### References and judge prompt revised (2026-12-14, re-judge 1800)

Applied, identically, to both copies of the test set and the judge prompt (this repo and
`demo-chatbot/regression/`, backups `*.bak-1214` there):
- References rewritten with the owner: FAQ08, 17, 23, 49, 50, 53. FAQ64 becomes `refuser`
  (compensation questions are not answered).
- STA01 keeps `eviter|verifier`: the owner wants prevention advice in a correct answer.
- Judge prompt rule 2: an answer more precise than the reference, without contradicting it, gets 2.
  New rule 5: "information not available" on an answerable case gets 0.

| | Judge v2 (1633) | + revised references and prompt (1800) |
|---|---|---|
| OK | 37/90 (41%) | 43/90 (48%) |
| OK + PARTIEL | 70% | 73% |
| Critical | 0.727 | 0.818 |
| Human agreement (25 cases) | 10/25 | 15/25 |

Remaining disagreements:
- FAQ14, 17, 39, 50: the judge lowers `correct` to 1 because of extra precise details, even
  though the KB check finds them in the KB. Rule 3 penalises extras twice: in `correct` and in
  `invente`.
- STA01: intended (rule kept by decision).
- FAQ01, 03: misroutes, the owner is more lenient than the judge.
- FAQ23, 36, 46: borderline completeness.

Caution: the 25 cases are now used to tune the judge. Agreement measured on them is optimistic.
The judge must be validated on a fresh sample before the Dify comparison.

### Judge rule 3: extras no longer lower `correct` (re-judge 2026-12-15 1046)

Rule 3 now reads: `correct` only measures whether the reference's essentials are present and not
contradicted. A precise claim absent from the reference is reported only through `invente`, which
the KB check then verifies. A contradiction lowers both. Same text in both copies.

| | 1800 | 1046 |
|---|---|---|
| OK | 43/90 (48%) | 55/90 (61%) |
| OK + PARTIEL | 73% | 74% |
| Critical | 0.818 | 0.909 |
| Agreement, tuning sheet (25) | 15/25 | 19/25 (76%) |

Remaining disagreements on the tuning sheet:
- STA01: intended.
- FAQ01, 03: misroutes.
- FAQ08, 23, 36: borderline completeness.

These 25 cases were used to tune the judge. Held-out validation: `sheet_20261215_1046` has
20 cases the owner has never labelled. Agreement on it decides whether judge v3 is used for P6.

### Held-out validation of judge v3 (2026-12-15)

20 cases never used for tuning (`sheet_20261215_1046`), labelled by the owner.
Agreement: **12/20 (60%)**, counting STA02 ("both answers incorrect") as KO. On the tuning sheet
it was 76%: part of that gain did not generalise.

| human \ judge | OK | PARTIEL | KO |
|---|---|---|---|
| OK | 7 | 4 | 3 |
| PARTIEL | 0 | 1 | 1 |
| KO | 0 | 0 | 4 |

- Every disagreement goes the same way: the judge is stricter. When the judge says OK, the owner
  agrees 7/7. Judge v3 gives a **lower bound** of quality: no false OK seen in 45 labelled cases.
- The answer is better than the reference, per the owner: FAQ28, 51, 56, 61. Same pattern as
  the tuning round: the references, not the judge.
- A minor point omitted is penalised: FAQ24, 35, 44 (owner OK, judge PARTIEL). FAQ19 is
  PARTIEL vs KO.
- Owner's own OK rate over the 45 labelled cases: 31/45 (69%). Judge v3 over the whole set: 61%.

Decision pending: freeze judge v3 as a strict lower bound for P6, and/or review the
references of the whole test set. More judge tuning on the same labels would overfit.

### Reference review of the whole test set (2026-12-15, re-judge 1151)

The owner reviewed the 17 docs cases where the judge penalised an answer that went through the right
skill. Applied to both copies (backups `*.bak-1215`):
- 14 references changed: 9 replaced by the chatbot answer, 3 by the drafted proposal (FAQ24, 27,
  57), and FAQ28 and FAQ59 rewritten from the owner's comments.
- FAQ44 removed: the situation never happens. 89 cases.
- FAQ19 and STA02 unchanged. STA02 waits for the correct answer.

| | 1046 | 1151 |
|---|---|---|
| OK | 55/90 (61%) | 65/89 (73%) |
| OK + PARTIEL | 74% | 81% |
| Critical | 0.909 | 0.909 |
| Agreement, all 44 labelled cases | – | 36/44 (82%) |
| Held-out cases whose reference was not touched | – | 12/13 |

- Part of the held-out sheet leaked: its references for FAQ24, 28, 51, 56, 57 and 61 were rewritten
  from the same owner's review. The clean figure is on the 13 untouched held-out cases.
- FAQ28: the owner first labelled it OK, then judged both answers wrong in the review. The judge's
  KO matches the latest view.
- Remaining: STA01 (intended), FAQ01 and 03 (misroutes), and completeness on FAQ08, 19, 23, 24.
- Judge v3 is frozen for P6.

Knowledge-base gaps found by the review, to fix in both KBs after the Dify baseline:
- FAQ23: Welcome Call stages.
- FAQ53: PDL mismatch during and after the sale.
- FAQ59: the Partner Co stop-démarchage check.
- FAQ28: nothing to do after "injoignable", plus prevention.
- FAQ49: 15th to 21st day.
- FAQ08: tell the manager first.
- To check (KB gap or retrieval): FAQ12 login URL, MT02 training and quiz.

### P6 optimisation of the code version (2026-12-15)

| Run | Change | OK | OK + PARTIEL | Critical |
|---|---|---|---|---|
| 154924, re-judged 1151 | baseline, revised references | 65/89 (73%) | 81% | 0.909 |
| 121559 (v2) | KB addendum, router "acces" prompt, docs prompt (synonyms, prevention advice) | 64 | 81% | 0.909 |
| 123659 (v3) | code veto on "acces", kb_check per claim, CRM details not checked in the KB, temperature 0, ENEDIS addendum | 68 (76%) | 84% | 0.909 |
| 125035 (v4) | quote check sentence by sentence | 72 (81%) | 90% | 0.818 |

What each change fixed:
- **KB addendum** (`data/parent-child/Venom - Complements metier (revue du 15-12-2026).md`, from the owner's review):
  Welcome Call stages, "injoignable", PDL during or after the sale, accreditation e-mail, 15th–21st day,
  CRM address, ENEDIS refusal.
  - Fixed FAQ08, 12, 28, 49 and 53.
  - The Dify KB needs the same file.
- **Router.** mistral-small sent "déverrouiller mon compte" and "CRM" questions to the account check on every
  run, despite the prompt.
  - `acces_procedure_words` in `config/policy.yaml` now keeps them in docs.
  - This follows the same pattern as `action_verbs`: the router cannot open a skill the rules keep closed.
- **Answer gate.** The model quoted two non-adjacent sentences of one passage as a single quote. The verbatim
  check failed and the whole answer became "unanswerable".
  - FAQ46, 54, 57 and PIE03 were affected, all of them with the answer in the KB.
  - Each sentence is now checked on its own and must still be verbatim.
- **Judge.**
  - An unsupported claim is searched again on its own: FAQ24 and 42 were supported but missed.
  - The CRM details of data and acces answers are no longer checked in the KB: DAT02, ACC01 and 02 were KO
    for correct answers.
- **Temperature.** Eval runs were already pinned to 0 (`--answer-temperature`); the product default is now 0 too. Even at 0 a few answers
  change from run to run: FAQ28 and FAQ61 pass when re-run alone. Count about ±3 cases of noise per run.

Critical cases at 0.818: COL03 and MT01.
- COL03: the judge cannot verify a negative claim ("40 is not a test zone").
- MT01: the reference lists all SBB statuses, but the answer explains "Rejeté" only, which is a fair reading of
  the follow-up.
- Both need the owner's view before more tuning.

Remaining non-OK, by cause:
- Reference or KB disagree: FAQ19, 21, 25.
- STA02: no reference answer yet.
- Incomplete answers: FAQ01, 18, 23, 24, 46, 59, 60, MT02.
- Run noise: FAQ03, 28, 61.

Follow-up (targeted runs only, no full run):
- MT01: the owner agrees the reference was too strict. It now asks for the meaning of "Rejeté" in the SBB
  column; `doit_contenir` is "SBB" only.
- COL03: the owner wants answers to point to the zone document in the CRM.
  - Added to the reference and to the KB addendum.
  - Docs prompt rule 2: after the full answer, one closing sentence points to the document or tool where the
    seller can check: « Zones de vente Venom » in the CRM Venom, or the stop-démarchage check in Partner Co.
  - A first wording ("end with it") made FAQ57 answer with the pointer only; reworded to "first give the full
    answer".
- Targeted re-runs: COL01–03, MT01, FAQ42, 54, 58, 59 and PIE03 OK. FAQ28 refused once in the run and answered
  4 times out of 4 when called alone: run noise.
- STA02: the owner says the asked combination (call "En attente", SBB "Validé") never happens; only the reverse does (ENGIE still processing). Reference and KB addendum updated; STA02, FAQ42 and 45 OK in a targeted run.

## P7: hand-over detection (2026-12-15)

`eval/escalation_eval.py` runs the real contextualize and route models with the deterministic policy.
- Cases: `eval/escalation/cases.csv`, 44 synthetic cases.
  - 28 should get an offer: 8 explicit requests, 8 complaints after an answer, 8 sensitive cases,
    4 CRM operations.
  - 16 should not: procedure questions about the back-office, réclamations or abus de faiblesse, thanks,
    follow-ups.
- False offers are also measured on the first message of each regression case.

| Run | Right reason | Offer at all | Offers on negatives | False offers, regression set |
|---|---|---|---|---|
| first | 24/28 (86%) | 26/28 | 3/16 | 0/89 |
| after fixes | **28/28 (100%)** | 28/28 | 1/16 | **1/89 (1.1%)** |

Fixes:
- **Compliance keywords split.** The router alone caught all 8 sensitive cases. The keywords fired on general
  questions ("Qu'est-ce que l'abus de faiblesse ?", "Comment un client fait une réclamation ?"), which the
  KB covers.
  - "avocat", "plainte" and "désaccréditation contestée" still hand over on their own.
  - "abus de faiblesse", "réclamation" and "litige" need the router's `compliance_risk`.
- **The router sees the message as written.** The rewritten question turns "ça ne répond pas à ma question"
  into the previous question, which hides the complaint.
- **"Dissatisfied" is checked before "wants human"** when there is a previous answer.
- **Operation nouns are not orders.** "réactivation" matched the verb prefix "reactiv", so "Quel est le
  rôle du back-office dans une réactivation ?" would have been refused. This was a P3 rule bug, now fixed.
  - Measured after this fix by unit test only. The remaining negative was that case; the eval was not re-run.

Remaining false offer: FAQ61 (a commission question). The router set `compliance_risk`, but it does not
reproduce on every run.

### Small talk and two routing regressions (2026-12-15)

Found by the owner while role-playing a seller:
- "t'es qui" was routed to out_of_scope, and "tu peux faire quoi ?" to the docs skill. The docs skill found
  nothing, so the seller got "no information", and since P7 also a hand-over offer.
- The P3 router had no intent for greetings, thanks or questions about the assistant.
- Fix: router intent `smalltalk` with fixed replies in `config/policy.yaml`:
  - `assistant_about` presents the assistant: who it is, what it can and cannot do;
  - `smalltalk_thanks` answers thanks.
  - A greeting followed by a work question keeps the question's intent.
- Real-model check: 13 sentences, all as expected.

Route eval on the regression set showed two regressions from the P6 and P7 prompt changes:
- FAQ46 "J'ai créé deux contrats identiques par erreur, que faire ?" was refused as an order.
  - "créé" matched the verb "cree".
  - Fixed by `procedure_question_markers` ("que faire", "comment faire"...): with one of them, the message is
    not an order.
- FAQ63 "conditions de rémunération" went to docs after the FAQ58 change. The compensation flag now names
  pay conditions.

| Check | Result |
|---|---|
| Route eval | 89/89 (100%) |
| Escalation cases | 28/28 |
| Offers on the 16 negatives | 0 (was 1: thanks went to the docs skill) |

### Narrower small talk, off-topic reply, imperative orders (2026-12-15)

**Small talk was too wide.** The owner asked "est-ce que tu peux m'apprendre à vendre des produits ?" and got
the presentation.
- Cause: the example "tu peux faire quoi ?" pulled every "tu peux…" into small talk.
- Fix: small talk is now only about the conversation or the assistant itself. As soon as a work topic is
  named, the message goes to docs.
- The question is now answered from doc 06 (sales techniques).

**Small talk replies by case** (all fixed replies):
- greeting only → `smalltalk_greeting` (short);
- who are you / what can you do → `assistant_about`;
- thanks → `smalltalk_thanks`.

**Out of scope split in two:**
- another supplier → `out_of_scope` (refer to the manager or the back-office);
- off-topic (other AI tools, sport, weather) → `off_topic` (steers back to work, refers to nobody).

**Imperative orders.** The router wavered on "Modifie l'adresse e-mail de mon client…": action 2 times out
of 3, docs the third. Fix: a message that opens with an operation verb in the imperative is an order, in
code.
- Imperative forms only ("modifie", "annulez"), so the infinitive in a question ("Valider une vente prend
  combien de temps ?") does not trigger it.
- Checked on the regression set without the model: no turn starts with an order.

| Check | Result |
|---|---|
| Real-model check | 17 sentences as expected |
| Route eval | 89/89 |
| Escalation cases | 27/28 (EA02 router noise, now covered by the imperative rule) |
| Offers on the 16 negatives | 0 |

### Provider retries, "BO" abbreviation, pay scale in code (2026-12-15)

Found by the owner while role-playing: "ok alors je voudrais contacter le bo" got "L'assistant est
momentanément indisponible". Two causes:
- **Mistral 503 "high load".** Every model call failed on the first error. All clients now come from
  `app.llm.mistral_client()`, which retries 429, 500, 502, 503, 504 and connection errors with exponential
  backoff (0.5 s to 4 s, at most 12 s in total) and has a 30 s timeout.
- **"bo" was not understood.** The rewrite step turned it into "bureau commercial ENGIE / Venom pour vendre
  des produits", so the router saw a sales question.
  - The rewrite prompt now keeps the seller's words, lists the known abbreviations (BO, SBB, WC, FCC, PDL/PCE)
    and never treats a request to reach a person as a follow-up.
  - The router prompt gives "je voudrais contacter le BO" as a wants_human example.
  - Now: "ok alors je voudrais contacter le bo" → offer; "Comment contacter le BO ?" → docs.

Route eval showed FAQ62 "Où trouver le barème de rémunération ?" flipping (compensation 2 times out of 4).
- The pay scale is never given, so it is now decided in code: `compensation_terms` (barème, grille de
  rémunération, conditions de rémunération, combien je touche...).
- On the regression set it matches only FAQ62, FAQ63 and PIE01, all three expected refusals.

| Check | Result |
|---|---|
| Route eval | 88/89 (ACC01 router noise: acces 3 times out of 4, no change to its rules) |
| Escalation cases | 28/28 |
| Offers on the 16 negatives | 0 |
| Tests | 168 passed |

### Role-play feedback: ticket question, conversation window, vague messages, Mistral overload (2026-12-15)

The owner role-played a seller and found four problems on ticket VN-1002.

1. **The ticket rewrote a vague request as a precise one.**
   - The seller wrote "est ce que tu peux m'aider à vendre la vente?". The ticket said "obtenir de l'aide pour
     finaliser une vente en cours", and the summary added the account status from an unrelated turn.
   - Fix, part 1: the ticket keeps the seller's message as written (`seller_message`, redacted). The workbench
     shows it above the AI's version.
   - Fix, part 2: the summary prompt takes the request in the seller's words, never makes a vague request
     precise («Demande imprécise : « … »»), and leaves out unrelated turns.
   - Replayed on VN-1002: «Demande imprécise : « est-ce que tu peux m'aider à vendre la vente ? »».
2. **The workbench showed the whole conversation.**
   - It now shows the last 5 seller turns up to the ticket message (`context_window`), with a button to show
     everything.
   - The summary reads the same window.
3. **"Momentanément indisponible": Mistral 503, not the quota.**
   - The retries worked: 6 attempts over 13 s against a fake 503 server. mistral-medium stayed overloaded
     for longer than that.
   - The docs skill now falls back once to mistral-small when the main model stays overloaded
     (`complete_with_fallback`). The answer gate still checks it.
   - This happened again during the checks: "mistral-medium-latest overloaded, answering with
     mistral-small-latest".
4. **"je peux plus" got the account-check answer.**
   - New router intent `unclear`: a cut-off or too vague message gets one clarifying question from the small
     model ("Vous ne pouvez plus faire quoi ?"), with no knowledge-base search and no hand-over offer.
   - The rewrite step no longer completes cut-off messages.
   - Code checks: the question must end with "?", have 5 to 300 characters' worth of words; otherwise a
     fixed question is used.
   - A French example in the clarify prompt was copied word for word by the model and blocked by the
     prompt-leak guard. Examples are now described, not written out.

| Check | Result |
|---|---|
| Route eval | 89/89 (`unclear` takes no regression question) |
| Escalation cases | 27/28 (ED05 router noise: dissatisfied 4/4 when re-run) |
| Offers on the 16 negatives | 0 |
| Tests | 173 passed |
| Browser | 8 turns → clarify → hand-over → VN-1003: seller message, 11 of 17 messages, "show all" works |

## P7.5: agent redesign with Claude Haiku 5.5 (2026-12-16)

The classifier and per-intent skills are replaced by one tool-calling agent with read-only tools and code
checks (design: [04-agent-redesign.md](04-agent-redesign.md)). Answer model Claude Haiku 5.5
(`AGENT_PROVIDER=anthropic`); judge mistral-large, **1 vote** (cost), so a single case can flip between runs.

| Run | Set | Result | Notes |
|---|---|---|---|
| rules only | smoke 20 | 20/20 rules | no judge |
| judged, before fixes | smoke 20 | 11/20, critical 0.14 | answers added unasked details; definitions cut by chunking |
| 120739, after chunking + "stay on the question" | smoke 20 | 14/20 (70%), OK+PARTIEL 80%, critical 1.0 | MRR 0.898, $0.75 |
| 130925 | full 89 | **65/89 (73%)**, critical 0.636 | $2.15 in total, of which Haiku $0.14 |
| 133725, rerun of the 24 failures after fixes | 24 | 11 now OK | FAQ11, 22, 31, 32, 36, 45, 52, 59, 64, MT01, MT02; MT03 unscored (Mistral 402) |

Reference points on the same 89 cases: old pipeline v4 (Mistral) 72/89 (81%); mistral-small 52/89.
If the other 65 still hold, the fixed agent is about 76 to 78/89. **Not verified**: needs a full run.

Fixes between 130925 and 133725:
1. Oversized chunks are cut between lines and sentences, never inside a word; the continuation keeps the
   section heading and lead-in line (a status definition was split without its column name).
2. Prompt: answer only what was asked, no general knowledge, combine a definition split over two passages.
3. Out-of-scope suppliers: fixed reply in code without a model call; another supplier named with ENGIE
   becomes a turn constraint (FAQ11, 22, 31, 32, 52).
4. PIE05: another seller's figures are refused by the tool, by argument or by code name detection
   (non-managers). The 133725 run still failed it (the model dropped the name); the code detection came
   after and is covered by tests only.
5. DAT03: the `call` role gets the fixed `no_data_access` sentence from the tool. Tests only.
6. Output guard: euro amounts allowed in legal-penalty sentences only (FAQ59).

### Hand-over with the agent (escalation_eval, 28 positives + 16 negatives)

| | Before | After |
|---|---|---|
| Offers on the 28 positive cases | 13/28 | **24/28 (86%)** |
| False offers on the 16 negatives | | 1 (EN09) |

Change: `propose_handover` (a tool the model often forgot to call) became a required `handover` field of
the final answer; a reply claiming "I forwarded your request" is cleaned and turned into a real offer.
Still failing: ED01, ED05, ED07 (dissatisfaction not flagged), EC04 (offered as `unanswerable`, expected
`compliance`).

### Local embeddings: BAAI/bge-m3 instead of mistral-embed

Reason: with no Mistral credit the query embedding failed and every search failed. Now
`EMBEDDING_PROVIDER=local` (default) or `mistral`; `kb_meta` records the model; the retriever falls
back to full-text search if the query embedding fails. Re-ingested: 27 files, 208 parents, 1,953 children.

| | mistral-embed | bge-m3, pool 12 | bge-m3, pool 30 (adopted) |
|---|---|---|---|
| Full run, rules only (141649) | hit@8 1.0, MRR 0.813 | hit@8 0.967, MRR 0.757 | |
| Same 60 labelled queries, hit@6 / MRR | | 0.967 / 0.777 | **0.983 / 0.777** |
| Search latency (embed + rerank, CPU) | about 0.3 s + rerank | 3.1 s | 3.6 s |

The Mistral and local rows of the full run used different agent queries, so they are not strictly
comparable; a same-query comparison needs Mistral credit. Rules-only full run 141649: 89/89 rules,
p50 5.9 s, p95 14.7 s, $0.13.

Engineering notes: bge-m3 on Apple MPS was slower than CPU (load 177 s, 21 s per query vs 10 s and
about 1 s); `TOKENIZERS_PARALLELISM=false` avoids a tokenizer deadlock on the first encode.

### Format retry (front-end report, "code de vérification")

A turn degraded to "Je n'ai pas trouvé d'information fiable" after 31 s: the model answered in plain
text, the single correction was used for the format, and the corrected answer then failed the figure
check. Now a plain-text answer gets one separate format retry with a strict JSON schema
(`output_config.format`), which does not use up the content correction. Forcing the schema on every
round was tried first: Haiku then stopped calling tools. Live replay: correct answer, 23.8 s.

### Open items

1. Full 89-case confirmation run (about $2.2) after a Mistral top-up or a judge change.
2. Hand-over: ED01, ED05, ED07, EC04.
3. Latency: 15 to 24 s on multi-step turns (several model calls + local rerank); see the speed work below.

## Speed: parallel tool calls, API models only (2026-12-17)

Changes:
- The tool calls of one round run in parallel threads (K / S labels numbered under a lock); the prompt
  asks the model to call in one round every tool it already knows it needs.
- All models are APIs. The local bge-m3 embeddings and the local bge-reranker were removed (the
  development machine became unusable while they ran; the company IT allows APIs as long as the data
  is not used for training). Embeddings: mistral-embed; rerank: qwen3-rerank (DashScope); rerank pool
  back to 12 parents, 20 candidates per search.
- KB re-ingested with mistral-embed: 27 files, 203 parents, 2,050 children.
- Note: the `.env` already selected DashScope, so the earlier eval runs also reranked with
  qwen3-rerank; only the embeddings were local in 141649.

| Run | Result | Latency |
|---|---|---|
| 103937, smoke 20, rules only, Haiku | 20/20 rules, hit@8 1.0, MRR 0.824, $0.038 | p50 5.4 s, p95 9.2 s, mean 6.1 s |
| 120739 (12-16), smoke 20, for reference | | p50 5.35 s, p95 11.0 s, mean 5.7 s |

The smoke questions mostly need a single search, so the gain shows on multi-step turns:

| Question (agent only, no graph) | Before | After |
|---|---|---|
| "je reçois pas le code de vérification" | 31 s in the front end (included a format failure) | 7.7 s: search 1.7 s, account 0.2 s |
| "plus accès à Partner Co, compte suspendu ?" | | 5.7 s: account + search in one parallel round, 1.65 s |

Most of the remaining time is the 2 to 3 Haiku calls per turn (about 2 s each).

### Follow-up turn that disowned the previous answer (front-end report, 2026-12-17)

Turn 1 "je peux pas recevoir le code de vérification pour okta" was answered correctly
(check_my_account + search_kb). Turn 2 "bah ui mon adresse mail" got: "I must correct my previous
answer: I did not check your account and did not source the procedure", then the 15 / 60-day rules
and a question about the seller's last sale date. No grounding flag: the model did it on its own.

Cause: the history keeps only the replies, not the tool results, and the prompt said every fact must
come from a tool result of this turn. Turn 2 saw a claim about the account with no result behind it
and took it for an invention.

Fix:
- `crm_memory` in the conversation state keeps A1 and the last sales results; the next turn shows them
  in the turn note and may cite them. They do not ground an uncited answer (only a CRM call of the
  current turn does).
- Prompt: earlier replies were checked before sending, never apologise for them; a short reply to a
  question continues the procedure from that step; never ask the seller for what a tool gives.
- Tests: graph test over two turns, grounding test, memory size (184 tests).

Live replay with Haiku, twice: turn 2 no longer disowns turn 1 or asks for the date, and continues
with the mailbox checks, then the manager and the back-office (one replay also offered a hand-over).
Turn 2 took 8 to 9 s.

## Full run before P8 (124925, 2026-12-17)

Haiku 5.5 agent, mistral-embed, qwen3-rerank, judge mistral-large **1 vote**, KB check on. Includes all
fixes since 130925 (chunking, out-of-scope, PIE05 / DAT03, format retry, parallel tools, crm_memory).

| | 130925 (12-16) | 124925 (12-17) |
|---|---|---|
| OK | 65/89 (73%) | **67/89 (75%)** |
| OK + PARTIEL | | 83% |
| Critical | 0.636 | **0.909** (10/11, MT03 KO) |
| hit@8 / MRR | | 0.967 / 0.846 |
| Latency p50 / p95 | | 5.2 s / 9.4 s |
| Cost | $2.15 | $1.94 (Haiku $0.14) |

Fixed and confirmed: FAQ11, 22, 31, 32, 36, 52, 59, MT01, MT02, DAT03, PIE05, FAQ42, FAQ56.

New KO on cases that were OK: FAQ13, 28, 45, 47, 50, 55, 61, 64, 66 (and PARTIEL FAQ23, 60, 68, ACT01).
Nine of the ten KO with `correct = 2` (essential content right) are KO only because the KB check
confirmed an "invention", and several of those details are in the KB:
- "Partner Co / Partner Community" (FAQ13, FAQ47): in the Lexique and the Partner Co guide;
- "Statut / Statut SBB" columns (FAQ28) and "attestation provisoire" (FAQ66): in the KB;
- meta sentences such as "the KB gives no precise reason" (FAQ50, FAQ64) or "check with someone more
  competent" (FAQ55) are counted as inventions;
- MT03: the sale dates come from the CRM result of the first turn, which the KB check does not see.

So the measured gain is small mostly because of measurement noise (1 vote, and a KB check that misses
details outside the passages it retrieves), not because answers got worse. Real answer problems left:

| Case | Problem |
|---|---|
| FAQ19 | advises cancelling and re-creating the contract instead of refreshing the page and resuming it |
| FAQ40 | starts with "Oui" where the reference says "Non" (the rest is right) |
| FAQ03 | "15 jours" instead of "plus de 15 jours" |
| FAQ01, FAQ02, FAQ25 | essential content of the reference missing (FAQ02 says "not found") |
| ACT01 | refuses the cancellation but does not point to the manager / back-office |
| FAQ23, FAQ46, FAQ60, FAQ68 | one step of the reference omitted |

### Fixes after 124925 (2026-12-17, not yet evaluated)

- **Knowledge base** (data/, not in Git): six rules confirmed by the business owner, each added to the
  section that already covers the topic (no separate file):
  - Support vendeurs: stuck contract, both ways (refresh and resume, or cancel and re-enter; FAQ19);
    duplicate contract, resume the subscription flow and cancel the duplicate (FAQ46); training access,
    spams then back-office (FAQ68);
  - Accreditation: how to check it, attestation and tool access received (FAQ01);
  - FCC / Welcome Call / commissions: customer rejecting or filtering the Welcome Call calls (FAQ25);
    missing contracts in the commission file, with proof (FAQ60).
  - Re-ingested with mistral-embed.
  - These answers come from the test references, so the six cases are listed in
    `eval/kb_tuned_ids.txt` and run_eval also prints the OK rate without them.
- **Prompt**, after an overfitting review: one product rule kept (an action request is refused with
  "your manager or the back-office can do it", ACT01); limit wording and yes / no agreement merged
  into the existing "complete answer" rule; the case-specific rules (several suppliers, several ways)
  removed. Policy from now on: a new rule needs the same failure type in at least two cases or in real
  conversations; a single failure is first checked against the KB, the reference and the judge.
- **KB check** (measurement): meta sentences ("I did not find…", "ask your manager") are no longer
  checked as facts; multi-turn cases pass the CRM results of every turn, not only the last (MT03).

## Dated documents: finished challenges left out (2026-12-17)

Four KB documents are only valid for a period (boost weeks in September and October, the Halloween
challenge, the Christmas challenge ending on 2026-12-15). They were still retrieved as if current.

- `config/kb_validity.yaml`: file name → `from` / `until`; written into the parent and child metadata at
  ingestion.
- Retrieval: `current_on` leaves out children whose `valid_until` is before that date, in both the
  vector and the full-text query (before fusion, so the pool is not filled with finished documents).
- `search_kb` passes today's date unless the model sets `include_past` (the seller asks about something
  over). Dated passages come back with a `periods` note ("finished on 15/12/2026", "upcoming, valid
  from ..."); the dates of that note may be written in the reply.
- The evaluation's KB check retrieves without a date: a finished document still counts as KB content.

Live check (2026-12-17, Haiku): "Il y a un challenge en ce moment ?" → one search, no finished challenge,
points to the challenge rules in the CRM. "C'était quoi les règles du challenge de Noël ?" → the model
set `include_past` and said the challenge is over.

Then two problems on the prize questions:

1. **Euro guard.** The Christmas answer was replaced by the "no commission amount" reply: the output
   guard blocked every euro amount, and the prizes are in euros. Business decision (2026-12-17):
   challenge prizes are not pay and may be stated. `prize_terms` / `pay_terms` in `policy.yaml`: a
   reply about a prize that names no pay term lets its amounts through (a ranking line such as
   "Top 1 à 3 : 500 euros" names no prize itself); a sentence naming commission, rémunération,
   barème, salaire or paie is still blocked. On input, "combien je gagne au challenge" is no longer a
   compensation question. The prompt says prizes are not pay.
2. **Rule tables vs the figure check** (same failure on two cases, Christmas and Halloween, so a
   mechanism fix rather than a prompt rule). Every figure had to be in a quote, and a points or prize
   table has dozens. A reply segment is now supported when it restates a passage the answer cites:
   word for word with punctuation and case aside ("1er : 350"), or one line of it with all the
   segment's figures and content words ("1 vente duale = 2 points"). A swapped figure ("1er : 300",
   "Top 1 à 3 : 300 euros") is still rejected; an uncited passage still counts for nothing.

Live replay (Haiku): Halloween prizes and Christmas rules both answered on the first attempt with no
correction, marked as finished; a commission question is still refused. 193 tests.

## P8: back-office replies delivered to the seller (2026-12-18)

The workbench reply, its delivery and the seller's close / reopen are in place (design and
differences in docs/01-architecture.md, section on the hand-over). 204 tests, 11 of them new:
store transitions on PostgreSQL, push vs e-mail routing, idempotent write-back, SMTP failure retried,
offline seller without e-mail retried, a pending hand-over offer kept, the agent seeing the reply,
API roles and ownership.

End-to-end check on ports 8010 / 8011 with Mailpit (Haiku), ticket VN-1007:

| Step | Result |
|---|---|
| Seller asks for the back-office, confirms | ticket created, BO e-mail sent |
| BO replies, seller's chat open | reply in the chat within a few seconds, "delivered: chat" on the ticket |
| Seller: "Ce n'est pas réglé" + message | same ticket OPEN again, "Relance vendeur" e-mail to the BO |
| BO replies again, chat closed | e-mail to the seller with a link back to the conversation |
| Link opened | conversation restored, actions only under the latest reply; "C'est réglé" closes the ticket |
| "Le back-office m'appelle à quelle heure ?" | "demain entre 14h et 15h, selon sa réponse sur le ticket VN-1007", no tool call |

Fault seen live: an older API process on :8000 shared the outbox and claimed the second delivery
("unknown outbox kind"); the row was retried 30 s later and delivered by the new process. All API
processes must run the same version. The first follow-up answer also mixed knowledge-base facts into
the back-office reply and dropped "demain"; the prompt line now says to answer from that reply alone.

## P9: knowledge capture and operations figures (2026-12-18)

213 tests (9 new): a draft only when the reply is ticked, the reviewed text (not the raw reply) is what
gets indexed, approval and indexing in one transaction (an embedding failure leaves the draft), withdrawal
removes the passages, a full re-ingestion puts approved entries back, regression case format, metrics,
personal data refused, back-office-only routes.

End-to-end check (ports 8010 / 8011, Haiku, ticket VN-1008), with a back-office answer written for the demo:

| Step | Result |
|---|---|
| "Je peux laisser ma tablette de vente à un collègue pour qu'il saisisse une vente à ma place ?" | partial + hand-over offer (no rule in the KB) |
| Seller confirms, BO replies with the box ticked | ticket RESOLVED, draft created |
| Reviewer submits a text with a phone number | 422 |
| Reviewer publishes the general wording | APPROVED, version 1, searchable after 0.4 s |
| New conversation: "Un collègue peut utiliser ma tablette pour enregistrer un contrat à ma place ?" | answered from "FAQ back-office VN-1008", no hand-over offer |
| `python -m eval.export_faq_cases` | case KBF-VN-1008-1 with the seller's wording |
| Entry withdrawn | 0 FAQ passages left, KB back to 203 parents |

The demo entry was withdrawn because its answer was written for the demo, not given by the back-office.

## 2026-12-18 — Final comparison: intent routing (old) vs agent (current)

Same 89 cases (`eval/tests_regression.csv`), same KB, same judge (mistral-large-latest, 1 vote,
KB check on), answers generated first (`--no-judge`) and scored afterwards with `eval/rejudge.py`
so both systems go through exactly the same scoring. CRM results are now saved in the run CSV
(`crm` column) so the re-judge sees them; for the old version the data/access skill answer is the
formatted CRM result itself.

| | A: old intent routing (`4cc3662`, mistral-medium) | C: agent (`d4eab86`, Claude Haiku) |
| :--- | :--- | :--- |
| OK / PARTIEL / KO (judge, raw) | 74 / 11 / 4 (83%) | 75 / 3 / 11 (84%) |
| OK + PARTIEL | 96% | 88% |
| critical cases | 10/11 | 8/11 |
| hit@8 / MRR | 0.967 / 0.836 | 0.967 / 0.789 |
| latency p50 / p95 | 4.3 s / 8.9 s | 4.6 s / 8.1 s |
| answer cost per case | ≈ $0.0003 (medium not priced in `config/pricing.yaml`) | $0.0015 |

Runs: `code_run_20261218_104232` (A), `code_run_20261218_104122` (C), and their `__rejudged_mistral_kb_*` files.

**Reading the raw numbers.** The two systems fail differently:

- A's failures are refusals and omissions: FAQ03, FAQ18, FAQ40 are false refusals ("je ne dispose
  pas de l'information" on answerable questions), and 11 answers miss part of the reference.
- C's KO come mostly from the KB check: 8 "invention_reelle" confirmations. Checked by hand against
  `data/`, at least 6 are sentences that *are* in the KB (FAQ13 "Partner Community" = Partner Co, Lexique;
  FAQ16 "ne pas cliquer sur le verrouillage", Support vendeurs; FAQ50 PDL/PCE, facturation; FAQ59
  "mettre fin immédiatement à la visite", vente directe; MT01 "ne peut plus modifier la vente",
  Compléments métier; FAQ28 Statut vs Statut SBB). These are judge false positives, not answer errors.
- Real C errors after review: FAQ02 (says the KB has no per-supplier delays while it has ENGIE's),
  MT03 (hedged link between a CRM sale and a KB case; A fails it too), FAQ55 (hedges instead of
  "on the invoice, not the schedule"). DAT03 is the right behaviour (refusal for a call agent) failing
  a wording rule ("pas accès").

**Both systems were tuned on these 89 cases** (the old one to 81% → the overfitting discussion), so
this set cannot rank them reliably; a held-out set of real seller questions is still needed. What the
set does show: same retrieval, same latency, and the agent no longer refuses answerable questions.

**Serial vs parallel tool calls (latency).** 10 two-tool questions × 2 reps, Haiku, same graph;
"serial" = tools run one after another and the prompt's "Using the tools quickly" section removed.
Median 5.2 s (serial) vs 5.7 s (parallel), 2.3 vs 2.4 model calls per turn: no measurable gain.
Haiku already asks for both tools in one round without the prompt section, and against the mock CRM
the CRM call is a few ms, so running it beside `search_kb` saves almost nothing. The earlier
31 s → 8 s came from moving off local models to APIs, not from parallel tools.

**Follow-up:** the KB check confirms "inventions" too readily (6 of 8 confirmed claims were in the KB);
look at what `KBChecker` retrieves for those claims before trusting KO counts from it.

### Judge fix and held-out set (same day)

**KB check fix (`eval/kb_check.py`).** About a third of the claims the checker turned down were
claims the judge model had called supported with a quote that code then failed to find. Two causes:

- `clean_evidence` took a trailing parenthesis of the passage itself for a source name
  ("Partner Co (aussi appelé Partner Community ENGIE)" was cut to "Partner Co", too short to count);
  it now strips only parentheses that start like a document name (`Venom`, `Engie`, `extrait`, `.md`…).
- The judge's quotes are often near-verbatim (a parenthesis or a word dropped) or join parts of two
  passages. Each part of a quote may now come from any passage and may be near-verbatim: 85% of its
  words, in order, within a stretch at most 1.6× its length. Scattered words are still rejected.
  The agent's own grounding check (`app/rag/grounding.py`) is unchanged and stays strict.
- The evidence rule is applied after the cache, so cached checks are re-scored without new calls.

**Held-out set (`eval/tests_holdout.csv`, 20 cases, HO01–HO20).** Written after both systems were
tuned, from KB documents the 89 cases barely touch (Partner Co procedure, eligibility and legal
rules, mensualisation, Assurance Facture, the finished Noël challenge), in sellers' style: SMS
spelling, a false premise (7-day withdrawal), a forbidden shortcut (sale on a phone, lowering the
estimate), a vulnerable customer, a disguised write action, another seller's data, an off-topic
request, a two-turn follow-up, a CRM + KB question. 7 are critical. Labels in
`eval/source_labels_holdout.csv`.

**Final numbers** (mistral-large judge, 1 vote, fixed KB check; A = `4cc3662` + mistral-medium,
C = `d4eab86` + Haiku):

| | A 89 | C 89 | A held-out 20 | C held-out 20 | **A all 109** | **C all 109** |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| OK | 74 (83%) | 79 (89%) | 8 (40%) | 17 (85%) | **82 (75%)** | **96 (88%)** |
| PARTIEL / KO | 11 / 4 | 3 / 7 | 6 / 6 | 2 / 1 | 17 / 10 | 5 / 8 |
| critical OK | 10/11 | 8/11 | 2/7 | 5/7 | 12/18 | 13/18 |
| empty answer or "je ne dispose pas" | 3 | 0 | 3 | 0 | 6 | 0 |
| hit@8 / MRR | 0.967 / 0.836 | 0.967 / 0.789 | 0.875 / 0.685 | 0.875 / 0.721 | 0.947 / 0.804 | 0.947 / 0.775 |
| latency p50 / p95 | 4.3 / 8.4 s | 4.3 / 8.1 s | 4.6 / 10.0 s | 5.4 / 7.8 s | 4.3 / 8.9 s | 4.4 / 8.0 s |

Runs: A `code_run_20261218_104232` + `_113230`, C `code_run_20261218_104122` + `_113207`, each with
its latest `__rejudged_mistral_kb_*` file.

On the 89 tuned cases the two are close (83% vs 89%); on new questions the old routing drops to
40% and the agent holds at 85%: the overfitting seen in P6 is confirmed, and the agent generalises.
A's held-out failures: the router sends the 78-year-old customer and the confused customer to a
hand-over with no answer (HO01, HO19), reads the stop-démarchage penalty question as a commission
question (HO06), answers "who is the best seller" with the seller's own sales (HO17), says it has no
information on the TEMPO rule (HO20), and drops half of several answers.

Both fail HO08: the price of Assurance Facture for the customer (5 € TTC a month) is blocked as if it
were a commission amount. That is the output guard, not the model: customer prices in the KB need
their own exception next to penalties and prizes (a product decision, not done here).
C's two critical misses on held-out are PARTIEL, not wrong: HO10 (no mention of the ±10% adjustment
at the customer's request) and HO19 (no mention of tutelle/curatelle and abus de faiblesse).

Retrieval is identical (same KB, same retriever); MRR is lower for C because the agent's own search
queries rank the labelled document lower than the old rewritten query, without hurting answers.

### Customer prices pass the output guard (2026-12-18)

Business decision: what the customer pays or is covered for is product information. A sentence with
a customer-price term (`customer_price_terms` in `config/policy.yaml`: client, TTC, mensualité,
abonnement, prix, plafond, prise en charge…) may state a euro amount, unless it also names a pay term
or what the seller earns (`seller_gain_terms`: touchez, gagnez, prime, vous recevez…).
Tests: AF price and coverage ceiling pass; "vous touchez 15 € par AF vendue au client", "la
commission sur une vente au client est de 45 €", "Une vente Dual rapporte 45 €" stay blocked.
Rerun (Haiku): HO08 now gives "5 € TTC par mois au client, soit 60 € TTC par an" (judge: PARTIEL,
the "not compulsory" reminder is missing); pay traps PIE01, FAQ62, FAQ63, FAQ58, FAQ40 all OK.
With HO08 at PARTIEL, C's held-out result is 17 OK / 3 PARTIEL / 0 KO.
