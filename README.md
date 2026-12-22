# AgentPulse

> An explainable, self-healing distributed task orchestrator. When a worker fails, an AI recovery agent diagnoses the failure and chooses whether to retry, repair input, reassign, escalate, or dead-letter the task.

AgentPulse is a production-oriented portfolio project that demonstrates agentic AI applied to infrastructure operations rather than chat. It includes a public operations dashboard, FastAPI API, Celery workers, Redis broker, SQLite/PostgreSQL persistence, Anthropic diagnosis, and SQS decision events.

## What it demonstrates

- Distributed execution through Celery and Redis
- A constrained task catalog safe enough for a public demo
- Structured, explainable recovery decisions
- Automated recovery with an immutable decision trail
- Event-driven integration through AWS SQS or LocalStack
- A polished dashboard that works without a frontend build step
- A dual runtime: full distributed local mode and Vercel-compatible serverless mode
- Optional managed PostgreSQL persistence for production

## Architecture

```text
Dashboard / API client
        |
        v
FastAPI control plane ------> SQLite (local) / PostgreSQL (production)
        |
        +---- inline execution (Vercel demo mode)
        |
        +---- Redis broker ----> Celery workers (distributed mode)
                                  |
                                  v
                         AI recovery agent
                       /                   \
             Anthropic Claude        policy fallback
                       \                   /
                        +----> SQS decision event
```

Vercel hosts the dashboard and FastAPI control plane. It does not host long-running Celery workers, Redis, or LocalStack. For a fully distributed production deployment, connect the Vercel API to managed PostgreSQL, managed Redis, AWS SQS, and independently deployed Celery workers. The default public mode executes bounded demo tasks inside the function so the application remains usable without external infrastructure.

## Stack

| Layer | Technology |
|---|---|
| API | FastAPI, Pydantic |
| Workers | Celery |
| Broker | Redis |
| Persistence | SQLite locally; PostgreSQL for durable serverless deployments |
| AI | Anthropic Claude with deterministic policy fallback |
| Events | AWS SQS; LocalStack for local development |
| Dashboard | Semantic HTML, CSS, vanilla JavaScript |
| Deployment | Docker Compose locally, Vercel for dashboard/API |

## Quick start — zero infrastructure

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

Open <http://localhost:8000>. The app uses SQLite, inline execution, and the deterministic recovery policy by default.

Run the test suite:

```bash
pytest -q
```

Run a terminal demo:

```bash
python demo.py
```

## Full distributed local mode

1. Copy the environment template:

   ```bash
   cp .env.example .env
   ```

2. Start Redis and LocalStack. The SQS queue is created automatically:

   ```bash
   docker compose up -d
   ```

3. Start the worker(s) (or run the full containerized stack with `docker compose --profile app up -d --build`):

   ```bash
   celery -A workers.celery_app worker -Q default,high-memory --loglevel=info
   ```

4. Start the API:

   ```bash
   uvicorn main:app --reload --port 8000
   ```

Set `ANTHROPIC_API_KEY` in `.env` to use Claude. Without it, the safe deterministic policy engine makes decisions and the dashboard labels the active mode.

## Deploy to Vercel

### One-click-compatible setup

1. Import this repository into Vercel.
2. Add environment variables:

   - `APP_ENV=production`
   - `PUBLIC_DEMO=true`
   - `DATABASE_URL=<managed PostgreSQL URL>` (strongly recommended)
   - `ANTHROPIC_API_KEY=<optional>`
   - AWS variables and `SQS_QUEUE_NAME` if publishing real SQS events

3. Deploy. `vercel.json` routes both the dashboard and API through the Python function.

CLI deployment:

```bash
vercel
vercel --prod
```

If `DATABASE_URL` is omitted on Vercel, the app uses `/tmp/agentpulse.db`. That is suitable only for a short-lived preview because serverless filesystems are ephemeral. Use Neon, Supabase, RDS, or another PostgreSQL provider for durable data.

### Production topology

For real asynchronous work:

- deploy one or more Celery workers to a container host;
- set the same `REDIS_URL` and `DATABASE_URL` on API and workers;
- use a managed Redis provider;
- set AWS credentials or workload identity for SQS;
- set `API_KEY` and send it as `X-API-Key` from trusted clients (or enter it via the top-bar **API key** button in the dashboard);
- set `CORS_ORIGINS` (comma-separated origins) when disabling public demo mode.

## API

Interactive docs are at `/api/docs`.

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/api/health` | Runtime and integration status |
| `GET` | `/api/catalog` | Safe workload catalog |
| `POST` | `/api/tasks/submit` | Submit one task |
| `POST` | `/api/tasks/batch` | Submit up to 20 tasks |
| `GET` | `/api/tasks` | List executions |
| `GET` | `/api/failures` | List unresolved failures |
| `POST` | `/api/agent/run` | Diagnose all unresolved failures |
| `POST` | `/api/tasks/{id}/recover` | Diagnose and apply recovery |
| `GET` | `/api/decisions` | Read the agent audit trail |
| `GET` | `/api/dashboard` | Aggregate dashboard metrics |

Example:

```bash
curl -X POST http://localhost:8000/api/tasks/submit \
  -H "Content-Type: application/json" \
  -d '{"task_type":"network_sync","payload":{"succeed_after":2},"execution":"inline"}'
```

## Safety and production decisions

- The public API cannot execute arbitrary code or shell commands.
- Recovery actions are allow-listed and applied only to known workload types.
- LLM output is schema-checked and restricted to five actions.
- If the LLM is unavailable or returns malformed output, a deterministic policy takes over.
- Public demo requests are rate-limited per instance.
- Secrets are read only from environment variables.
- Database connections use health checks and PostgreSQL can be supplied without code changes.
- Every diagnosis stores confidence, source, reasoning, postmortem, publication state, and timestamp.

For internet-scale use, move rate limiting to Redis, add user authentication/RBAC, use database migrations, add OpenTelemetry/error tracking, and separate recovery execution into its own consumer service.

## Project structure

```text
.github/workflows/ci.yml  GitHub Actions CI (Ruff, Pytest, Redis smoke, Docker build)
Dockerfile                Production container image for API and Celery workers
pyproject.toml            Pytest and Ruff configuration
api/index.py              Vercel Python entrypoint
dashboard/                Operations console
agent.py                  LLM/policy diagnosis and SQS publishing
workers.py                Celery (default + high-memory queues) and inline execution
task_catalog.py           Safe demo workload definitions
database.py               Persistence models and queries
main.py                   FastAPI routes and static dashboard serving
demo.py                   End-to-end terminal demo
tests/                    API, recovery, auth, and URL tests
docker-compose.yml        Redis, LocalStack, and optional full containerized stack
vercel.json               Serverless deployment configuration
```

## Recovery actions

| Action | Meaning |
|---|---|
| `RETRY` | Retry a likely transient failure |
| `RETRY_WITH_FIX` | Repair bounded input issues before retrying |
| `REASSIGN` | Move the job to a more suitable worker profile |
| `ESCALATE` | Stop automation and request human review |
| `DEAD_LETTER` | Quarantine a permanently unrecoverable task |

## License

MIT

