from __future__ import annotations

import logging
import os
import socket
import time
from datetime import datetime, timezone
from typing import Any

import redis
from celery import Celery

from config import settings
from database import get_task, update_task
from task_catalog import execute

logger = logging.getLogger("agentpulse.workers")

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
    task_default_queue=settings.celery_default_queue,
)


def check_redis_health() -> bool:
    try:
        client = redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1)
        return bool(client.ping())
    except Exception as exc:
        logger.debug("Redis health check failed: %s", exc)
        return False


def dispatch_task(
    task_id: str,
    task_type: str,
    payload: dict[str, Any],
    queue: str | None = None,
) -> Any:
    target_queue = queue or settings.celery_default_queue
    return execute_task.apply_async(
        args=(task_id, task_type, payload),
        queue=target_queue,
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
        logger.info(
            "Task succeeded task_id=%s task_type=%s attempt=%s worker=%s duration_ms=%.2f",
            task_id,
            task_type,
            attempt,
            worker,
            duration,
        )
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
        logger.warning(
            "Task failed task_id=%s task_type=%s attempt=%s worker=%s error_type=%s duration_ms=%.2f",
            task_id,
            task_type,
            attempt,
            worker,
            type(exc).__name__,
            duration,
        )
        return update_task(
            task_id,
            status="FAILED",
            error_type=type(exc).__name__,
            error_message=str(exc),
            duration_ms=duration,
        ) or {}


@celery_app.task(name="agentpulse.execute", bind=True)
def execute_task(self: Any, task_id: str, task_type: str, payload: dict[str, Any]) -> dict[str, Any]:
    queue = (self.request.delivery_info or {}).get("routing_key") or settings.celery_default_queue
    worker = f"{queue}@{socket.gethostname()}:{os.getpid()}"
    return run_task(task_id, task_type, payload, worker=worker)
