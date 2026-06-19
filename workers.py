from __future__ import annotations

import os
import socket
import time
from datetime import datetime, timezone
from typing import Any

from celery import Celery

from config import settings
from database import get_task, update_task
from task_catalog import execute

celery_app = Celery("agentpulse", broker=settings.redis_url, backend=settings.redis_url)
celery_app.conf.update(
    task_serializer="json",
    result_serializer="json",
    accept_content=["json"],
    task_track_started=True,
    task_time_limit=60,
    task_soft_time_limit=50,
    worker_prefetch_multiplier=1,
    task_acks_late=True,
    task_always_eager=settings.celery_eager,
)


def run_task(task_id: str, task_type: str, payload: dict[str, Any], worker: str = "inline") -> dict[str, Any]:
    current = get_task(task_id)
    if not current:
        raise ValueError(f"Task {task_id} does not exist")
    attempt = int(current["attempts"]) + 1
    update_task(task_id, status="RUNNING", attempts=attempt, worker=worker)
    started = time.perf_counter()
    try:
        result = execute(task_type, payload, attempt)
        duration = round((time.perf_counter() - started) * 1000, 2)
        return update_task(
            task_id,
            status="SUCCESS",
            result=result,
            error_type=None,
            error_message=None,
            duration_ms=duration,
            resolved_at=datetime.now(timezone.utc),
        ) or {}
    except Exception as exc:
        duration = round((time.perf_counter() - started) * 1000, 2)
        return update_task(
            task_id,
            status="FAILED",
            error_type=type(exc).__name__,
            error_message=str(exc),
            duration_ms=duration,
        ) or {}


@celery_app.task(name="agentpulse.execute", bind=True)
def execute_task(self: Any, task_id: str, task_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    worker = f"{socket.gethostname()}:{os.getpid()}"
    return run_task(task_id, task_type, payload, worker=worker)

