# Venom AI Assistant (code version)

Internal assistant for ENGIE door-to-door sales representatives: knowledge-base answers,
sales figures and account diagnosis from the CRM, and hand-over to the back-office.
A tool-calling agent (LangGraph) with read-only tools and code-enforced guards: every quote is
checked against the knowledge base, every figure needs a source, write operations are never executed.
Built with FastAPI, LangGraph, PostgreSQL + pgvector, Mistral or Claude, and a read-only mock CRM.
All CRM data is fictitious (Faker, fixed seed).

Design: [docs/01-architecture.md](docs/01-architecture.md) · agent redesign: [docs/04-agent-redesign.md](docs/04-agent-redesign.md) · evaluation: [docs/03-eval-log.md](docs/03-eval-log.md)

## Run locally

### First time only

```bash
cd ~/venom-assistant-code
python3.11 -m venv .venv && .venv/bin/pip install -e ".[dev,claude]"
cp .env.example .env          # then set MISTRAL_API_KEY, DASHSCOPE_API_KEY (and ANTHROPIC_API_KEY for Claude) yourself
.venv/bin/python -m app.rag.ingest   # build the knowledge base (needs the db container, step 2 below)
```

All models are APIs (no local model): Mistral or Claude for the answers, mistral-embed for the
embeddings, qwen3-rerank (DashScope) for reranking. Changing the embedding model requires running
the ingest again.

### Every time (after a computer restart)

Two terminal windows stay open: one for the mock CRM, one for the assistant.

1. Start Docker Desktop and wait until the whale icon in the menu bar stops moving:

   ```bash
   open -a Docker
   ```

2. Start the database and the mail catcher (data is kept in a Docker volume across restarts):

   ```bash
   cd ~/venom-assistant-code && docker compose up -d db mailpit
   ```

3. Regenerate the mock CRM data. Account diagnosis counts days from today, so run it once a day:

   ```bash
   cd ~/venom-assistant-code && .venv/bin/python -m scripts.seed
   ```

4. Terminal 1, mock CRM (leave it open; ready at `Uvicorn running on http://127.0.0.1:8001`):

   ```bash
   cd ~/venom-assistant-code && .venv/bin/uvicorn mock_crm.main:app --port 8001
   ```

5. Terminal 2 (Cmd+T), assistant (leave it open; ready at `Application startup complete`):

   ```bash
   cd ~/venom-assistant-code && .venv/bin/uvicorn app.api.main:app --port 8000
   ```

   With Claude Haiku as the answer model:

   ```bash
   cd ~/venom-assistant-code && AGENT_PROVIDER=anthropic .venv/bin/uvicorn app.api.main:app --port 8000
   ```

Open http://localhost:8000, pick a test user and ask a question.

- Back-office workbench (hand-over tickets, reply to the seller): http://localhost:8000/bo
- E-mails sent by the assistant (BO notifications, replies to offline sellers): http://localhost:8025 (Mailpit)
- A reply reaches the seller's open chat page at once; with the page closed it goes by e-mail, with a link back to the conversation
- Knowledge capture: tick "Proposer pour la base de connaissances" under a reply, then review it in the workbench tab "Connaissances" (rewrite as a general rule, publish or reject; published entries are searchable at once and survive a full re-ingestion). Operations figures: tab "Indicateurs"
- Regression cases of the published entries: `python -m eval.export_faq_cases`, then `python -m eval.run_eval --csv eval/tests_faq_bo.csv`

- Health check: http://localhost:8000/health should return `{"status":"ok","checks":{"database":"ok","crm":"ok"}}`
- API docs: http://localhost:8000/docs and http://localhost:8001/docs (mock CRM)

### Stop

Press Ctrl+C in both terminals. The database can keep running; to stop it:

```bash
cd ~/venom-assistant-code && docker compose stop db mailpit
```

### Troubleshooting

| Symptom | Fix |
|---|---|
| `Cannot connect to the Docker daemon` at step 2 | Docker Desktop is still starting; wait and retry |
| `Address already in use` at step 4 or 5 | A previous server is still running: `lsof -i :8000` (or `:8001`), then `kill <PID>` |
| `/health`: database error | Redo steps 1 and 2 |
| `/health`: crm error | Terminal 1 was closed; redo step 4 |
| Left panel shows "CRM simulé injoignable" | Same as above |
| Reply "L'assistant est momentanément indisponible" | Read the logs in terminal 2; usually API credit (Mistral, Anthropic or DashScope) or network |
| `EmbeddingMismatch` in the logs | The KB was built with another embedding model: run `python -m app.rag.ingest` again |
| "Session expirée" | Tokens last 15 minutes; pick the user again in the left panel to log in again |
| Workbench shows "CRM simulé injoignable" or 404 at login | The back-office user is new: redo step 3 (seed) |
| BO reply never reaches the seller, ticket notification shows `unknown outbox kind` | An older API process shares the outbox: restart every API process (and the mock CRM, which signs the seller's e-mail into the token) |
| Ticket created but no e-mail in Mailpit | `docker compose up -d mailpit`; the outbox retries by itself (30 s, 60 s, 120 s...) |

## Tests and evaluation

```bash
.venv/bin/pytest -q                                  # unit + integration (needs the db container)
.venv/bin/python -m eval.run_eval --ids-file eval/smoke_ids.txt   # agent, smoke set (20 cases)
.venv/bin/python -m eval.run_eval                    # agent, the 89 regression cases, judge + KB check
.venv/bin/python -m eval.run_eval --csv eval/tests_holdout.csv --labels eval/source_labels_holdout.csv  # 20 held-out cases
.venv/bin/python -m eval.rejudge eval/reports/<run>.csv --votes 1   # score a saved run again
.venv/bin/python -m eval.run_eval --ids DAT01,ACC01,PIE05 --no-judge  # a few cases, rules only
.venv/bin/python -m eval.escalation_eval             # hand-over offers on the 44 hand-over cases
```

## API

`POST /chat` streams one turn as Server-Sent Events (`meta`, `status`, `answer`, `done` or `error`).
The seller is identified by the short-lived JWT in `Authorization: Bearer`; user and role are
read from the token, never from the body. A conversation can only be read or continued by its owner.

Hand-over (P7): when the assistant cannot answer, the seller is dissatisfied, asks for a person, reports a
sensitive case or asks for a CRM operation, the stream ends with an `escalation` event and the conversation
pauses (LangGraph `interrupt`). `POST /chat/escalation {conversation_id, offer_id, confirm}` answers it:
on yes, a ticket and its BO notification are saved in one transaction (outbox), and the background worker
sends the e-mail. A new message instead of an answer drops the offer. The workbench API
(`/bo/api/tickets`) is for the `backoffice` role only.
