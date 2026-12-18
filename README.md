# Venom AI Assistant

Internal AI assistant for the ENGIE door-to-door sales network of Venom. It answers business
questions from the knowledge base, reads the user's sales and account status from the CRM, and hands
over to the back-office what it cannot answer. The back-office reply comes back to the user in the
chat, or by e-mail when the user is offline.

This repository is the code version: a tool-calling agent (LangGraph) with read-only tools and
guards written in code. Every quote is checked against the knowledge base, every figure needs a
source, and no write operation is ever executed on the CRM. It runs against a read-only mock CRM with
fictitious data (Faker, fixed seed).

| | |
|---|---|
| Status | Feature-complete prototype (P1–P9). Delivery into the company CRM in preparation: [docs/05-delivery-plan.md](docs/05-delivery-plan.md) |
| Stack | Python 3.11, FastAPI, LangGraph, PostgreSQL 16 + pgvector, Docker |
| Models (API only) | Answers: Claude Haiku or Mistral · Embeddings: mistral-embed · Reranking: qwen3-rerank (DashScope) |
| Quality | 109 business questions: 88% correct (vs 75% for the earlier intent-routing version), 220 automated tests |

## Contents

- [Architecture](#architecture)
- [Repository layout](#repository-layout)
- [Start the project](#start-the-project)
- [Configuration](#configuration)
- [Tests and evaluation](#tests-and-evaluation)
- [API](#api)
- [Security model](#security-model)
- [Troubleshooting](#troubleshooting)
- [Documentation](#documentation)

## Architecture

```mermaid
flowchart LR
    U[User<br/>chat page] -->|JWT, SSE| API
    BO[Back-office<br/>workbench /bo] --> API
    subgraph Assistant [Assistant, port 8000]
        API[FastAPI] --> G[LangGraph agent]
        G --> T1[search_kb]
        G --> T2[get_my_sales]
        G --> T3[check_my_account]
        API --> W[Outbox worker]
    end
    T1 --> DB[(PostgreSQL + pgvector<br/>KB, conversations, tickets)]
    T2 -->|GET only| CRM[Mock CRM, port 8001]
    T3 -->|GET only| CRM
    G --> LLM[Claude Haiku / Mistral]
    T1 --> EMB[mistral-embed + qwen3-rerank]
    W --> MAIL[Mailpit, port 8025]
    W --> DB
```

**One turn of conversation** runs through this graph:

```text
input_guard → agent (tool loop, parallel tool calls) → escalation_check → output_guard
                                                                  └─► escalation_offer (pause, ask the user)
                                                                        ├─ yes → create_ticket
                                                                        └─ no  → escalation_declined
```

- **input_guard / output_guard**: block write requests, out-of-scope data, commission amounts and
  unsourced figures; customer prices and challenge prizes are allowed.
- **agent**: picks the read-only tools it needs, can call several at once, and answers with
  verbatim quotes and sourced figures.
- **escalation**: when the assistant cannot answer, the user is dissatisfied or asks for a person,
  it offers a hand-over. With the user's consent a ticket is created and the back-office is notified.
- **delivery**: the back-office reply goes to the open chat page at once (SSE `/events`), otherwise
  by e-mail with a link back to the conversation. An outbox table makes every send retryable.
- **knowledge capture**: a back-office reply can be proposed as a knowledge-base entry, reviewed in
  the workbench, and becomes searchable once approved.

Full design (in Chinese): [docs/01-architecture.md](docs/01-architecture.md).

## Repository layout

```text
app/
  api/          FastAPI app: /chat (SSE), /events, back-office API, JWT auth
  agent/        tool definitions and grounding checks for the agent
  nodes/        graph nodes: agent, guards, escalation
  rag/          ingestion, chunking, embeddings, hybrid retrieval, reranking
  tools/        CRM client, account rules, date parsing, formatting
  escalation/   tickets, outbox, e-mail, presence, delivery, knowledge capture
  prompts/      system prompt and ticket-summary prompt
  graph.py      LangGraph wiring
mock_crm/       read-only mock of the company CRM (port 8001)
scripts/seed.py fictitious CRM data (users, teams, sales)
config/         policy.yaml (business rules), kb_validity.yaml (dated documents), pricing.yaml (model prices for eval costs)
web/            chat page (index.html) and back-office workbench (bo.html)
eval/           evaluation runner, judges, KB check, test sets
tests/          unit and integration tests
docs/           architecture, evaluation log, agent redesign, delivery plan
data/           knowledge-base source files (not in git)
```

## Start the project

### Requirements

- macOS with [Docker Desktop](https://www.docker.com/products/docker-desktop/)
- Python 3.11
- API keys: Mistral and DashScope, plus Anthropic to answer with Claude
- The knowledge-base files in `data/` (internal, not in git)

### First time only

```bash
cd ~/venom-assistant-code
python3.11 -m venv .venv
.venv/bin/pip install -e ".[dev,claude]"
cp .env.example .env
```

Open `.env` and fill in `MISTRAL_API_KEY`, `DASHSCOPE_API_KEY` and, for Claude, `ANTHROPIC_API_KEY`.
Then start the database (step 2 below) and build the knowledge base:

```bash
.venv/bin/python -m app.rag.ingest
```

Run the ingestion again whenever a file in `data/` changes or the embedding model changes.

### Every time, for example after a restart

You need two terminal windows that stay open: one for the mock CRM, one for the assistant.

**1. Start Docker Desktop**, then wait until the whale icon in the menu bar stops moving:

```bash
open -a Docker
```

**2. Start the database and the mail catcher.** Data is kept in a Docker volume across restarts.

```bash
cd ~/venom-assistant-code && docker compose up -d db mailpit
```

**3. Refresh the mock CRM data.** Account checks count days from today, so run this once a day.

```bash
cd ~/venom-assistant-code && .venv/bin/python -m scripts.seed
```

**4. Terminal 1: start the mock CRM.** Leave it open. It is ready when it prints
`Uvicorn running on http://127.0.0.1:8001`.

```bash
cd ~/venom-assistant-code && .venv/bin/uvicorn mock_crm.main:app --port 8001
```

**5. Terminal 2 (Cmd+T): start the assistant.** Leave it open. It is ready when it prints
`Application startup complete`.

With Claude Haiku (the delivered configuration):

```bash
cd ~/venom-assistant-code && AGENT_PROVIDER=anthropic .venv/bin/uvicorn app.api.main:app --port 8000
```

Or with Mistral:

```bash
cd ~/venom-assistant-code && .venv/bin/uvicorn app.api.main:app --port 8000
```

**6. Check that everything is up.** This should print `"status":"ok"` with `database` and `crm` both `ok`:

```bash
curl -s http://localhost:8000/health
```

### Use it

| What | Where |
|---|---|
| Chat page: pick a test user in the left panel, then ask a question | http://localhost:8000 |
| Back-office workbench: tickets, replies, knowledge entries, metrics | http://localhost:8000/bo |
| E-mails sent by the assistant (Mailpit) | http://localhost:8025 |
| Assistant API docs | http://localhost:8000/docs |
| Mock CRM API docs | http://localhost:8001/docs |

To try the full hand-over: ask something the knowledge base cannot answer, accept the hand-over,
answer the ticket in the workbench, and watch the reply arrive in the chat. Close the chat page
before replying to receive it by e-mail in Mailpit instead.

### Stop

Press Ctrl+C in both terminals. The database and Mailpit can keep running; to stop them too:

```bash
cd ~/venom-assistant-code && docker compose stop db mailpit
```

## Configuration

All settings are read from `.env` (template: [.env.example](.env.example)). Never commit `.env`.

| Variable | Purpose | Default |
|---|---|---|
| `AGENT_PROVIDER` | Answer model: `anthropic` (Claude Haiku) or `mistral` | `mistral` |
| `ANTHROPIC_API_KEY` | Claude, when `AGENT_PROVIDER=anthropic` | none |
| `MISTRAL_API_KEY` | Embeddings, ticket summaries, Mistral answers | none |
| `MISTRAL_EMBED_MODEL` | Embedding model; changing it requires a new ingestion | `mistral-embed` |
| `RERANKER_PROVIDER` | `dashscope` (qwen3-rerank) or `none` (keep the retrieval order) | `dashscope` |
| `DASHSCOPE_API_KEY`, `DASHSCOPE_RERANK_URL` | DashScope reranker key and endpoint (China or international) | none |
| `DATABASE_URL` | PostgreSQL of the assistant | local Docker container |
| `CRM_BASE_URL`, `CRM_CHATBOT_KEY`, `CRM_JWT_SECRET` | Mock CRM address, service key, JWT signing secret | local mock CRM |
| `ENV` | `dev` enables the test-login routes; must not be `dev` in production | `dev` |
| `JUDGE_PROVIDER`, `JUDGE_MODEL` | Evaluation judge (eval only) | `mistral`, `mistral-large-latest` |

Business rules (access thresholds, blocked terms, customer-price terms) live in
[config/policy.yaml](config/policy.yaml); validity dates of dated documents in
[config/kb_validity.yaml](config/kb_validity.yaml).

## Tests and evaluation

```bash
.venv/bin/pytest -q                                   # unit + integration tests (needs the db container)
.venv/bin/ruff check .                                # lint
```

The evaluation calls the paid APIs; it needs the mock CRM running (step 4).

```bash
.venv/bin/python -m eval.run_eval --ids-file eval/smoke_ids.txt       # smoke set, 20 cases
.venv/bin/python -m eval.run_eval                                      # 89 regression cases, judge + KB check
.venv/bin/python -m eval.run_eval --csv eval/tests_holdout.csv --labels eval/source_labels_holdout.csv  # 20 held-out cases
.venv/bin/python -m eval.run_eval --ids DAT01,ACC01,PIE05 --no-judge   # a few cases, rules only, no judge cost
.venv/bin/python -m eval.rejudge eval/reports/<run>.csv --votes 1      # score a saved run again
.venv/bin/python -m eval.escalation_eval                               # hand-over offers, 44 cases
.venv/bin/python -m eval.export_faq_cases                              # regression cases from approved KB entries
```

Results and the comparison with the earlier version: [docs/03-eval-log.md](docs/03-eval-log.md).

## API

| Method and path | Who | Purpose |
|---|---|---|
| `POST /chat` | user | One turn, streamed as Server-Sent Events: `meta`, `status`, `answer`, `escalation`, `done` or `error` |
| `POST /chat/escalation` | user | Answer a hand-over offer: `{conversation_id, offer_id, confirm}` |
| `GET /events` | user | Live channel: back-office replies arrive here while the page is open |
| `GET /conversations/{id}` | owner | Read a conversation |
| `GET /tickets`, `POST /tickets/{ref}/close`, `/reopen` | user | The user's own tickets |
| `GET /bo/api/tickets`, `GET /bo/api/tickets/{ref}`, `POST /bo/api/tickets/{ref}/reply` | back-office | Ticket queue and replies |
| `GET /bo/api/kb`, `POST /bo/api/kb/{id}/approve`, `/reject`, `/withdraw` | back-office | Knowledge-base candidates |
| `GET /bo/api/metrics` | back-office | Operations figures |
| `GET /health` | anyone | Database and CRM checks |

The user is identified by the short-lived JWT in `Authorization: Bearer`. User id and role are read
from the token, never from the request body, and a conversation can only be read or continued by its
owner.

## Security model

- **Read-only CRM access**: the assistant only sends GET requests to the CRM, with the user's own
  token, so it never sees more than the user may see. A test checks that no other method is used.
- **No customer data**: customer names, contact details and meter ids are never requested.
- **Guards in code, not only in the prompt**: write requests are refused, commission amounts and
  other users' data are blocked, quotes must match the knowledge base word for word, and every figure
  needs a source.
- **Hand-over only with consent**: no ticket is created without the user's yes.
- **API models only**: no model runs locally; providers do not train on the data.
- **Secrets**: API keys live in `.env`, which is git-ignored, as are `data/` and the evaluation outputs.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `Docker Desktop is manually paused` | Click the whale icon in the menu bar and choose Resume, then redo step 2 |
| `Cannot connect to the Docker daemon` | Docker Desktop is still starting: wait and retry step 2 |
| `Address already in use` at step 4 or 5 | An old server is still running: `lsof -i :8000` (or `:8001`), then `kill <PID>` |
| `/health` reports a database error | Redo steps 1 and 2 |
| `/health` reports a CRM error, or the left panel shows "CRM simulé injoignable" | Terminal 1 was closed: redo step 4 |
| Reply "L'assistant est momentanément indisponible" | Read the logs in terminal 2; usually API credit (Mistral, Anthropic or DashScope) or the network |
| `EmbeddingMismatch` in the logs | The knowledge base was built with another embedding model: run `python -m app.rag.ingest` again |
| "Session expirée" | Tokens last 15 minutes: pick the user again in the left panel |
| Workbench shows "CRM simulé injoignable" or a 404 at login | The back-office user is new: redo step 3 |
| Back-office reply never reaches the user, log shows `unknown outbox kind` | An older API process shares the outbox: restart every API process and the mock CRM |
| Ticket created but no e-mail in Mailpit | `docker compose up -d mailpit`; the outbox retries by itself (30 s, 60 s, 120 s...) |

## Documentation

| Document | Content |
|---|---|
| [docs/01-architecture.md](docs/01-architecture.md) | Requirements, architecture and roadmap (Chinese) |
| [docs/04-agent-redesign.md](docs/04-agent-redesign.md) | Move from intent routing to a tool-calling agent (Chinese) |
| [docs/03-eval-log.md](docs/03-eval-log.md) | Evaluation runs and final comparison (English) |
| [docs/05-delivery-plan.md](docs/05-delivery-plan.md) | Plan for the delivery into the company CRM (Chinese) |
