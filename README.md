# AgentPulse

> An AI-powered, self-healing DevOps control plane. When a background job fails, AgentPulse diagnoses *why* it broke in plain English, chooses the safest fix from 5 bounded actions, optionally heals it hands-free in **Autopilot Mode**, and answers plain-English operations questions through its built-in **Ask AgentPulse AI** assistant.

## In Simple Words

Modern apps run hundreds of background tasks every minute—syncing store inventory, checking customer lists, exporting monthly PDFs, processing payments, and cleaning backups. When one fails at 3:00 AM, software usually either retries blindly until it crashes or wakes up an engineer with cryptic logs.

**AgentPulse acts like a calm AI operations manager:**
1. **Watches for failures** across inline or distributed Celery workers.
2. **Explains what broke** with a confidence score, plain-English reasoning, and a written postmortem.
3. **Heals safely** using only 5 allow-listed actions (`RETRY`, `RETRY_WITH_FIX`, `REASSIGN`, `ESCALATE`, `DEAD_LETTER`)—either on click or hands-free in **Autopilot Mode** (guarded by a configurable confidence threshold).
4. **Answers questions in plain English** via the **Ask AgentPulse AI** Ops Copilot so both engineers and non-technical managers can understand system health instantly.

## Key Features (AI + DevOps)

- **Autopilot Self-Healing Mode** — Toggle ON to automatically diagnose and heal failures whenever AI confidence meets your safety threshold (e.g., `>= 85%`), with both immediate inline healing and a background watchdog loop for distributed workers.
- **Ask AgentPulse AI (Plain-English Ops Copilot)** — Click a starter question or ask anything (*"Summarize today's system health for my manager"*, *"Why did jobs fail recently?"*, *"What did Autopilot fix automatically?"*) grounded in live jobs and AI decisions.
- **No-Code Operations Console** — Built for both technical and non-technical users with one-click real-world scenario cards, plain-English statuses, visible AI postmortems, and an optional collapsible raw JSON editor.
- **Explainable Recovery Agent + Safe Fallback** — Uses Anthropic Claude for diagnosis and chat, with an automatic deterministic Policy Engine & local Assistant Engine fallback if no API key is configured or the LLM is unavailable.
- **Real Multi-Queue Distributed Execution** — Dispatches normal retries to Celery's `default` queue and resource-heavy `REASSIGN` recoveries to the `high-memory` queue via Redis.
- **Event-Driven Audit Trail** — Persists tasks, attempts, manual vs. autonomous decisions, and system config in SQLite or PostgreSQL, and publishes decision events to AWS SQS / LocalStack.
- **Production-Ready CI/CD & Containers** — Includes `Dockerfile`, full-stack `docker-compose.yml`, and GitHub Actions CI (`ruff`, `pytest`, Redis smoke test, Docker build).

## Real-World Example Walkthrough

Imagine an e-commerce company running overnight automation:

| Real-World Job | What Goes Wrong | What AgentPulse Does | Final State |
|---|---|---|---|
| **Sync Store Inventory** (`network_sync`) | Supplier API times out for 10 seconds | Chooses **Auto-Retry (`RETRY`)** at 92% confidence | **Healthy** (recovered automatically) |
| **Check Customer List** (`data_validation`) | Imported row is missing an email address | Chooses **Repair & Retry (`RETRY_WITH_FIX`)** at 96% confidence | **Healthy** (repaired & re-validated) |
| **Monthly PDF Export** (`report_generation`) | 75,000 rows exceed standard worker RAM | Chooses **Move to Bigger Server (`REASSIGN`)** to `high-memory` queue | **Healthy** (completed on high-memory worker) |
| **Payment Webhook** (`flaky_api`) | Gateway returns `503`; keeps failing 3+ times | Retries twice, then chooses **Alert Human (`ESCALATE`)** | **Sent to Human** (pauses safely) |
| **Corrupted Backup** (`clean_dataset`) | File checksum is permanently damaged | Chooses **Safely Quarantine (`DEAD_LETTER`)** at 97% confidence | **Quarantined** (stops wasted retries) |

With **Autopilot Mode ON**, the team wakes up to 3 healed jobs, 1 quarantined bad file, and a plain-English summary ready in **Ask AgentPulse AI**.

## Architecture

```text
Dashboard (No-Code UI + Autopilot + Ask AI) / API Client
        |
        v
FastAPI Control Plane ------> SQLite (local) / PostgreSQL (production)
        |                             ^
        +---- Inline / Autopilot      |
        |                             |
        +---- Redis Broker ----> Celery Workers (default + high-memory queues)
                                      |
                                      v
                           AI Recovery & Ops Copilot
                         /                           \
               Anthropic Claude           Policy & Assistant Engine
                         \                           /
                          +----> AWS SQS / LocalStack Events
```

## Tech Stack

