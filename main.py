from __future__ import annotations

import asyncio
import hmac
import logging
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Literal

import redis
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agent import FRIENDLY_TASKS, ask_assistant, process_failure, test_ai_connection
from auth import clerk_frontend_api, verify_clerk_token
from config import AI_PROVIDERS, AIConfig, settings
from database import (
    check_database_health,
    create_monitor,
    create_task,
    dashboard_stats,
    delete_monitor,
    get_alert_config,
    get_autopilot_config,
    get_monitor,
    get_task,
    init,
    list_decisions,
    list_monitors,
    list_tasks,
    reset_workspace,
    set_alert_config,
    set_autopilot_config,
    unresolved_failures,
    update_monitor,
    update_task,
)
from monitors import validate_github_repo, validate_public_url
from notifications import detect_channel, mask_webhook_url, send_alert
from task_catalog import TASKS, public_catalog
from workers import check_redis_health, dispatch_task, run_task

logging.basicConfig(
    level=getattr(logging, settings.log_level, logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
logger = logging.getLogger("agentpulse.api")


async def _autopilot_watchdog() -> None:
    interval = max(3, settings.autopilot_poll_seconds)
    while True:
        await asyncio.sleep(interval)
        try:
            owners = {task.get("owner_id") or "demo" for task in unresolved_failures(limit=50, undecided_only=True)}
            for owner_id in owners:
                cfg = get_autopilot_config(owner_id=owner_id)
                if not cfg["enabled"]:
                    continue
                healed = _run_autopilot_sweep(min_confidence=cfg["min_confidence"], owner_id=owner_id)
                if healed:
                    logger.info("Autopilot watchdog processed %d failure(s) for owner=%s", len(healed), owner_id)
        except Exception as exc:
            logger.warning("Autopilot watchdog error: %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    if not settings.skip_auto_init:
        init()
    logger.info(
        "AgentPulse starting env=%s ai_mode=%s clerk=%s database=%s",
        settings.app_env,
        settings.resolve_ai_config().active_label,
        bool(settings.clerk_publishable_key),
        "postgresql" if settings.database_url else "sqlite",
    )
    watchdog_task: asyncio.Task[None] | None = None
    if not settings.is_vercel:
        watchdog_task = asyncio.create_task(_autopilot_watchdog())
    try:
        yield
    finally:
        if watchdog_task:
            watchdog_task.cancel()
            with suppress(asyncio.CancelledError):
                await watchdog_task


app = FastAPI(
    title="AgentPulse API",
    description=(
        "AI + DevOps self-healing control plane with live monitors, webhooks, Slack/Discord alerts, and Clerk auth."
    ),
    version="1.4.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["GET", "POST", "DELETE"],
    allow_headers=[
        "Content-Type",
        "Authorization",
        "X-API-Key",
        "X-AI-Provider",
        "X-AI-Api-Key",
        "X-AI-Model",
        "X-AI-Base-Url",
        "X-GitHub-Token",
    ],
)

ROOT = Path(__file__).resolve().parent
DASHBOARD = ROOT / "dashboard"
if DASHBOARD.exists():
    app.mount("/assets", StaticFiles(directory=DASHBOARD / "assets"), name="assets")

RATE_LIMIT_MAX_REQUESTS = 80
RATE_LIMIT_WINDOW_SECONDS = 60
RATE_LIMIT_MAX_KEYS = 10_000
request_log: dict[str, deque[float]] = defaultdict(deque)
_redis_rate_client: redis.Redis | None = None


def _get_redis_rate_client() -> redis.Redis | None:
    global _redis_rate_client
    if not settings.redis_configured or settings.is_vercel:
        return None
    if _redis_rate_client is None:
        _redis_rate_client = redis.Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=0.5,
            socket_timeout=0.5,
        )
    return _redis_rate_client


def authorize(x_api_key: str | None = Header(default=None)) -> None:
    if settings.api_key and not hmac.compare_digest(x_api_key or "", settings.api_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")


def resolve_user(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    raw_auth = (authorization or "").strip()
    token = ""
    if raw_auth.lower().startswith("bearer "):
        token = raw_auth[7:].strip()

    if token and settings.clerk_publishable_key:
        try:
            verified = verify_clerk_token(
                token,
                publishable_key=settings.clerk_publishable_key,
                jwks_url=settings.clerk_jwks_url,
            )
            return {
                "user_id": verified["user_id"],
                "email": verified.get("email", ""),
                "authenticated": True,
            }
        except ValueError as exc:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    if settings.require_auth and settings.clerk_publishable_key:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sign in with Clerk to access this workspace.",
        )

    return {"user_id": "demo", "email": "", "authenticated": False}


def resolve_request_ai(
    x_ai_provider: str | None = Header(default=None),
    x_ai_api_key: str | None = Header(default=None),
    x_ai_model: str | None = Header(default=None),
    x_ai_base_url: str | None = Header(default=None),
) -> AIConfig:
    clean_base_url = (x_ai_base_url or "").strip()
    if clean_base_url:
        allow_local = not settings.is_vercel and settings.app_env == "development" and not settings.public_demo
        try:
            clean_base_url = validate_public_url(clean_base_url, allow_local=allow_local)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid AI base URL: {exc}") from exc
    return settings.resolve_ai_config(
        provider=x_ai_provider,
        api_key=x_ai_api_key,
        model=x_ai_model,
        base_url=clean_base_url or None,
    )


def rate_limit(request: Request) -> None:
    if not settings.public_demo:
        return
    key = request.client.host if request.client else "unknown"
    client = _get_redis_rate_client()
    if client is not None:
        try:
            bucket = f"agentpulse:rl:{key}:{int(time.time() // RATE_LIMIT_WINDOW_SECONDS)}"
            count = client.incr(bucket)
            if count == 1:
                client.expire(bucket, RATE_LIMIT_WINDOW_SECONDS + 5)
            if count > RATE_LIMIT_MAX_REQUESTS:
                raise HTTPException(status_code=429, detail="Demo rate limit exceeded; retry in one minute")
            return
        except HTTPException:
            raise
        except Exception as exc:
            logger.debug("Redis rate limit fallback to memory: %s", exc)

    now = time.time()
    cutoff = now - RATE_LIMIT_WINDOW_SECONDS
    if len(request_log) >= RATE_LIMIT_MAX_KEYS:
        stale_keys = [k for k, q in request_log.items() if not q or q[-1] < cutoff]
        for stale in stale_keys:
            request_log.pop(stale, None)
    window = request_log[key]
    while window and window[0] < cutoff:
        window.popleft()
    if len(window) >= RATE_LIMIT_MAX_REQUESTS:
        raise HTTPException(status_code=429, detail="Demo rate limit exceeded; retry in one minute")
    window.append(now)


class TaskSubmit(BaseModel):
    task_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    execution: Literal["auto", "inline", "distributed"] = "auto"


class BatchSubmit(BaseModel):
    tasks: list[TaskSubmit] = Field(min_length=1, max_length=20)


class RecoverRequest(BaseModel):
    execution: Literal["auto", "inline", "distributed"] = "auto"


class AutopilotUpdate(BaseModel):
    enabled: bool
    min_confidence: float | None = Field(default=None, ge=0.5, le=0.99)
    heal_existing: bool = False


class AlertConfigUpdate(BaseModel):
    webhook_url: str | None = Field(default=None, max_length=500)
    notify_on_failure: bool | None = None
    notify_on_escalate: bool | None = None
    notify_on_auto_heal: bool | None = None


class AssistantQuestion(BaseModel):
    question: str = Field(min_length=2, max_length=500)


class MonitorCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["url", "github_actions"]
    target: str = Field(min_length=1, max_length=500)


class IncidentWebhook(BaseModel):
    app_name: str = Field(default="live-app", min_length=1, max_length=100)
    job_name: str = Field(default="background_job", min_length=1, max_length=120)
    error_type: str = Field(default="RuntimeError", min_length=1, max_length=120)
    error_message: str = Field(min_length=1, max_length=2000)
    context: dict[str, Any] = Field(default_factory=dict)
    retry_url: str | None = Field(default=None, max_length=500)
    retry_method: Literal["POST", "GET"] = "POST"


class ResetRequest(BaseModel):
    include_monitors: bool = False


def _should_use_distributed(execution: Literal["auto", "inline", "distributed"]) -> bool:
    if execution == "inline":
        return False
    if execution == "distributed":
        return True
    return not settings.is_vercel and bool(os.getenv("REDIS_URL", "").strip())


def _sanitize_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in payload.items() if not k.startswith("_")}


def _maybe_notify_alert(
    owner_id: str,
    task: dict[str, Any],
    decision: dict[str, Any] | None = None,
    event_kind: str = "failure",
) -> bool:
    cfg = get_alert_config(owner_id=owner_id)
    webhook_url = cfg["webhook_url"]
    if not webhook_url:
        return False

    should_send = False
    if event_kind == "failure" and cfg["notify_on_failure"]:
        should_send = True
    elif event_kind in {"escalate", "dead_letter"} and cfg["notify_on_escalate"]:
        should_send = True
    elif event_kind == "auto_heal" and cfg["notify_on_auto_heal"]:
        should_send = True

    if not should_send:
        return False

    title = FRIENDLY_TASKS.get(task.get("task_type", ""), task.get("task_type", "Incident"))
    if decision:
        summary = f"{decision.get('reasoning', '')}\n\n{decision.get('postmortem', '')}".strip()
        action = decision.get("action")
        confidence = decision.get("confidence")
    else:
        summary = str(task.get("error_message") or "A monitored task or service reported an issue.")
        action = None
        confidence = None

    ok, _ = send_alert(
        webhook_url=webhook_url,
        title=title,
        summary=summary,
        status=str(task.get("status", "FAILED")),
        action=action,
        confidence=confidence,
        details=f"Task ID: {task.get('id', '')} · Error: {task.get('error_type') or '—'}",
    )
    return ok


def _dispatch_or_run(
    task_id: str,
    task_type: str,
    payload: dict[str, Any],
    execution: Literal["auto", "inline", "distributed"],
    queue: str | None = None,
    inline_worker: str = "inline",
) -> dict[str, Any]:
    target_queue = queue or settings.celery_default_queue
    if _should_use_distributed(execution):
        safe_payload = _sanitize_payload(payload)
        try:
            async_result = dispatch_task(task_id, task_type, safe_payload, queue=target_queue)
            updated = update_task(task_id, status="PENDING", worker=f"celery:{target_queue}") or get_task(task_id) or {}
            updated["queue_id"] = async_result.id
            updated["queue"] = target_queue
            updated["execution_mode"] = "distributed"
            return updated
        except Exception as exc:
            if execution == "distributed":
                logger.error("Failed to dispatch distributed task_id=%s to queue=%s: %s", task_id, target_queue, exc)
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Distributed worker broker is unavailable",
                ) from exc
            logger.warning(
                "Celery dispatch failed for task_id=%s (%s); falling back to inline execution",
                task_id,
                type(exc).__name__,
            )
    result = run_task(task_id, task_type, payload, worker=inline_worker)
    result["execution_mode"] = "inline"
    return result


def _execute_recovery(
    task: dict[str, Any],
    execution: Literal["auto", "inline", "distributed"] = "auto",
    mode: str = "manual",
    min_confidence: float | None = None,
    ai_config: AIConfig | None = None,
) -> dict[str, Any]:
    task_id = task["id"]
    owner_id = task.get("owner_id") or "demo"
    decision = process_failure(task, reuse_existing=True, mode=mode, ai_config=ai_config)
    action = decision["action"]

    if min_confidence is not None and float(decision["confidence"]) < min_confidence:
        logger.info(
            "Autopilot paused recovery for task_id=%s (confidence=%.2f < %.2f)",
            task_id,
            decision["confidence"],
            min_confidence,
        )
        return {"decision": decision, "task": task, "auto_applied": False}

    if action == "RETRY":
        recovered = _dispatch_or_run(
            task_id,
            task["task_type"],
            task["payload"],
            execution,
            queue=settings.celery_default_queue,
        )
    elif action == "RETRY_WITH_FIX":
        payload = dict(task["payload"])
        if task["task_type"] == "data_validation":
            payload["records"] = [
                {**record, "email": record.get("email") or f"recovered-{index}@example.com"}
                for index, record in enumerate(payload.get("records", []))
            ]
        update_task(task_id, payload=payload)
        recovered = _dispatch_or_run(
            task_id,
            task["task_type"],
            payload,
            execution,
            queue=settings.celery_default_queue,
        )
    elif action == "REASSIGN":
        payload = dict(task["payload"])
        if task["task_type"] == "report_generation":
            payload["rows"] = min(int(payload.get("rows", 0)), 50_000)
        update_task(task_id, payload=payload, worker=settings.celery_high_memory_queue)
        recovered = _dispatch_or_run(
            task_id,
            task["task_type"],
            payload,
            execution,
            queue=settings.celery_high_memory_queue,
            inline_worker=settings.celery_high_memory_queue,
        )
    elif action == "DEAD_LETTER":
        recovered = update_task(task_id, status="DEAD_LETTERED", resolved_at=datetime.now(timezone.utc))
        _maybe_notify_alert(owner_id, recovered or task, decision, event_kind="dead_letter")
    else:
        recovered = update_task(task_id, status="ESCALATED", resolved_at=datetime.now(timezone.utc))
        _maybe_notify_alert(owner_id, recovered or task, decision, event_kind="escalate")

    if mode == "autonomous" and recovered and recovered.get("status") == "SUCCESS":
        _maybe_notify_alert(owner_id, recovered, decision, event_kind="auto_heal")

    return {"decision": decision, "task": recovered, "auto_applied": True}


def _run_autopilot_sweep(
    min_confidence: float,
    execution: Literal["auto", "inline", "distributed"] = "auto",
    ai_config: AIConfig | None = None,
    owner_id: str | None = "demo",
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for failure in unresolved_failures(limit=25, undecided_only=True, owner_id=owner_id):
        outcome = _execute_recovery(
            failure,
            execution=execution,
            mode="autonomous",
            min_confidence=min_confidence,
            ai_config=ai_config,
        )
        results.append(outcome)
    return results


def _submit(
    body: TaskSubmit,
    ai_config: AIConfig | None = None,
    transient_payload: dict[str, Any] | None = None,
    owner_id: str = "demo",
) -> dict[str, Any]:
    if body.task_type not in TASKS:
        raise HTTPException(status_code=422, detail=f"Unknown task type: {body.task_type}")
    clean_payload = _sanitize_payload({**TASKS[body.task_type]["defaults"], **body.payload})
    exec_payload = {**clean_payload, **(transient_payload or {})}
    use_distributed = _should_use_distributed(body.execution)
    task = create_task(
        body.task_type,
        clean_payload,
        worker=f"celery:{settings.celery_default_queue}" if use_distributed else "inline",
        owner_id=owner_id,
    )
    result = _dispatch_or_run(task["id"], body.task_type, exec_payload, body.execution)

    # When Autopilot is enabled and an inline task fails, immediately diagnose and self-heal.
    if result.get("status") == "FAILED":
        autopilot = get_autopilot_config(owner_id=owner_id)
        if autopilot["enabled"]:
            outcome = _execute_recovery(
                result,
                execution=body.execution,
                mode="autonomous",
                min_confidence=autopilot["min_confidence"],
                ai_config=ai_config,
            )
            healed_task = outcome["task"] or result
            healed_task["autopilot"] = {
                "triggered": True,
                "auto_applied": outcome["auto_applied"],
                "action": outcome["decision"]["action"],
                "confidence": outcome["decision"]["confidence"],
            }
            return healed_task

    return result


def _run_monitor_check(
    monitor: dict[str, Any],
    ai_config: AIConfig,
    github_token: str = "",
) -> dict[str, Any]:
    owner_id = monitor.get("owner_id") or "demo"
    if monitor["kind"] == "url":
        task = _submit(
            TaskSubmit(task_type="url_health_check", payload={"url": monitor["target"]}, execution="inline"),
            ai_config=ai_config,
            owner_id=owner_id,
        )
    else:
        transient = {"_github_token": github_token} if github_token else None
        task = _submit(
            TaskSubmit(task_type="github_ci_check", payload={"repo": monitor["target"]}, execution="inline"),
            ai_config=ai_config,
            transient_payload=transient,
            owner_id=owner_id,
        )

    if task.get("status") == "SUCCESS":
        res = task.get("result") or {}
        if monitor["kind"] == "url":
            msg = f"Healthy — HTTP {res.get('status_code', 200)} in {res.get('latency_ms', 0)} ms"
        else:
            msg = res.get("message") or f"Healthy — {res.get('workflow', 'CI')} ({res.get('conclusion', 'ok')})"
    else:
        msg = task.get("error_message") or f"Check ended with status {task.get('status')}"
        if not task.get("autopilot"):
            _maybe_notify_alert(owner_id, task, event_kind="failure")

    updated = update_monitor(
        monitor["id"],
        last_status=task.get("status", "FAILED"),
        last_message=msg[:500],
        last_checked_at=datetime.now(timezone.utc),
    )
    return {"monitor": updated, "task": task}


def _public_alert_config(owner_id: str) -> dict[str, Any]:
    cfg = get_alert_config(owner_id=owner_id)
    url = cfg["webhook_url"]
    return {
        "channel": detect_channel(url),
        "webhook_configured": bool(url),
        "webhook_preview": mask_webhook_url(url),
        "notify_on_failure": cfg["notify_on_failure"],
        "notify_on_escalate": cfg["notify_on_escalate"],
        "notify_on_auto_heal": cfg["notify_on_auto_heal"],
    }


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(DASHBOARD / "index.html")


@app.get("/api/auth/config")
def auth_config() -> dict[str, Any]:
    pk = settings.clerk_publishable_key
    return {
        "clerk_enabled": bool(pk),
        "publishable_key": pk,
        "frontend_api": clerk_frontend_api(pk),
        "require_auth": settings.require_auth,
    }


@app.get("/api/health")
def health() -> dict[str, Any]:
    db_ok = check_database_health()
    redis_ok = check_redis_health() if settings.redis_configured else None
    autopilot = get_autopilot_config(owner_id="demo")
    ai_default = settings.resolve_ai_config()
    stats = dashboard_stats(owner_id=None) if db_ok else {"monitors_count": 0}
    return {
        "status": "ok" if db_ok else "degraded",
        "service": settings.app_name,
        "version": app.version,
        "environment": settings.app_env,
        "serverless": settings.is_vercel,
        "clerk_enabled": bool(settings.clerk_publishable_key),
        "ai_mode": ai_default.active_label,
        "ai_provider": ai_default.provider,
        "ai_model": ai_default.model,
        "database": "postgresql" if settings.database_url else "sqlite",
        "database_ok": db_ok,
        "redis_configured": settings.redis_configured,
        "redis_ok": redis_ok,
        "sqs_configured": settings.sqs_configured,
        "autopilot_enabled": autopilot["enabled"],
        "monitors_count": stats.get("monitors_count", 0),
    }


@app.get("/api/ai/providers")
def ai_providers() -> dict[str, Any]:
    active = settings.resolve_ai_config()
    return {
        "active_provider": active.provider,
        "active_model": active.model,
        "providers": list(AI_PROVIDERS.values()),
    }


@app.post("/api/ai/test", dependencies=[Depends(authorize), Depends(rate_limit)])
def ai_test(ai_config: AIConfig = Depends(resolve_request_ai)) -> dict[str, Any]:
    try:
        return test_ai_connection(ai_config)
    except Exception as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not connect to {ai_config.provider} ({ai_config.model}): {exc}",
        ) from exc


@app.get("/api/catalog")
def catalog() -> list[dict[str, Any]]:
    return public_catalog()


@app.get("/api/alerts/config", dependencies=[Depends(authorize)])
def alerts_get(user: dict[str, Any] = Depends(resolve_user)) -> dict[str, Any]:
    return _public_alert_config(user["user_id"])


@app.post("/api/alerts/config", dependencies=[Depends(authorize), Depends(rate_limit)])
def alerts_update(
    body: AlertConfigUpdate,
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    clean_url: str | None = body.webhook_url
    if clean_url is not None and clean_url.strip():
        try:
            clean_url = validate_public_url(clean_url.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid alert webhook URL: {exc}") from exc
    set_alert_config(
        webhook_url=clean_url,
        notify_on_failure=body.notify_on_failure,
        notify_on_escalate=body.notify_on_escalate,
        notify_on_auto_heal=body.notify_on_auto_heal,
        owner_id=user["user_id"],
    )
    return _public_alert_config(user["user_id"])


@app.post("/api/alerts/test", dependencies=[Depends(authorize), Depends(rate_limit)])
def alerts_test(user: dict[str, Any] = Depends(resolve_user)) -> dict[str, Any]:
    cfg = get_alert_config(owner_id=user["user_id"])
    url = cfg["webhook_url"]
    if not url:
        raise HTTPException(status_code=400, detail="Paste and save a Slack, Discord, or webhook URL first.")
    ok, message = send_alert(
        webhook_url=url,
        title="Test Alert Connected",
        summary="AgentPulse is connected! You'll get plain-English alerts here when a live app fails or escalates.",
        status="SUCCESS",
        action="TEST",
        confidence=1.0,
        details=f"Workspace: {user['user_id']}",
    )
    if not ok:
        raise HTTPException(status_code=400, detail=message)
    return {"ok": True, "channel": detect_channel(url), "message": message}


@app.get("/api/autopilot", dependencies=[Depends(authorize)])
def get_autopilot(user: dict[str, Any] = Depends(resolve_user)) -> dict[str, Any]:
    owner_id = user["user_id"]
    cfg = get_autopilot_config(owner_id=owner_id)
    stats = dashboard_stats(owner_id=owner_id)
    return {
        **cfg,
        "autonomous_decisions": stats.get("autonomous_decisions", 0),
    }


@app.post("/api/autopilot", dependencies=[Depends(authorize), Depends(rate_limit)])
def update_autopilot(
    body: AutopilotUpdate,
    ai_config: AIConfig = Depends(resolve_request_ai),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    owner_id = user["user_id"]
    cfg = set_autopilot_config(enabled=body.enabled, min_confidence=body.min_confidence, owner_id=owner_id)
    healed: list[dict[str, Any]] = []
    if cfg["enabled"] and body.heal_existing:
        healed = _run_autopilot_sweep(min_confidence=cfg["min_confidence"], ai_config=ai_config, owner_id=owner_id)
    stats = dashboard_stats(owner_id=owner_id)
    return {
        **cfg,
        "autonomous_decisions": stats.get("autonomous_decisions", 0),
        "healed_now": len([item for item in healed if item["auto_applied"]]),
    }


@app.post("/api/assistant/ask", dependencies=[Depends(authorize), Depends(rate_limit)])
def assistant_ask(
    body: AssistantQuestion,
    ai_config: AIConfig = Depends(resolve_request_ai),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    owner_id = user["user_id"]
    snapshot = {
        "stats": dashboard_stats(owner_id=owner_id),
        "autopilot": get_autopilot_config(owner_id=owner_id),
        "monitors": list_monitors(limit=20, owner_id=owner_id),
        "recent_tasks": list_tasks(limit=15, owner_id=owner_id),
        "recent_decisions": list_decisions(limit=15, owner_id=owner_id),
    }
    response = ask_assistant(body.question, snapshot, ai_config=ai_config)
    return {
        "question": body.question,
        **response,
    }


@app.get("/api/monitors", dependencies=[Depends(authorize)])
def monitors_list(
    limit: int = Query(50, le=100),
    user: dict[str, Any] = Depends(resolve_user),
) -> list[dict[str, Any]]:
    return list_monitors(limit, owner_id=user["user_id"])


@app.post("/api/monitors", dependencies=[Depends(authorize), Depends(rate_limit)])
def monitors_create(
    body: MonitorCreate,
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    try:
        safe_target = (
            validate_public_url(body.target) if body.kind == "url" else validate_github_repo(body.target)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return create_monitor(name=body.name, kind=body.kind, target=safe_target, owner_id=user["user_id"])


@app.delete("/api/monitors/{monitor_id}", dependencies=[Depends(authorize)])
def monitors_delete(
    monitor_id: str,
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    if not delete_monitor(monitor_id, owner_id=user["user_id"]):
        raise HTTPException(status_code=404, detail="Monitor not found")
    return {"deleted": True, "id": monitor_id}


@app.post("/api/monitors/{monitor_id}/check", dependencies=[Depends(authorize), Depends(rate_limit)])
def monitors_check(
    monitor_id: str,
    ai_config: AIConfig = Depends(resolve_request_ai),
    x_github_token: str | None = Header(default=None),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    monitor = get_monitor(monitor_id, owner_id=user["user_id"])
    if not monitor:
        raise HTTPException(status_code=404, detail="Monitor not found")
    return _run_monitor_check(monitor, ai_config=ai_config, github_token=(x_github_token or "").strip())


@app.post("/api/monitors/check-all", dependencies=[Depends(authorize), Depends(rate_limit)])
def monitors_check_all(
    ai_config: AIConfig = Depends(resolve_request_ai),
    x_github_token: str | None = Header(default=None),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    token = (x_github_token or "").strip()
    results = [
        _run_monitor_check(m, ai_config=ai_config, github_token=token)
        for m in list_monitors(limit=20, owner_id=user["user_id"])
    ]
    return {"checked": len(results), "results": results}


@app.post("/api/webhooks/incident", dependencies=[Depends(authorize), Depends(rate_limit)])
def ingest_incident(
    body: IncidentWebhook,
    ai_config: AIConfig = Depends(resolve_request_ai),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    owner_id = user["user_id"]
    safe_retry_url = ""
    if body.retry_url and body.retry_url.strip():
        try:
            safe_retry_url = validate_public_url(body.retry_url.strip())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=f"Invalid retry_url: {exc}") from exc

    payload = {
        "app_name": body.app_name,
        "job_name": body.job_name,
        "context": body.context,
        "error_message": body.error_message,
        "retry_url": safe_retry_url,
        "retry_method": body.retry_method,
    }
    task = create_task(
        task_type="external_incident",
        payload=payload,
        worker=f"webhook:{body.app_name}"[:128],
        owner_id=owner_id,
        status="FAILED",
        attempts=1,
        error_type=body.error_type,
        error_message=f"[{body.app_name}/{body.job_name}] {body.error_message}",
    )

    autopilot = get_autopilot_config(owner_id=owner_id)
    if autopilot["enabled"]:
        outcome = _execute_recovery(
            task,
            execution="inline",
            mode="autonomous",
            min_confidence=autopilot["min_confidence"],
            ai_config=ai_config,
        )
        decision = outcome["decision"]
        final_task = outcome["task"] or task
        auto_applied = outcome["auto_applied"]
        alert_sent = False
        if not auto_applied:
            alert_sent = _maybe_notify_alert(owner_id, final_task, decision, event_kind="failure")
    else:
        decision = process_failure(task, mode="manual", ai_config=ai_config)
        final_task = task
        auto_applied = False
        event_kind = (
            "escalate"
            if decision["action"] == "ESCALATE"
            else "dead_letter"
            if decision["action"] == "DEAD_LETTER"
            else "failure"
        )
        alert_sent = _maybe_notify_alert(owner_id, final_task, decision, event_kind=event_kind)

    return {
        "task": final_task,
        "decision": decision,
        "auto_applied": auto_applied,
        "alert_sent": alert_sent,
    }


@app.post("/api/demo/reset", dependencies=[Depends(authorize), Depends(rate_limit)])
def demo_reset(
    body: ResetRequest | None = Body(default=None),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    include_monitors = bool(body.include_monitors) if body else False
    return reset_workspace(owner_id=user["user_id"], include_monitors=include_monitors)


@app.post("/api/cron/check-monitors")
@app.get("/api/cron/check-monitors", include_in_schema=False)
def cron_check_monitors(authorization: str | None = Header(default=None)) -> dict[str, Any]:
    if settings.cron_secret:
        expected = f"Bearer {settings.cron_secret}"
        if not hmac.compare_digest(authorization or "", expected):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid CRON_SECRET")
    elif settings.app_env == "production":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Set CRON_SECRET in production to authorize scheduled monitor checks.",
        )

    ai_config = settings.resolve_ai_config()
    monitors = list_monitors(limit=100, owner_id=None)
    failed = 0
    for monitor in monitors:
        res = _run_monitor_check(monitor, ai_config=ai_config)
        if res["task"].get("status") != "SUCCESS":
            failed += 1
    return {"checked": len(monitors), "failed": failed}


@app.post("/api/tasks/submit", dependencies=[Depends(authorize), Depends(rate_limit)])
def submit_task(
    body: TaskSubmit,
    ai_config: AIConfig = Depends(resolve_request_ai),
    x_github_token: str | None = Header(default=None),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    transient = {"_github_token": x_github_token.strip()} if x_github_token and x_github_token.strip() else None
    return _submit(body, ai_config=ai_config, transient_payload=transient, owner_id=user["user_id"])


@app.post("/api/tasks/batch", dependencies=[Depends(authorize), Depends(rate_limit)])
def submit_batch(
    body: BatchSubmit,
    ai_config: AIConfig = Depends(resolve_request_ai),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    return {"tasks": [_submit(item, ai_config=ai_config, owner_id=user["user_id"]) for item in body.tasks]}


@app.get("/api/tasks", dependencies=[Depends(authorize)])
def tasks(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(50, le=200),
    user: dict[str, Any] = Depends(resolve_user),
) -> list[dict[str, Any]]:
    return list_tasks(status_filter, limit, owner_id=user["user_id"])


@app.get("/api/tasks/{task_id}", dependencies=[Depends(authorize)])
def task_detail(
    task_id: str,
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    task = get_task(task_id, owner_id=user["user_id"])
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.get("/api/failures", dependencies=[Depends(authorize)])
def failures(
    limit: int = Query(100, le=200),
    user: dict[str, Any] = Depends(resolve_user),
) -> list[dict[str, Any]]:
    return unresolved_failures(limit, owner_id=user["user_id"])


@app.post("/api/agent/run", dependencies=[Depends(authorize), Depends(rate_limit)])
def run_agent(
    ai_config: AIConfig = Depends(resolve_request_ai),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    pending_diagnosis = unresolved_failures(undecided_only=True, owner_id=user["user_id"])
    decisions = [process_failure(task, mode="manual", ai_config=ai_config) for task in pending_diagnosis]
    return {"processed": len(decisions), "decisions": decisions}


@app.post("/api/tasks/{task_id}/recover", dependencies=[Depends(authorize), Depends(rate_limit)])
def recover(
    task_id: str,
    body: RecoverRequest | None = Body(default=None),
    ai_config: AIConfig = Depends(resolve_request_ai),
    user: dict[str, Any] = Depends(resolve_user),
) -> dict[str, Any]:
    task = get_task(task_id, owner_id=user["user_id"])
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task["status"] != "FAILED":
        raise HTTPException(status_code=409, detail="Only failed tasks can be recovered")

    execution: Literal["auto", "inline", "distributed"] = body.execution if body else "auto"
    outcome = _execute_recovery(task, execution=execution, mode="manual", ai_config=ai_config)
    return {"decision": outcome["decision"], "task": outcome["task"]}


@app.get("/api/decisions", dependencies=[Depends(authorize)])
def decisions(
    limit: int = Query(100, le=200),
    user: dict[str, Any] = Depends(resolve_user),
) -> list[dict[str, Any]]:
    return list_decisions(limit, owner_id=user["user_id"])


@app.get("/api/dashboard", dependencies=[Depends(authorize)])
def dashboard(user: dict[str, Any] = Depends(resolve_user)) -> dict[str, Any]:
    return dashboard_stats(owner_id=user["user_id"])


# Compatibility endpoints from the original brief.
app.add_api_route("/dashboard", dashboard, methods=["GET"], include_in_schema=False)
app.add_api_route("/failures", failures, methods=["GET"], include_in_schema=False)
app.add_api_route("/decisions", decisions, methods=["GET"], include_in_schema=False)
app.add_api_route("/tasks/submit", submit_task, methods=["POST"], include_in_schema=False)
app.add_api_route("/tasks/batch", submit_batch, methods=["POST"], include_in_schema=False)
app.add_api_route("/agent/run", run_agent, methods=["POST"], include_in_schema=False)
