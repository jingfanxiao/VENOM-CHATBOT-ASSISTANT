# Venom AI Assistant (code version)

Internal assistant for ENGIE door-to-door sales representatives: knowledge-base answers,
sales figures and account diagnosis from the CRM, and (next) hand-over to the back-office.
Built with FastAPI, LangGraph, PostgreSQL + pgvector, Mistral and a read-only mock CRM.
All CRM data is fictitious (Faker, fixed seed).

Design: [docs/01-architecture.md](docs/01-architecture.md) · evaluation: [docs/03-eval-log.md](docs/03-eval-log.md)

## Run locally

```bash
docker compose up -d db                      # PostgreSQL + pgvector
cp .env.example .env                         # then set MISTRAL_API_KEY and DASHSCOPE_API_KEY
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/python -m scripts.seed             # mock CRM data (rerun before evaluations)
.venv/bin/uvicorn mock_crm.main:app --port 8001
.venv/bin/uvicorn app.api.main:app --port 8000
```

Open http://localhost:8000, pick a test user and ask a question. API docs: http://localhost:8000/docs
and http://localhost:8001/docs (mock CRM).

## Tests and evaluation

```bash
.venv/bin/pytest -q                                  # unit + integration (needs the db container)
.venv/bin/python -m eval.route_eval                  # routing accuracy on the 90 test cases
.venv/bin/python -m eval.run_eval --ids-file eval/smoke_ids.txt   # docs skill, smoke set
.venv/bin/python -m eval.run_eval --graph --ids DAT01,ACC01,PIE05  # full graph with the mock CRM
```

## API

`POST /chat` streams one turn as Server-Sent Events (`meta`, `status`, `answer`, `done` or `error`).
The seller is identified by the short-lived JWT in `Authorization: Bearer`; user and role are
read from the token, never from the body. A conversation can only be read or continued by its owner.
