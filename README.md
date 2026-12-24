# AgentPulse

**Self-healing AI + DevOps control plane** that monitors live websites, APIs, GitHub Actions, and background jobs, diagnoses failures using **any AI model** (or a 100% free zero-key Built-in Engine), and executes safe, bounded recovery actions with full audit trails.

**Live Demo:** [agentpulse-blush.vercel.app](https://agentpulse-blush.vercel.app) · **Interactive API Docs:** `/api/docs`

![AgentPulse Live Walkthrough](media/agentpulse-walkthrough.gif)

> Watch in HD: [Silent Website Walkthrough (1080p/720p MP4)](media/agentpulse-website-ad.mp4) · [Narrated Promo Ad with Voiceover (MP4)](media/agentpulse-promo-ad.mp4)

---

## Key Features and Highlights

### Implemented
- **Live Website, API & GitHub Actions Monitoring:** Track public HTTP/HTTPS endpoints and GitHub `owner/repo` workflows with SSRF validation (`monitors.py`) and one-click or scheduled checks.
- **1-Line Live App Incident Webhook:** Connect any running backend (JavaScript/Next.js, Python, cURL, or Zapier/Make) via `POST /api/webhooks/incident`, with optional SSRF-validated `retry_url` auto-retry callbacks.
- **Bounded 5-Action Self-Healing Engine:** Every failure is diagnosed into one of five auditable outcomes — `RETRY`, `RETRY_WITH_FIX`, `REASSIGN`, `ESCALATE`, or `DEAD_LETTER` — complete with confidence score, reasoning, and plain-English postmortem.
- **Autopilot Mode with Confidence Guardrail:** Toggle hands-free self-healing ON/OFF with a configurable confidence threshold (`75%`–`95%`). High-risk actions (`ESCALATE`, `DEAD_LETTER`) never auto-execute destructive changes without surfacing alerts.
- **Universal Multi-Provider AI + Browser-Only BYOK:** Works out of the box with a zero-key **Built-in Engine** (`policy`), or plug in **Groq**, **Google Gemini** (supports both AI Studio `AIza...` and Vertex AI Express Mode `AQ...` keys), **OpenRouter**, **OpenAI**, **Anthropic**, or any **Custom OpenAI-Compatible** endpoint (including local Ollama). User keys stay only in browser `sessionStorage` and are never stored in the server database.
- **Plain-English Ops Copilot (`Ask AgentPulse AI`):** Query live monitors, recent job failures, and Autopilot fixes in natural language.
- **Slack & Discord Alerting:** Send formatted Slack Block Kit cards, Discord Embeds, or custom HTTPS webhooks on live failures, human escalations/quarantines, or Autopilot auto-heals.
- **Clerk Sign-In & Per-User Workspace Isolation:** Optional Clerk Core 3 authentication verified via RS256 JWKS (`auth.py`), scoping monitors, jobs, decisions, alerts, and autopilot rules per `owner_id`.
- **Zero-Infra Local + Serverless Cloud + Distributed Worker Modes:** Runs locally with zero external services (SQLite + inline execution), deploys to Vercel + PostgreSQL (`NullPool`), or scales horizontally with Docker Compose, Redis, and Celery queues (`default` and `high-memory`).

### Experimental / Beta
- **Vercel Scheduled Monitor Checks (`*/15 * * * *`):** Pre-configured in `vercel.json` to trigger `POST /api/cron/check-monitors` (protected by `CRON_SECRET`) using Vercel Schedules.
- **Optional AWS SQS / LocalStack Event Publishing:** Decision audit events can optionally be published to SQS when `AWS_ENDPOINT_URL` or AWS credentials are configured.

### Planned
- Role-based team workspaces (shared organization dashboards via Clerk Organizations).
- PagerDuty and email notification adapters alongside Slack and Discord.
- Custom user-defined remediation playbooks and webhook signature verification.

---

## Problem and Solution

### The Problem
Modern web apps and background job pipelines fail for very different reasons: transient network timeouts, malformed user records, out-of-memory worker crashes, or permanently corrupted files. Traditional retry loops treat every failure identically — hammering broken endpoints, wasting compute on bad payloads, or silently dropping jobs while engineers dig through raw stack traces.

### The Solution
AgentPulse separates **detection**, **diagnosis**, and **recovery** into a clean, inspectable control plane:
1. Failures enter from live URL/GitHub monitors, a 1-line webhook from any running app, or built-in sandbox scenarios.
2. An AI decision engine (zero-key deterministic policy or any LLM via BYOK) inspects the error context and picks one of five bounded actions with a confidence score and plain-English postmortem.
3. Either an operator clicks **Fix with AI** or **Autopilot Mode** heals the failure automatically once the confidence guardrail is met — notifying Slack or Discord whenever human attention is needed.

---

## High-Level Architecture and Workflow

```mermaid
flowchart LR
    subgraph Sources["Failure & Check Sources"]
        M["Live URL & GitHub Monitors"]
        W["Live App Webhook (POST /api/webhooks/incident)"]
        D["Dashboard Demo & Jobs"]
    end

    subgraph ControlPlane["AgentPulse Control Plane (FastAPI)"]
        API["REST API + Auth (Clerk JWKS)"]
        DB[("SQLite / Neon PostgreSQL")]
        AI["AI Decision Engine (Policy or Any LLM BYOK)"]
        AP["Autopilot Guardrail (Confidence Threshold)"]
    end

    subgraph Outcomes["Recovery & Visibility"]
        EXEC["Inline / Celery Workers (default + high-memory)"]
        CB["Optional retry_url Callback"]
        ALERT["Slack & Discord Alerts"]
        UI["3-Tab Web Dashboard & Ops Copilot"]
    end

    M --> API
    W --> API
    D --> API
    API <--> DB
    API --> AI
    AI --> AP
    AP --> EXEC
    AP --> CB
    AP --> ALERT
    DB --> UI
```

1. **Ingest:** A live monitor fails, an external app posts to `/api/webhooks/incident`, or a job fails in execution.
2. **Diagnose:** `agent.py` evaluates the error type, message, payload, and attempt count using either the built-in deterministic engine or the active LLM provider (`X-AI-*` headers or server env).
3. **Act Safely:** `RETRY` re-runs transient errors, `RETRY_WITH_FIX` repairs malformed payloads before retrying, `REASSIGN` routes heavy workloads to the `high-memory` queue, `ESCALATE` halts automation for a human, and `DEAD_LETTER` quarantines permanently corrupted inputs.
4. **Audit & Notify:** Every decision and postmortem is persisted in SQLAlchemy and surfaced in the dashboard, Ops Copilot, and Slack/Discord alerts.

---

## Technology Stack

| Layer | Technologies |
|---|---|
| **Backend API** | Python 3.11+, FastAPI, Uvicorn, Pydantic, `httpx` |
| **Database & ORM** | SQLAlchemy 2.0, SQLite (local default), PostgreSQL via `psycopg[binary]` (Neon / Supabase) |
| **Distributed Workers (Optional)** | Celery 5.4, Redis 7, Docker & Docker Compose, LocalStack / AWS SQS (`boto3`) |
| **AI Providers (Pluggable)** | Built-in Policy Engine, Groq, Google Gemini (AI Studio & Vertex AI Express), OpenRouter, OpenAI, Anthropic, Custom OpenAI-Compatible |
| **Authentication** | Clerk Core 3 (`@clerk/ui@1`, `@clerk/clerk-js@6`) + RS256 JWKS JWT verification (`cryptography`) |
| **Frontend Dashboard** | Static HTML5, CSS3, Vanilla ES6+ JavaScript (`dashboard/`) — zero build step |
| **Deployment & Quality** | Vercel (`api/index.py`, `vercel.json`), Ruff, Pytest, GitHub Actions CI |

---

## Prerequisites and Installation

### Prerequisites
- **Python 3.11 or 3.12+**
- **Git**
- *(Optional)* **Docker Desktop** — only required if running distributed Redis + Celery workers locally.

### Local Setup (Zero External Infrastructure)

**Windows (PowerShell):**
```powershell
git clone https://github.com/NR0498/AgentPulse.git
cd AgentPulse
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
```

**macOS / Linux:**
```bash
git clone https://github.com/NR0498/AgentPulse.git
cd AgentPulse
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
```

*(Optional)* Copy `.env.example` to `.env` if you want to configure server-side AI keys, Clerk auth, PostgreSQL, or default Slack/Discord webhooks:
```bash
cp .env.example .env
```

---

## Usage Instructions

### 1. Run Locally (SQLite + Inline Execution)
```bash
uvicorn main:app --reload --port 8000
```
Open **`http://localhost:8000`** for the dashboard and **`http://localhost:8000/api/docs`** for the interactive OpenAPI explorer.

### 2. Connect Any Running App via the 1-Line Webhook
Send an HTTP `POST` from any catch block, cron job, or automation tool to `/api/webhooks/incident`:

```bash
curl -X POST http://localhost:8000/api/webhooks/incident \
  -H "Content-Type: application/json" \
  -d '{
    "app_name": "checkout-service",
    "job_name": "send_invoice",
    "error_type": "TimeoutError",
    "error_message": "Upstream payment gateway timed out after 10s",
    "retry_url": "https://httpbin.org/post"
  }'
```

AgentPulse creates an incident record, diagnoses the root cause with AI, and — if Autopilot is enabled above the confidence threshold — automatically triggers `retry_url` (after SSRF validation).

### 3. Run Distributed Mode with Redis + Celery (Optional)
```bash
docker compose --profile app up --build
```
This starts Redis, LocalStack (SQS), the FastAPI control plane (`:8000`), a `default` Celery worker, and a `high-memory` Celery worker.

### 4. Deploy to Vercel (Free Tier)
The repository is pre-configured for Vercel Python serverless deployment via `vercel.json` and `api/index.py`:
1. Provision a PostgreSQL database (for example on [Neon](https://neon.tech) or [Supabase](https://supabase.com)).
2. Import this GitHub repository into [Vercel](https://vercel.com/new).
3. Add environment variables in Vercel Project Settings:
   - Required for production: `APP_ENV=production`, `PUBLIC_DEMO=true` (or `false`), `DATABASE_URL=postgresql://...`
   - Recommended: `CRON_SECRET=<random-secret>` (protects `/api/cron/check-monitors`)
   - Optional: `CLERK_PUBLISHABLE_KEY`, `REQUIRE_AUTH`, `SLACK_WEBHOOK_URL`, `DISCORD_WEBHOOK_URL`, `GROQ_API_KEY` / `GEMINI_API_KEY` / `OPENROUTER_API_KEY`, `GITHUB_TOKEN`
4. Deploy — the live app serves both the dashboard and `/api/*` routes from a single Vercel deployment.

---

## Project Directory Structure

```text
AgentPulse/
├── api/
│   └── index.py                # Vercel ASGI entrypoint exporting FastAPI app
├── dashboard/
│   ├── index.html              # 3-tab control plane UI & BYOK / Clerk modals
│   └── assets/
│       ├── app.js              # Client state, live polling, Clerk & BYOK headers
│       └── styles.css          # Editorial industrial light/dark theme styling
├── media/
│   ├── screenshots/            # Clipped workflow screenshots used in README
│   ├── agentpulse-walkthrough.gif
│   ├── agentpulse-website-ad.mp4
│   └── agentpulse-promo-ad.mp4
├── scripts/
│   └── localstack-init.sh      # LocalStack SQS queue bootstrap for Docker Compose
├── tests/
│   └── test_api.py             # 22 FastAPI, AI, monitor, webhook, auth & alert tests
├── .github/workflows/ci.yml    # 4-job GitHub Actions CI (Lint, Tests, Redis, Docker)
├── agent.py                    # Multi-provider LLM + deterministic policy engine & Copilot
├── auth.py                     # Clerk RS256 JWKS JWT verification & owner_id scoping
├── config.py                   # Environment settings & PostgreSQL/SQLite URL handling
├── database.py                 # SQLAlchemy 2.0 models, NullPool setup & migrations
├── demo.py                     # CLI end-to-end demo script
├── main.py                     # FastAPI routes, autopilot loop & static serving
├── monitors.py                 # SSRF-safe URL & GitHub Actions live monitors
├── notifications.py            # Slack Block Kit, Discord Embed & custom webhook alerts
├── task_catalog.py             # Built-in realistic failure scenarios & explanations
├── workers.py                  # Inline & Celery task execution + payload repair
├── docker-compose.yml          # Optional Redis, LocalStack & multi-queue Celery stack
├── Dockerfile                  # Production container image
├── pyproject.toml              # Project metadata, Vercel uv dependencies, Pytest & Ruff
├── requirements.txt            # Production Python dependencies
├── requirements-dev.txt        # Local development & testing dependencies
└── vercel.json                 # Vercel routing, bundle includes & 15-min schedule
```

---

## Testing and Validation

Run linting, the full test suite, and the end-to-end CLI demo locally:

```bash
ruff check .
pytest -v
python demo.py
```

- **Automated Test Suite (`tests/test_api.py`):** 22 automated tests covering health checks, task submission and bounded recovery (`RETRY`, `RETRY_WITH_FIX`, `REASSIGN`, `ESCALATE`, `DEAD_LETTER`), Autopilot mode, live monitors & SSRF protection, 1-line incident webhooks, Slack/Discord alert validation, BYOK provider headers (including Gemini AI Studio & Vertex AI Express routing), Clerk auth gating, and Ops Copilot responses.
- **GitHub Actions CI (`.github/workflows/ci.yml`):** Runs 4 jobs on every push and pull request — Ruff lint + Pytest on Python 3.11 and Python 3.12, Redis integration & demo smoke test, and Docker image build verification.

---

## Demonstrations and Workflow Walkthrough

### 1. Live Website & GitHub Actions Monitors
Track public websites, APIs, and GitHub CI workflows from the **Live Apps & Connect** tab. Each monitor displays real-time latency, health status, and one-click manual checks alongside 15-minute scheduled checks in production.

![Live Website and GitHub Actions Monitors](media/screenshots/01-live-apps-monitors.png)

### 2. Connect Any Live App (1-Line Webhook) & Slack / Discord Alerts
Copy ready-to-paste incident snippets for JavaScript/Next.js, Python, cURL, or Zapier/Make pointing directly to `POST /api/webhooks/incident`, and configure Slack Block Kit or Discord Embed notifications right beside it.

![Connect Any Live App and Slack Discord Alerts](media/screenshots/02-connect-webhook-alerts.png)

### 3. 10-Second Interactive Demo & Autopilot Mode
Launch four realistic failure scenarios (network timeout, invalid customer email, out-of-memory PDF export, and corrupted backup) or flip **Autopilot Mode ON** with an adjustable confidence guardrail (`75%`–`95%`) for hands-free self-healing.

![10-Second Interactive Demo and Autopilot Mode](media/screenshots/03-demo-autopilot.png)

### 4. Ask AgentPulse AI (Ops Copilot) & Auditable AI Decisions
Ask plain-English operational questions over live workspace state and inspect every AI diagnosis, confidence badge, trigger mode (`AUTOPILOT` or `MANUAL`), and human-readable postmortem.

![Ask AgentPulse AI and Auditable Decisions](media/screenshots/04-ask-ai-decisions.png)

### 5. Choose Any AI Model (Multi-User Browser-Only BYOK)
Switch between the zero-key Built-in Engine, free tiers (Google Gemini, Groq, OpenRouter), OpenAI, Anthropic, or any custom OpenAI-compatible endpoint. API keys are kept strictly in the active browser tab's `sessionStorage` and verified with a built-in **Test Connection** button.

![Choose Any AI Model BYOK Modal](media/screenshots/05-byok-ai-models.png)

### 6. Self-Healed Jobs & Safe Quarantine
After AI recovery runs, transient timeouts are retried, invalid data is repaired, heavy PDF exports are reassigned to the `high-memory` worker (`HEALTHY`), and permanently corrupted archives are safely isolated (`QUARANTINED`).

![Self-Healed Jobs and Safe Quarantine](media/screenshots/06-jobs-healed.png)

---

## Author, License, and Acknowledgements

- **Author:** [NR0498](https://github.com/NR0498)
- **License:** MIT
- **Acknowledgements:**
  - README structure inspired by [banesullivan/README](https://github.com/banesullivan/README).
  - Built with [FastAPI](https://fastapi.tiangolo.com/), [SQLAlchemy](https://www.sqlalchemy.org/), [Celery](https://docs.celeryq.dev/), [Clerk](https://clerk.com/), [Neon](https://neon.tech/), [Vercel](https://vercel.com/), [Ruff](https://docs.astral.sh/ruff/), and [Pytest](https://docs.pytest.org/).
