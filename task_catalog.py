from __future__ import annotations

import hashlib
import time
from typing import Any, Callable

import httpx

from config import settings
from monitors import check_github_actions, check_url_health, validate_public_url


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


def _url_health_check(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    url = str(payload.get("url", "")).strip()
    if not url:
        raise ValueError("Missing 'url' field in payload.")
    expected = payload.get("expected_status")
    expected_int = int(expected) if expected not in (None, "") else None
    timeout_s = float(payload.get("timeout_seconds", 8.0))
    return check_url_health(url, expected_status=expected_int, timeout_seconds=timeout_s)


def _github_ci_check(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    repo = str(payload.get("repo", "")).strip()
    if not repo:
        raise ValueError("Missing 'repo' field (e.g. 'owner/repo') in payload.")
    token = str(payload.get("_github_token", "")).strip() or settings.github_token
    return check_github_actions(repo, github_token=token)


def _external_incident(payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    retry_url = str(payload.get("retry_url") or "").strip()
    method = str(payload.get("retry_method") or "POST").upper()
    if attempt >= 2 and retry_url:
        safe_url = validate_public_url(retry_url)
        timeout = httpx.Timeout(10.0, connect=5.0)
        headers = {"Content-Type": "application/json", "User-Agent": "AgentPulse-Recovery/1.4"}
        try:
            if method == "GET":
                response = httpx.get(safe_url, timeout=timeout, headers=headers)
            else:
                response = httpx.post(
                    safe_url,
                    json={
                        "source": "agentpulse",
                        "attempt": attempt,
                        "app_name": payload.get("app_name"),
                        "job_name": payload.get("job_name"),
                        "context": payload.get("context") or {},
                    },
                    timeout=timeout,
                    headers=headers,
                )
        except httpx.TimeoutException as exc:
            raise TimeoutError(f"Retry callback {safe_url} timed out") from exc
        except httpx.RequestError as exc:
            raise ConnectionError(f"Retry callback {safe_url} failed: {type(exc).__name__}") from exc
        if 200 <= response.status_code < 300:
            return {"retried": True, "retry_url": safe_url, "status_code": response.status_code}
        if response.status_code in {429, 502, 503, 504}:
            raise ConnectionError(f"Retry callback returned HTTP {response.status_code}")
        raise RuntimeError(f"Retry callback returned HTTP {response.status_code}")

    if attempt >= 2 and not retry_url:
        return {"retried": False, "note": "No retry_url supplied; marked recovered for tracking."}
    raise RuntimeError(str(payload.get("error_message") or "External app incident reported"))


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
    "url_health_check": {
        "label": "Live Website / API check",
        "description": "Perform a real HTTP health check on any public URL or API endpoint.",
        "handler": _url_health_check,
        "defaults": {"url": "https://httpbin.org/status/503"},
    },
    "github_ci_check": {
        "label": "GitHub Actions CI check",
        "description": "Inspect the latest GitHub Actions run for any public repository.",
        "handler": _github_ci_check,
        "defaults": {"repo": "NR0498/agentpulse"},
    },
    "external_incident": {
        "label": "Live App Webhook Incident",
        "description": "Incident pushed by any live app via POST /api/webhooks/incident.",
        "handler": _external_incident,
        "defaults": {"app_name": "my-live-app", "job_name": "send_invoice"},
        "hidden_from_catalog": True,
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
        if not value.get("hidden_from_catalog")
    ]


def execute(task_type: str, payload: dict[str, Any], attempt: int) -> dict[str, Any]:
    task = TASKS.get(task_type)
    if not task:
        raise ValueError(f"Unsupported task type: {task_type}")
    time.sleep(min(float(payload.get("delay_seconds", 0)), 1.5))
    handler: Callable[[dict[str, Any], int], dict[str, Any]] = task["handler"]
    return handler(payload, attempt)
