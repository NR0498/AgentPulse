from __future__ import annotations

import hashlib
import time
from typing import Any, Callable


class TaskExecutionError(RuntimeError):
    pass


def _network_sync(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    endpoint = str(payload.get("endpoint", "inventory-api"))
    if payload.get("simulate_failure", True) and attempt < int(payload.get("succeed_after", 2)):
        raise TimeoutError(f"Connection to {endpoint} timed out after 10 seconds")
    return {"endpoint": endpoint, "records_synced": int(payload.get("records", 128))}


def _data_validation(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    records = payload.get("records", [{"id": 1, "email": "valid@example.com"}])
    invalid = [index for index, item in enumerate(records) if not item.get("email")]
    if invalid:
        raise ValueError(f"Schema validation failed: missing email at rows {invalid}")
    return {"validated": len(records), "invalid": 0}


def _report_generation(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    rows = int(payload.get("rows", 500))
    if rows > 50_000:
        raise MemoryError(f"Report dataset contains {rows} rows; worker memory limit exceeded")
    digest = hashlib.sha256(str(payload).encode()).hexdigest()[:12]
    return {"report_id": f"rpt_{digest}", "rows": rows, "format": payload.get("format", "pdf")}


def _flaky_api(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    failures = int(payload.get("failures_before_success", 1))
    if attempt <= failures:
        raise ConnectionError("Upstream returned 503 Service Unavailable")
    return {"provider": payload.get("provider", "payments"), "status": "accepted"}


def _clean_dataset(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    rows = int(payload.get("rows", 1000))
    if payload.get("source_corrupt", False):
        raise TaskExecutionError("Input archive has an invalid checksum and cannot be repaired")
    return {"rows_processed": rows, "duplicates_removed": max(1, rows // 20)}


TASKS: dict[str, dict[str, Any]] = {
    "network_sync": {
        "label": "Network sync",
        "description": "Sync records from a downstream service; demonstrates transient timeouts.",
        "handler": _network_sync,
        "defaults": {"endpoint": "inventory-api", "records": 128, "simulate_failure": True, "succeed_after": 2},
    },
    "data_validation": {
        "label": "Data validation",
        "description": "Validate structured records; demonstrates permanent input failures.",
        "handler": _data_validation,
        "defaults": {"records": [{"id": 1, "email": ""}]},
    },
    "report_generation": {
        "label": "Report generation",
        "description": "Generate a report; demonstrates worker resource exhaustion.",
        "handler": _report_generation,
        "defaults": {"rows": 75000, "format": "pdf"},
    },
    "flaky_api": {
        "label": "Flaky API call",
        "description": "Call an unreliable upstream service and recover after retries.",
        "handler": _flaky_api,
        "defaults": {"provider": "payments", "failures_before_success": 1},
    },
    "clean_dataset": {
        "label": "Dataset cleanup",
        "description": "Clean imported data; demonstrates unrecoverable corruption.",
        "handler": _clean_dataset,
        "defaults": {"rows": 1000, "source_corrupt": True},
    },
}


def public_catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": key,
            "label": value["label"],
            "description": value["description"],
            "defaults": value["defaults"],
        }
        for key, value in TASKS.items()
    ]


def execute(task_type: str, payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    task = TASKS.get(task_type)
    if not task:
        raise ValueError(f"Unsupported task type: {task_type}")
    time.sleep(min(float(payload.get("delay_seconds", 0)), 1.5))
    handler: Callable[[dict[str, Any], int], dict[str, Any]] = task["handler"]
    return handler(payload, attempt)

