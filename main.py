from __future__ import annotations

import os
import time
from collections import defaultdict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from agent import process_failure
from config import settings
from database import (
    create_task,
    dashboard_stats,
    get_task,
    list_decisions,
    list_tasks,
    unresolved_failures,
    update_task,
)
from task_catalog import TASKS, public_catalog
from workers import execute_task, run_task

app = FastAPI(
    title="AgentPulse API",
    description="Self-healing distributed task orchestration with explainable recovery decisions.",
    version="1.0.0",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if settings.public_demo else [],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "X-API-Key"],
)

ROOT = Path(__file__).resolve().parent
DASHBOARD = ROOT / "dashboard"
if DASHBOARD.exists():
    app.mount("/assets", StaticFiles(directory=DASHBOARD / "assets"), name="assets")

request_log: dict[str, deque[float]] = defaultdict(deque)


def authorize(x_api_key: str | None = Header(default=None)) -> None:
    if settings.api_key and x_api_key != settings.api_key:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")


def rate_limit(request: Request) -> None:
    if not settings.public_demo:
        return
    key = request.client.host if request.client else "unknown"
    now = time.time()
    window = request_log[key]
    while window and window[0] < now - 60:
        window.popleft()
    if len(window) >= 40:
        raise HTTPException(status_code=429, detail="Demo rate limit exceeded; retry in one minute")
    window.append(now)


class TaskSubmit(BaseModel):
    task_type: str
    payload: dict[str, Any] = Field(default_factory=dict)
    execution: Literal["auto", "inline", "distributed"] = "auto"


class BatchSubmit(BaseModel):
    tasks: list[TaskSubmit] = Field(min_length=1, max_length=20)


def _submit(body: TaskSubmit) -> dict[str, Any]:
    if body.task_type not in TASKS:
        raise HTTPException(status_code=422, detail=f"Unknown task type: {body.task_type}")
    payload = {**TASKS[body.task_type]["defaults"], **body.payload}
    use_distributed = body.execution == "distributed" or (
        body.execution == "auto" and not settings.is_vercel and os.getenv("REDIS_URL")
    )
    task = create_task(body.task_type, payload, worker="celery" if use_distributed else "inline")
    if use_distributed:
        try:
            async_result = execute_task.delay(task["id"], body.task_type, payload)
            task["queue_id"] = async_result.id
            task["execution_mode"] = "distributed"
            return task
        except Exception:
            pass
    result = run_task(task["id"], body.task_type, payload)
    result["execution_mode"] = "inline"
    return result


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(DASHBOARD / "index.html")


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": settings.app_name,
        "environment": settings.app_env,
        "serverless": settings.is_vercel,
        "ai_mode": "anthropic" if settings.anthropic_api_key else "policy-engine",
        "database": "postgresql" if settings.database_url else "sqlite",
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
def tasks(status_filter: str | None = Query(default=None, alias="status"), limit: int = Query(50, le=200)) -> list[dict[str, Any]]:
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
    decisions = [process_failure(task) for task in unresolved_failures()]
    return {"processed": len(decisions), "decisions": decisions}


@app.post("/api/tasks/{task_id}/recover", dependencies=[Depends(authorize), Depends(rate_limit)])
def recover(task_id: str) -> dict[str, Any]:
    task = get_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if task["status"] != "FAILED":
        raise HTTPException(status_code=409, detail="Only failed tasks can be recovered")
    decision = process_failure(task)
    action = decision["action"]
    if action == "RETRY":
        recovered = run_task(task_id, task["task_type"], task["payload"])
    elif action == "RETRY_WITH_FIX":
        payload = dict(task["payload"])
        if task["task_type"] == "data_validation":
            payload["records"] = [
                {**record, "email": record.get("email") or f"recovered-{index}@example.com"}
                for index, record in enumerate(payload.get("records", []))
            ]
        update_task(task_id, payload=payload)
        recovered = run_task(task_id, task["task_type"], payload)
    elif action == "REASSIGN":
        payload = dict(task["payload"])
        if task["task_type"] == "report_generation":
            payload["rows"] = min(int(payload.get("rows", 0)), 50_000)
        update_task(task_id, payload=payload, worker="high-memory")
        recovered = run_task(task_id, task["task_type"], payload, worker="high-memory")
    else:
        recovered = update_task(task_id, status="RESOLVED", resolved_at=datetime.now(timezone.utc))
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
