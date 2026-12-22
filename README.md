# AgentPulse

> A simple, self-healing **AI + DevOps control plane** anyone can use. Monitor live websites and GitHub Actions every 15 minutes, connect any running backend with a **1-line webhook**, get **Slack & Discord alerts**, sign in with **Clerk** for private workspaces, and plug in **any AI model** (including free Gemini, Groq, OpenRouter, OpenAI, Anthropic, local Ollama, or the 100% free Built-in Engine with zero API key).

## What's Inside (3 Clean Tabs)

1. **Live Apps & Connect**
   - **Website / API & GitHub Actions Monitors** — watch real live URLs and `owner/repo` workflows (checked automatically every 15 minutes via Vercel Schedules in production).
   - **Connect Any Live App (1-Line Webhook Wizard)** — copy-paste snippets for JavaScript/Next.js, Python, cURL, or Zapier/Make pointing to `POST /api/webhooks/incident`, with optional `retry_url` auto-retry callback and a **Send test live app incident** button.
   - **Slack & Discord Alerts** — paste a Slack Incoming Webhook or Discord Webhook URL to get plain-English Block Kit / Embed alerts on failures, human escalations, quarantines, or Autopilot auto-heals.
2. **Demo & Autopilot**
   - **Run 10-Second Interactive Demo** — launches 4 real-world failures (timeout, missing email, out-of-memory PDF, corrupted backup) and runs AI diagnosis automatically.
   - **Autopilot Mode** — ON/OFF toggle + confidence safety slider (`75%`–`95%`) for hands-free self-healing.
3. **Ask AI & History**
   - **Ask AgentPulse AI** — plain-English Ops Copilot over live monitors, jobs, and AI decisions.
   - **Jobs & AI Decisions Timeline** — friendly statuses, visible postmortems, `AUTOPILOT` / `MANUAL` badges, and **Fix with AI →** buttons (plus a 1-click **Reset Demo** button).

## Any AI Model + Multi-User BYOK (Free Tiers Included)

Click **AI Model** in the top bar to switch providers — keys stay **only inside each user's browser `sessionStorage`** and are never saved on the server:
- **Built-in Free Engine** (`policy`) — zero API key, 100% free.
- **Groq** (`groq`) — free tier (`llama-3.3-70b-versatile`).
- **Google Gemini** (`gemini`) — supports **both** Google AI Studio (`AIza...`) and Vertex AI Express Mode (`AQ...`) keys via `x-goog-api-key` header.
- **OpenRouter** (`openrouter`) — free `:free` models available.
- **OpenAI**, **Anthropic**, or any **Custom OpenAI-Compatible** endpoint (DeepSeek, Mistral, Together, local Ollama).

## Clerk Sign-In (Private Per-User Workspaces)

AgentPulse includes built-in RS256 JWKS verification in `auth.py` (no heavy SDK required) and isolates tasks, monitors, autopilot rules, and alert webhooks per signed-in user:
1. Create a free app at [dashboard.clerk.com](https://dashboard.clerk.com).
2. Add `CLERK_PUBLISHABLE_KEY` (`pk_test_...` or `pk_live_...`) and optionally `CLERK_SECRET_KEY` to `.env` or Vercel Environment Variables.
3. Set `REQUIRE_AUTH=true` to require sign-in before accessing the dashboard (leave `false` to allow guest Demo Mode alongside Clerk Sign-In).

## Quick Start (Local)

```bash
python -m venv .venv
.venv\Scripts\activate      # Windows (macOS/Linux: source .venv/bin/activate)
pip install -r requirements-dev.txt
uvicorn main:app --reload --port 8000
```

Open <http://localhost:8000>. Run checks anytime:

```bash
ruff check .
pytest -v
python demo.py
```

## Free Cloud Deployment on Vercel (5 Minutes)

`vercel.json` is pre-configured with `rewrites`, `includeFiles: "dashboard/**"`, `.vercelignore`, `.python-version` (`3.12`), `NullPool` PostgreSQL pooling, and a Hobby-compatible **15-minute schedule** (`*/15 * * * *`) calling `/api/cron/check-monitors`.

1. Create a free PostgreSQL database on [Neon](https://neon.tech) or [Supabase](https://supabase.com) and copy its `postgresql://...` URL.
2. Push this repo to GitHub and import it at [vercel.com/new](https://vercel.com/new).
3. Configure these Environment Variables in Vercel:

| Variable | Required? | Purpose |
|---|---|---|
| `APP_ENV` | Yes | Set to `production` |
| `PUBLIC_DEMO` | Yes | `true` for open public demo, `false` for private team |
| `DATABASE_URL` | Strongly recommended | Free Neon/Supabase `postgresql://` URL |
| `CRON_SECRET` | Recommended | Random 16–32 char secret for `/api/cron/check-monitors` |
| `CLERK_PUBLISHABLE_KEY` | Optional | Enables Clerk Sign-In & per-user private workspaces |
| `REQUIRE_AUTH` | Optional | `true` to gate dashboard behind Clerk Sign-In |
| `SLACK_WEBHOOK_URL` / `DISCORD_WEBHOOK_URL` | Optional | Default server alert channel |
| `GROQ_API_KEY` / `GEMINI_API_KEY` / `OPENROUTER_API_KEY` | Optional | Default server AI model (otherwise Built-in Free Engine + BYOK) |
| `GITHUB_TOKEN` | Optional | Higher GitHub API rate limits for Actions monitoring |

4. Click **Deploy**!

## API Reference

Interactive docs are available at `/api/docs`.

| Method | Endpoint | Purpose |
|---|---|---|
| `GET` | `/api/health` | Runtime, DB, Clerk, AI provider, and monitor summary |
| `GET` | `/api/auth/config` | Public Clerk publishable key & auth mode (never exposes secret key) |
| `GET` / `POST` | `/api/ai/providers` · `/api/ai/test` | List & test any BYOK AI provider |
| `GET` / `POST` / `DELETE` | `/api/monitors` · `/api/monitors/{id}` | Manage live website & GitHub Actions monitors |
| `POST` | `/api/monitors/{id}/check` · `/api/monitors/check-all` | Run live checks with AI diagnosis |
| `POST` | `/api/webhooks/incident` | **1-line webhook** for any live app (optional `retry_url`) |
| `GET` / `POST` | `/api/alerts/config` · `/api/alerts/test` | Configure & test Slack / Discord / custom alerts |
| `GET` / `POST` | `/api/autopilot` | Read or toggle Autopilot Mode & safety threshold |
| `POST` | `/api/assistant/ask` | Plain-English Ops Copilot over live workspace data |
| `POST` | `/api/demo/reset` | Clear jobs & AI decisions for current workspace |
| `POST` | `/api/cron/check-monitors` | Protected 15-minute scheduled monitor runner |
| `POST` / `GET` | `/api/tasks/*` · `/api/agent/run` · `/api/decisions` | Task execution, recovery, and audit trail |

## License

MIT
