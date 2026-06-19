import os

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["PUBLIC_DEMO"] = "false"

from fastapi.testclient import TestClient

from main import app

client = TestClient(app)


def test_health_and_catalog():
    assert client.get("/api/health").status_code == 200
    response = client.get("/api/catalog")
    assert response.status_code == 200
    assert len(response.json()) >= 5


def test_failure_diagnosis_and_recovery():
    response = client.post(
        "/api/tasks/submit",
        json={"task_type": "network_sync", "payload": {"succeed_after": 2}, "execution": "inline"},
    )
    assert response.status_code == 200
    task = response.json()
    assert task["status"] == "FAILED"

    decision_response = client.post("/api/agent/run")
    assert decision_response.status_code == 200
    assert decision_response.json()["processed"] >= 1
    assert decision_response.json()["decisions"][0]["action"] == "RETRY"

    recovery = client.post(f"/api/tasks/{task['id']}/recover")
    assert recovery.status_code == 200
    assert recovery.json()["task"]["status"] == "SUCCESS"


def test_rejects_unknown_task_type():
    response = client.post("/api/tasks/submit", json={"task_type": "shell", "payload": {}})
    assert response.status_code == 422

