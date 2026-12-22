from __future__ import annotations

import hmac
import logging
import os
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Literal

import redis
from fastapi import Body, Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agent import process_failure
from config import settings
from database import (
    check_database_health,
    create_task,
    dashboard_stats,
    get_task,
    init,
    list_decisions,
    list_tasks,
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
    yield


app = FastAPI(
    title="AgentPulse API",
    description="Self-healing distributed task orchestration with explainable recovery decisions.",
    version="1.1.0",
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

RATE_LIMIT_MAX_REQUESTS = 40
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
    return _dispatch_or_run(task["id"], body.task_type, payload, body.execution)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(DASHBOARD / "index.html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    db_ok = check_database_health()
    redis_ok = check_redis_health() if settings.redis_configured else None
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
    }


@app.get("/api/catalog")
def catalog() -> list[dict[str, Any]]:
    return public_catalog()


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
    decisions = [process_failure(task) for task in pending_diagnosis]
    return {"processed": len(decisions), "decisions": decisions}


@app.post("/api/tasks/{task_id}/recover", dependencies=[Depends(authorize), Depends(rate_limit)])
def recover(task_id: str, body: RecoverRequest | None = Body(default=None)) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task["status"] != "FAILED":
        raise HTTPException(status_code=409, detail="Only failed tasks can be recovered")

    execution: Literal["auto", "inline", "distributed"] = body.execution if body else "auto"
    decision = process_failure(task, reuse_existing=True)
    action = decision["action"]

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

    return {"decision": decision, "task": recovered}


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