| Layer | Technology | Plain-English Role |
|---|---|---|
| **API** | FastAPI, Pydantic | Control plane routes, validation, auth, rate limiting |
| **Workers & Queues** | Celery, Redis | Background execution (`default` and `high-memory` queues) |
| **Database** | SQLAlchemy + SQLite / PostgreSQL | Permanent ledger of tasks, decisions, and Autopilot config |
| **AI Brain** | Anthropic Claude + Policy/Assistant Fallback | Failure diagnosis, postmortems, and plain-English Ops Copilot |
| **Events** | AWS SQS / LocalStack | Broadcasts AI recovery decisions to external tools |
| **Dashboard** | Semantic HTML, CSS, vanilla JS | Zero-build no-code console for engineers and non-tech users |
| **DevOps & CI** | Docker, Docker Compose, GitHub Actions, Vercel | Automated linting/testing, containers, and instant web hosting |

## Quick Start — Zero Infrastructure

Requires Python 3.11+.

```bash
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS/Linux
source .venv/bin/activate

pip install -r requirements-dev.txt
uvicorn main:app --reload --port 8000
```

Open <http://localhost:8000>:
1. Click **Launch all 4 failure demos** (or flip **Autopilot Mode ON** first to watch them self-heal automatically!).
2. Click **Diagnose all failures** to inspect AI reasoning and postmortems.
3. Click a question chip in **Ask AgentPulse AI** for a plain-English summary.

Run tests and linter:

```bash
ruff check .
pytest -v
```

Run the terminal demo:

```bash
python demo.py
```

## Full Distributed Local Mode (Docker)

1. Copy the environment template:

   ```bash
   cp .env.example .env
   ```

2. Start Redis and LocalStack (or add `--profile app` to also run containerized API + `default` and `high-memory` Celery workers):

   ```bash
   # Infrastructure only
   docker compose up -d

   # Or the entire containerized stack
   docker compose --profile app up -d --build
   ```

3. If running Python locally against Docker Redis/LocalStack:

   ```bash
   celery -A workers.celery_app worker -Q default,high-memory --loglevel=info
   uvicorn main:app --reload --port 8000
   ```

Set `ANTHROPIC_API_KEY` in `.env` to use Claude AI. Without it, the built-in Policy Engine and Assistant Engine handle all diagnoses and questions seamlessly.

## Deployment

### Fastest Public Demo (Vercel + Neon/Supabase)
1. Import this repository into Vercel.
2. Add environment variables:
   - `APP_ENV=production`
   - `PUBLIC_DEMO=true`
   - `DATABASE_URL=<Neon/Supabase postgresql:// URL>` *(automatically normalized to `postgresql+psycopg://`)*
   - `ANTHROPIC_API_KEY=<optional>`
3. Deploy. Anyone can open the URL on desktop or mobile with zero setup.

### Full Always-On Production (Render / Railway / Fly.io + Docker)
Deploy the included `Dockerfile` as 3 services sharing `DATABASE_URL` (PostgreSQL) and `REDIS_URL` (Upstash/managed Redis):
- **Web API & Dashboard:** `uvicorn main:app --host 0.0.0.0 --port 8000`
- **Standard Worker:** `celery -A workers.celery_app worker -Q default --loglevel=info`
- **High-Memory Worker:** `celery -A workers.celery_app worker -Q high-memory --loglevel=info`

For private teams, set `PUBLIC_DEMO=false`, `CORS_ORIGINS=https://your-domain.com`, and `API_KEY=<secret>` (users enter the key via the top-bar **API key** button in the dashboard).

## API Reference

Interactive docs are available at `/api/docs`.

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/api/health` | Runtime, database, Redis, SQS, and Autopilot status |
| `GET` | `/api/catalog` | Safe workload catalog |
| `GET` | `/api/autopilot` | Read Autopilot Mode status & confidence threshold |
| `POST` | `/api/autopilot` | Toggle Autopilot ON/OFF and optionally heal open failures |
| `POST` | `/api/assistant/ask` | Ask the plain-English AI Ops Assistant about live system state |
| `POST` | `/api/tasks/submit` | Submit one task (auto-heals immediately if Autopilot is ON) |
| `POST` | `/api/tasks/batch` | Submit up to 20 tasks |
| `GET` | `/api/tasks` | List executions |
| `GET` | `/api/failures` | List unresolved failures |
| `POST` | `/api/agent/run` | Diagnose all undiagnosed failures (idempotent) |
| `POST` | `/api/tasks/{id}/recover` | Diagnose (or reuse) and apply recovery |
| `GET` | `/api/decisions` | Read the immutable AI decision audit trail |
| `GET` | `/api/dashboard` | Aggregate metrics including autonomous AI fix counts |

## Project Structure

```text
.github/workflows/ci.yml  GitHub Actions CI (Ruff, Pytest, Redis smoke, Docker build)
Dockerfile                Production container image for API and Celery workers
pyproject.toml            Pytest and Ruff configuration
api/index.py              Vercel Python entrypoint
dashboard/                No-code Operations Console (Autopilot + Ask AI + Scenario cards)
agent.py                  Claude/policy diagnosis, Ops Assistant, and SQS publishing
workers.py                Celery (default + high-memory queues) and inline execution
task_catalog.py           Safe demo workload definitions
database.py               Persistence models (TaskLog, AgentDecision, SystemConfig)
main.py                   FastAPI routes, Autopilot watchdog, and dashboard serving
demo.py                   End-to-end terminal demo
tests/                    API, Autopilot, Assistant, auth, and URL tests
docker-compose.yml        Redis, LocalStack, and optional full containerized stack
vercel.json               Serverless deployment configuration
```

## License

MIT
