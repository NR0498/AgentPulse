import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["PUBLIC_DEMO"] = "false"

from fastapi.testclient import TestClient

import agent
import main
from config import ensure_sqlite_parent_dir, normalize_database_url
from database import list_decisions

client = TestClient(main.app)


def test_health_and_catalog():
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["database_ok"] is True
    assert body["ai_mode"] == "policy-engine"

    response = client.get("/api/catalog")
    assert response.status_code == 200
    assert len(response.json()) >= 5


def test_failure_diagnosis_idempotency_and_retry_recovery():
    response = client.post(
        "/api/tasks/submit",
        json={"task_type": "network_sync", "payload": {"succeed_after": 2}, "execution": "inline"},
    )
    assert response.status_code == 200
    task = response.json()
    assert task["status"] == "FAILED"

    before_count = len(list_decisions(limit=500))

    first_run = client.post("/api/agent/run")
    assert first_run.status_code == 200
    assert first_run.json()["processed"] >= 1
    matching = [d for d in first_run.json()["decisions"] if d["task_id"] == task["id"]]
    assert len(matching) == 1
    assert matching[0]["action"] == "RETRY"

    # Re-running the agent for the same failure attempt must not create duplicate decisions.
    second_run = client.post("/api/agent/run")
    assert second_run.status_code == 200
    assert second_run.json()["processed"] == 0

    # Recovery should reuse the existing decision for this attempt and succeed on retry.
    recovery = client.post(f"/api/tasks/{task['id']}/recover", json={"execution": "inline"})
    assert recovery.status_code == 200
    assert recovery.json()["decision"]["id"] == matching[0]["id"]
    assert recovery.json()["task"]["status"] == "SUCCESS"
    assert len(list_decisions(limit=500)) == before_count + first_run.json()["processed"]


def test_retry_with_fix_recovery():
    response = client.post(
        "/api/tasks/submit",
        json={"task_type": "data_validation", "payload": {"records": [{"id": 1, "email": ""}]}, "execution": "inline"},
    )
    assert response.status_code == 200
    task = response.json()
    assert task["status"] == "FAILED"

    recovery = client.post(f"/api/tasks/{task['id']}/recover", json={"execution": "inline"})
    assert recovery.status_code == 200
    assert recovery.json()["decision"]["action"] == "RETRY_WITH_FIX"
    assert recovery.json()["task"]["status"] == "SUCCESS"


def test_reassign_recovery_inline_and_distributed():
    response = client.post(
        "/api/tasks/submit",
        json={"task_type": "report_generation", "payload": {"rows": 75000}, "execution": "inline"},
    )
    assert response.status_code == 200
    task = response.json()
    assert task["status"] == "FAILED"

    recovery = client.post(f"/api/tasks/{task['id']}/recover", json={"execution": "inline"})
    assert recovery.status_code == 200
    assert recovery.json()["decision"]["action"] == "REASSIGN"
    assert recovery.json()["task"]["status"] == "SUCCESS"
    assert recovery.json()["task"]["worker"] == "high-memory"

    # Verify distributed REASSIGN routes explicitly to the high-memory Celery queue.
    dist_task = client.post(
        "/api/tasks/submit",
        json={"task_type": "report_generation", "payload": {"rows": 80000}, "execution": "inline"},
    ).json()
    with patch.object(main, "dispatch_task", return_value=SimpleNamespace(id="celery-job-123")) as mock_dispatch:
        dist_recovery = client.post(f"/api/tasks/{dist_task['id']}/recover", json={"execution": "distributed"})
    assert dist_recovery.status_code == 200
    assert dist_recovery.json()["task"]["execution_mode"] == "distributed"
    assert dist_recovery.json()["task"]["queue"] == "high-memory"
    mock_dispatch.assert_called_once()
    assert mock_dispatch.call_args.kwargs["queue"] == "high-memory"


def test_dead_letter_and_escalate_terminal_statuses():
    dlq_task = client.post(
        "/api/tasks/submit",
        json={"task_type": "clean_dataset", "payload": {"source_corrupt": True}, "execution": "inline"},
    ).json()
    assert dlq_task["status"] == "FAILED"
    dlq_recovery = client.post(f"/api/tasks/{dlq_task['id']}/recover")
    assert dlq_recovery.status_code == 200
    assert dlq_recovery.json()["decision"]["action"] == "DEAD_LETTER"
    assert dlq_recovery.json()["task"]["status"] == "DEAD_LETTERED"

    # A transient task failing 3+ times should escalate on recovery.
    esc_task = client.post(
        "/api/tasks/submit",
        json={"task_type": "flaky_api", "payload": {"failures_before_success": 10}, "execution": "inline"},
    ).json()
    for _ in range(2):
        step = client.post(f"/api/tasks/{esc_task['id']}/recover", json={"execution": "inline"}).json()
        assert step["decision"]["action"] == "RETRY"
        assert step["task"]["status"] == "FAILED"
    final_step = client.post(f"/api/tasks/{esc_task['id']}/recover", json={"execution": "inline"}).json()
    assert final_step["decision"]["action"] == "ESCALATE"
    assert final_step["task"]["status"] == "ESCALATED"


