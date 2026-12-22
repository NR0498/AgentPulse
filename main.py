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

from agent import ask_assistant, process_failure
from config import settings
from database import (
    check_database_health,
    create_task,
    dashboard_stats,
    get_autopilot_config,
    get_task,
    init,
    list_decisions,
    list_tasks,
    set_autopilot_config,
    unresolved_failures,
    update_task,
)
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
            cfg = get_autopilot_config()
            if not cfg["enabled"]:
                continue
            healed = _run_autopilot_sweep(min_confidence=cfg["min_confidence"])
            if healed:
                logger.info("Autopilot watchdog processed %d failure(s)", len(healed))
        except Exception as exc:
            logger.warning("Autopilot watchdog error: %s", exc)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    if not settings.skip_auto_init:
        init()
    logger.info(
        "AgentPulse starting env=%s ai_mode=%s database=%s redis_configured=%s sqs_configured=%s",
        settings.app_env,
        "anthropic" if settings.anthropic_api_key else "policy-engine",
        "postgresql" if settings.database_url else "sqlite",
        settings.redis_configured,
        settings.sqs_configured,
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
    description="Self-healing distributed task orchestration with Autopilot recovery and AI Ops Assistant.",
    version="1.2.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Key"],
)

ROOT = Path(__file__).resolve().parent
DASHBOARD = ROOT / "dashboard"
if DASHBOARD.exists():
    app.mount("/assets", StaticFiles(directory=DASHBOARD / "assets"), name="assets")

RATE_LIMIT_MAX_REQUESTS = 60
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


class AssistantQuestion(BaseModel):
    question: str = Field(min_length=2, max_length=500)


def _should_use_distributed(execution: Literal["auto", "inline", "distributed"]) -> bool:
    if execution == "inline":
        return False
    if execution == "distributed":
        return True
    return not settings.is_vercel and bool(os.getenv("REDIS_URL", "").strip())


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
        try:
            async_result = dispatch_task(task_id, task_type, payload, queue=target_queue)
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
) -> dict[str, Any]:
    task_id = task["id"]
    decision = process_failure(task, reuse_existing=True, mode=mode)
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
    else:
        recovered = update_task(task_id, status="ESCALATED", resolved_at=datetime.now(timezone.utc))

    return {"decision": decision, "task": recovered, "auto_applied": True}


def _run_autopilot_sweep(
    min_confidence: float,
    execution: Literal["auto", "inline", "distributed"] = "auto",
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for failure in unresolved_failures(limit=25, undecided_only=True):
        outcome = _execute_recovery(
            failure,
            execution=execution,
            mode="autonomous",
            min_confidence=min_confidence,
        )
        results.append(outcome)
    return results


def _submit(body: TaskSubmit) -> dict[str, Any]:
    if body.task_type not in TASKS:
        raise HTTPException(status_code=422, detail=f"Unknown task type: {body.task_type}")
    payload = {**TASKS[body.task_type]["defaults"], **body.payload}
    use_distributed = _should_use_distributed(body.execution)
    task = create_task(
        body.task_type,
        payload,
        worker=f"celery:{settings.celery_default_queue}" if use_distributed else "inline",
    )
    result = _dispatch_or_run(task["id"], body.task_type, payload, body.execution)

    # When Autopilot is enabled and an inline task fails, immediately diagnose and self-heal.
    if result.get("status") == "FAILED":
        autopilot = get_autopilot_config()
        if autopilot["enabled"]:
            outcome = _execute_recovery(
                result,
                execution=body.execution,
                mode="autonomous",
                min_confidence=autopilot["min_confidence"],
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


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(DASHBOARD / "index.html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    db_ok = check_database_health()
    redis_ok = check_redis_health() if settings.redis_configured else None
    autopilot = get_autopilot_config()
    return {
        "status": "ok" if db_ok else "degraded",
        "service": settings.app_name,
        "version": app.version,
        "environment": settings.app_env,
        "serverless": settings.is_vercel,
        "ai_mode": "anthropic" if settings.anthropic_api_key else "policy-engine",
        "database": "postgresql" if settings.database_url else "sqlite",
        "database_ok": db_ok,
        "redis_configured": settings.redis_configured,
        "redis_ok": redis_ok,
        "sqs_configured": settings.sqs_configured,
        "autopilot_enabled": autopilot["enabled"],
    }


@app.get("/api/catalog")
def catalog() -> list[dict[str, Any]]:
    return public_catalog()


@app.get("/api/autopilot", dependencies=[Depends(authorize)])
def get_autopilot() -> dict[str, Any]:
    cfg = get_autopilot_config()
    stats = dashboard_stats()
    return {
        **cfg,
        "autonomous_decisions": stats.get("autonomous_decisions", 0),
    }


@app.post("/api/autopilot", dependencies=[Depends(authorize), Depends(rate_limit)])
def update_autopilot(body: AutopilotUpdate) -> dict[str, Any]:
    cfg = set_autopilot_config(enabled=body.enabled, min_confidence=body.min_confidence)
    healed: list[dict[str, Any]] = []
    if cfg["enabled"] and body.heal_existing:
        healed = _run_autopilot_sweep(min_confidence=cfg["min_confidence"])
    stats = dashboard_stats()
    return {
        **cfg,
        "autonomous_decisions": stats.get("autonomous_decisions", 0),
        "healed_now": len([item for item in healed if item["auto_applied"]]),
    }


@app.post("/api/assistant/ask", dependencies=[Depends(authorize), Depends(rate_limit)])
def assistant_ask(body: AssistantQuestion) -> dict[str, Any]:
    snapshot = {
        "stats": dashboard_stats(),
        "autopilot": get_autopilot_config(),
        "recent_tasks": list_tasks(limit=15),
        "recent_decisions": list_decisions(limit=15),
    }
    response = ask_assistant(body.question, snapshot)
    return {
        "question": body.question,
        **response,
    }


@app.post("/api/tasks/submit", dependencies=[Depends(authorize), Depends(rate_limit)])
def submit_task(body: TaskSubmit) -> dict[str, Any]:
    return _submit(body)


@app.post("/api/tasks/batch", dependencies=[Depends(authorize), Depends(rate_limit)])
def submit_batch(body: BatchSubmit) -> dict[str, Any]:
    return {"tasks": [_submit(item) for item in body.tasks]}


@app.get("/api/tasks", dependencies=[Depends(authorize)])
def tasks(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(50, le=200),
) -> list[dict[str, Any]]:
    return list_tasks(status_filter, limit)


@app.get("/api/tasks/{task_id}", dependencies=[Depends(authorize)])
def task_detail(task_id: str) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@app.get("/api/failures", dependencies=[Depends(authorize)])
def failures(limit: int = Query(100, le=200)) -> list[dict[str, Any]]:
    return unresolved_failures(limit)


@app.post("/api/agent/run", dependencies=[Depends(authorize), Depends(rate_limit)])
def run_agent() -> dict[str, Any]:
    pending_diagnosis = unresolved_failures(undecided_only=True)
    decisions = [process_failure(task, mode="manual") for task in pending_diagnosis]
    return {"processed": len(decisions), "decisions": decisions}


@app.post("/api/tasks/{task_id}/recover", dependencies=[Depends(authorize), Depends(rate_limit)])
def recover(task_id: str, body: RecoverRequest | None = Body(default=None)) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task["status"] != "FAILED":
        raise HTTPException(status_code=409, detail="Only failed tasks can be recovered")

    execution: Literal["auto", "inline", "distributed"] = body.execution if body else "auto"
    outcome = _execute_recovery(task, execution=execution, mode="manual")
    return {"decision": outcome["decision"], "task": outcome["task"]}


@app.get("/api/decisions", dependencies=[Depends(authorize)])
def decisions(limit: int = Query(100, le=200)) -> list[dict[str, Any]]:
    return list_decisions(limit)


@app.get("/api/dashboard", dependencies=[Depends(authorize)])
def dashboard() -> dict[str, Any]:
    return dashboard_stats()


# Compatibility endpoints from the original brief.
app.add_api_route("/dashboard", dashboard, methods=["GET"], include_in_schema=False)
app.add_api_route("/failures", failures, methods=["GET"], include_in_schema=False)
app.add_api_route("/decisions", decisions, methods=["GET"], include_in_schema=False)
app.add_api_route("/tasks/submit", submit_task, methods=["POST"], include_in_schema=False)
app.add_api_route("/tasks/batch", submit_batch, methods=["POST"], include_in_schema=False)
app.add_api_route("/agent/run", run_agent, methods=["POST"], include_in_schema=False)