def test_explicit_distributed_returns_503_when_broker_unavailable():
    with patch.object(main, "dispatch_task", side_effect=ConnectionError("Redis offline")):
        response = client.post(
            "/api/tasks/submit",
            json={"task_type": "network_sync", "payload": {}, "execution": "distributed"},
        )
    assert response.status_code == 503


def test_api_key_authorization():
    with patch.object(main, "settings", SimpleNamespace(**{**main.settings.__dict__, "api_key": "secret-token"})):
        denied = client.get("/api/tasks")
        assert denied.status_code == 401
        wrong = client.get("/api/tasks", headers={"X-API-Key": "wrong"})
        assert wrong.status_code == 401
        allowed = client.get("/api/tasks", headers={"X-API-Key": "secret-token"})
        assert allowed.status_code == 200


def test_normalize_database_url(tmp_path):
    assert normalize_database_url("postgres://u:p@host/db") == "postgresql+psycopg://u:p@host/db"
    assert normalize_database_url("postgresql://u:p@host/db?sslmode=require") == (
        "postgresql+psycopg://u:p@host/db?sslmode=require"
    )
    assert normalize_database_url("postgresql+psycopg://u:p@host/db") == "postgresql+psycopg://u:p@host/db"
    assert normalize_database_url("sqlite:///data/agentpulse.db") == "sqlite:///data/agentpulse.db"

    nested_db = tmp_path / "fresh_ci_dir" / "ci-smoke.db"
    assert not nested_db.parent.exists()
    url = ensure_sqlite_parent_dir(f"sqlite:///{nested_db.as_posix()}")
    assert url == f"sqlite:///{nested_db.as_posix()}"
    assert nested_db.parent.exists()


def test_llm_decision_validation_and_fallback():
    with pytest.raises(ValueError):
        agent._validate_decision({"action": "DROP_TABLE", "confidence": 0.9, "reasoning": "x", "postmortem": "y"})
    with pytest.raises(ValueError):
        agent._validate_decision({"action": "RETRY", "confidence": 0.9, "reasoning": "", "postmortem": "y"})

    valid = agent._validate_decision(
        {"action": "RETRY", "confidence": 1.5, "reasoning": "Transient error", "postmortem": "Timed out"}
    )
    assert valid["confidence"] == 1.0

    with patch.object(
        agent,
        "settings",
        SimpleNamespace(**{**agent.settings.__dict__, "anthropic_api_key": "test-key"}),
    ), patch.object(agent, "_llm_decision", side_effect=RuntimeError("API unreachable")):
        decision = agent.diagnose(
            {
                "id": "t1",
                "task_type": "network_sync",
                "attempts": 1,
                "error_type": "TimeoutError",
                "error_message": "timed out",
            }
        )
    assert decision["action"] == "RETRY"
    assert decision["source"] == "policy-engine"
    assert "LLM fallback activated" in decision["reasoning"]


def test_autopilot_auto_heals_and_respects_confidence_guardrail():
    # Ensure Autopilot starts off, then turn it on with 85% safety threshold.
    on = client.post("/api/autopilot", json={"enabled": True, "min_confidence": 0.85})
    assert on.status_code == 200
    assert on.json()["enabled"] is True

    try:
        # Submit a failing network_sync task: Autopilot should immediately diagnose and heal it.
        res = client.post(
            "/api/tasks/submit",
            json={"task_type": "network_sync", "payload": {"succeed_after": 2}, "execution": "inline"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "SUCCESS"
        assert body["autopilot"]["triggered"] is True
        assert body["autopilot"]["auto_applied"] is True
        assert body["autopilot"]["action"] == "RETRY"

        # Raise confidence threshold to 99%: a 92%-confident diagnosis must pause for human review.
        strict = client.post("/api/autopilot", json={"enabled": True, "min_confidence": 0.99})
        assert strict.status_code == 200
        paused = client.post(
            "/api/tasks/submit",
            json={"task_type": "network_sync", "payload": {"succeed_after": 2}, "execution": "inline"},
        ).json()
        assert paused["status"] == "FAILED"
        assert paused["autopilot"]["triggered"] is True
        assert paused["autopilot"]["auto_applied"] is False
    finally:
        client.post("/api/autopilot", json={"enabled": False, "min_confidence": 0.85})


def test_ai_ops_assistant_answers_in_plain_english():
    res = client.post(
        "/api/assistant/ask",
        json={"question": "Summarize today's system health for my manager"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["answer"]
    assert isinstance(data["highlights"], list)
    assert data["source"] == "assistant-engine"

    why = client.post("/api/assistant/ask", json={"question": "Why did jobs fail recently?"})
    assert why.status_code == 200
    assert why.json()["answer"]

    ap = client.post("/api/assistant/ask", json={"question": "What has Autopilot fixed automatically?"})
    assert ap.status_code == 200
    assert "Autopilot" in ap.json()["answer"]


def test_rejects_unknown_task_type():
    response = client.post("/api/tasks/submit", json={"task_type": "shell", "payload": {}})
    assert response.status_code == 422
