import base64
import json
import os
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

os.environ["DATABASE_URL"] = "sqlite:///:memory:"
os.environ["PUBLIC_DEMO"] = "false"

from fastapi.testclient import TestClient

import agent
import auth
import main
import monitors
import notifications
from config import AIConfig, Settings, ensure_sqlite_parent_dir, normalize_database_url
from database import list_decisions

client = TestClient(main.app)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _int_to_b64url(value: int) -> str:
    byte_len = (value.bit_length() + 7) // 8
    return _b64url(value.to_bytes(byte_len, "big"))


def _make_test_rsa_keypair():
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub_nums = priv.public_key().public_numbers()
    jwk = {
        "kty": "RSA",
        "kid": "test-kid-1",
        "n": _int_to_b64url(pub_nums.n),
        "e": _int_to_b64url(pub_nums.e),
    }
    return priv, jwk


def _sign_jwt(priv, payload: dict, kid: str = "test-kid-1") -> str:
    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    h_b64 = _b64url(json.dumps(header).encode("utf-8"))
    p_b64 = _b64url(json.dumps(payload).encode("utf-8"))
    sig = priv.sign(f"{h_b64}.{p_b64}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    return f"{h_b64}.{p_b64}.{_b64url(sig)}"


def test_health_and_catalog():
    health = client.get("/api/health")
    assert health.status_code == 200
    body = health.json()
    assert body["status"] == "ok"
    assert body["database_ok"] is True
    assert body["ai_mode"] == "free-built-in"

    response = client.get("/api/catalog")
    assert response.status_code == 200
    ids = {item["id"] for item in response.json()}
    assert {"network_sync", "data_validation", "report_generation", "flaky_api", "clean_dataset"}.issubset(ids)
    assert {"url_health_check", "github_ci_check"}.issubset(ids)
    assert "external_incident" not in ids


def test_clerk_auth_config_and_jwt_verification_and_isolation():
    frontend_b64 = _b64url(b"test-app.clerk.accounts.dev$")
    fake_pk = f"pk_test_{frontend_b64}"
    assert auth.clerk_frontend_api(fake_pk) == "test-app.clerk.accounts.dev"
    assert (
        auth.clerk_jwks_endpoint(fake_pk)
        == "https://test-app.clerk.accounts.dev/.well-known/jwks.json"
    )

    priv, jwk = _make_test_rsa_keypair()
    now = int(time.time())
    token_a = _sign_jwt(priv, {"sub": "user_alice", "email": "alice@example.com", "exp": now + 300})
    token_b = _sign_jwt(priv, {"sub": "user_bob", "email": "bob@example.com", "exp": now + 300})
    expired = _sign_jwt(priv, {"sub": "user_old", "exp": now - 120})

    with patch("auth._fetch_jwks", return_value=[jwk]):
        verified = auth.verify_clerk_token(token_a, fake_pk)
        assert verified["user_id"] == "user_alice"
        assert verified["email"] == "alice@example.com"
        with pytest.raises(ValueError, match="expired"):
            auth.verify_clerk_token(expired, fake_pk)
        with pytest.raises(ValueError):
            auth.verify_clerk_token(token_a[:-4] + "AAAA", fake_pk)

    patched_settings = SimpleNamespace(
        **{
            **main.settings.__dict__,
            "clerk_publishable_key": fake_pk,
            "clerk_secret_key": "sk_test_MUST_NEVER_LEAK",
            "require_auth": True,
        }
    )
    with patch.object(main, "settings", patched_settings), patch("auth._fetch_jwks", return_value=[jwk]):
        cfg = client.get("/api/auth/config")
        assert cfg.status_code == 200
        assert cfg.json()["clerk_enabled"] is True
        assert "sk_test_MUST_NEVER_LEAK" not in cfg.text

        # Unauthenticated blocked when REQUIRE_AUTH=true.
        assert client.get("/api/monitors").status_code == 401

        # Alice creates a monitor; Bob must NOT see Alice's monitor.
        alice_hdr = {"Authorization": f"Bearer {token_a}"}
        bob_hdr = {"Authorization": f"Bearer {token_b}"}
        created = client.post(
            "/api/monitors",
            headers=alice_hdr,
            json={"name": "Alice Site", "kind": "url", "target": "https://example.com"},
        )
        assert created.status_code == 200
        alice_mid = created.json()["id"]

        assert any(m["id"] == alice_mid for m in client.get("/api/monitors", headers=alice_hdr).json())
        assert all(m["id"] != alice_mid for m in client.get("/api/monitors", headers=bob_hdr).json())
        assert client.delete(f"/api/monitors/{alice_mid}", headers=bob_hdr).status_code == 404
        assert client.delete(f"/api/monitors/{alice_mid}", headers=alice_hdr).status_code == 200


def test_slack_and_discord_alerts_and_ssrf_blocking():
    assert notifications.detect_channel("https://hooks.slack.com/services/T1/B1/SECRET") == "slack"
    assert notifications.detect_channel("https://discord.com/api/webhooks/123/SECRET") == "discord"
    masked = notifications.mask_webhook_url("https://hooks.slack.com/services/T1/B1/SECRET")
    assert "SECRET" not in masked
    assert "••••" in masked

    slack_payload = notifications.build_alert_payload("slack", "Down", "HTTP 503", "FAILED", "RETRY", 0.92)
    assert "blocks" in slack_payload
    discord_payload = notifications.build_alert_payload("discord", "Down", "HTTP 503", "FAILED", "RETRY", 0.92)
    assert "embeds" in discord_payload

    # SSRF protection blocks private webhook URLs.
    bad = client.post("/api/alerts/config", json={"webhook_url": "http://127.0.0.1:9000/hook"})
    assert bad.status_code == 400

    saved = client.post(
        "/api/alerts/config",
        json={"webhook_url": "https://hooks.slack.com/services/T00/B00/TOKEN123"},
    )
    assert saved.status_code == 200
    assert saved.json()["channel"] == "slack"
    assert "TOKEN123" not in saved.json()["webhook_preview"]

    mock_ok = MagicMock(status_code=200)
    with patch("notifications.httpx.post", return_value=mock_ok) as mock_post:
        test_res = client.post("/api/alerts/test")
    assert test_res.status_code == 200
    assert test_res.json()["ok"] is True
    mock_post.assert_called_once()

    # Clear webhook cleanly.
    cleared = client.post("/api/alerts/config", json={"webhook_url": ""})
    assert cleared.status_code == 200
    assert cleared.json()["webhook_configured"] is False


def test_incident_webhook_autopilot_retry_and_reset():
    # Reject private retry_url (SSRF protection).
    bad = client.post(
        "/api/webhooks/incident",
        json={
            "app_name": "shop",
            "job_name": "sync",
            "error_message": "503 error",
            "retry_url": "http://169.254.169.254/latest",
        },
    )
    assert bad.status_code == 400

    client.post("/api/autopilot", json={"enabled": True, "min_confidence": 0.85})
    try:
        mock_retry = MagicMock(status_code=200)
        with patch("task_catalog.httpx.post", return_value=mock_retry) as mock_post:
            res = client.post(
                "/api/webhooks/incident",
                json={
                    "app_name": "my-store",
                    "job_name": "send_receipt",
                    "error_type": "ConnectionError",
                    "error_message": "Upstream returned 503 Service Unavailable",
                    "retry_url": "https://example.com/api/retry-receipt",
                },
            )
        assert res.status_code == 200
        body = res.json()
        assert body["decision"]["action"] == "RETRY"
        assert body["auto_applied"] is True
        assert body["task"]["status"] == "SUCCESS"
        mock_post.assert_called_once()
    finally:
        client.post("/api/autopilot", json={"enabled": False, "min_confidence": 0.85})

    reset = client.post("/api/demo/reset", json={"include_monitors": False})
    assert reset.status_code == 200
    assert reset.json()["deleted_tasks"] >= 1
    assert client.get("/api/tasks").json() == []


def test_cron_check_monitors_requires_secret():
    patched = replace(main.settings, cron_secret="super-secret-cron")
    with patch.object(main, "settings", patched):
        assert client.post("/api/cron/check-monitors").status_code == 401
        assert client.post("/api/cron/check-monitors", headers={"Authorization": "Bearer wrong"}).status_code == 401
        ok = client.post("/api/cron/check-monitors", headers={"Authorization": "Bearer super-secret-cron"})
        assert ok.status_code == 200
        assert "checked" in ok.json()


def test_ai_providers_and_resolution():
    res = client.get("/api/ai/providers")
    assert res.status_code == 200
    provider_ids = {p["id"] for p in res.json()["providers"]}
    assert {"policy", "groq", "gemini", "openrouter", "openai", "anthropic", "custom"}.issubset(provider_ids)

    s = Settings(
        ai_provider="auto",
        ai_api_key="",
        ai_model="",
        ai_base_url="",
        groq_api_key="",
        gemini_api_key="",
        openrouter_api_key="",
        openai_api_key="",
        anthropic_api_key="",
    )
    assert s.resolve_ai_config().provider == "policy"
    assert s.resolve_ai_config(provider="groq", api_key="gsk_123").provider == "groq"
    assert s.resolve_ai_config(provider="gemini", api_key="AIza_test").model == "gemini-2.5-flash"
    assert s.resolve_ai_config(provider="openrouter", api_key="sk-or-1").model.endswith(":free")
    assert s.resolve_ai_config(provider="openai", api_key="sk-oai").model == "gpt-4o-mini"
    assert s.resolve_ai_config(provider="anthropic", api_key="sk-ant").provider == "anthropic"
    assert s.resolve_ai_config(provider="custom", base_url="https://api.deepseek.com/v1").provider == "custom"
    assert s.resolve_ai_config(provider="groq", api_key="").provider == "policy"


def test_ai_test_endpoint_with_byok_headers():
    res = client.post("/api/ai/test", headers={"X-AI-Provider": "policy"})
    assert res.status_code == 200
    assert res.json()["ok"] is True

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": '{"status": "ok"}'}}]}
    mock_client = MagicMock()
    mock_client.__enter__.return_value.post.return_value = mock_resp

    with patch("agent.httpx.Client", return_value=mock_client):
        groq_res = client.post(
            "/api/ai/test",
            headers={"X-AI-Provider": "groq", "X-AI-Api-Key": "gsk_demo_key"},
        )
    assert groq_res.status_code == 200
    assert groq_res.json()["provider"] == "groq"

    gem_resp = MagicMock()
    gem_resp.status_code = 200
    gem_resp.json.return_value = {"candidates": [{"content": {"parts": [{"text": '{"status": "ok"}'}]}}]}
    gem_client = MagicMock()
    gem_post = gem_client.__enter__.return_value.post
    gem_post.return_value = gem_resp

    with patch("agent.httpx.Client", return_value=gem_client):
        gem_res = client.post(
            "/api/ai/test",
            headers={"X-AI-Provider": "gemini", "X-AI-Api-Key": "AIza_demo_key"},
        )
    assert gem_res.status_code == 200
    studio_args, studio_kwargs = gem_post.call_args
    assert studio_args[0] == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    assert studio_kwargs["headers"]["x-goog-api-key"] == "AIza_demo_key"
    assert "params" not in studio_kwargs
    assert studio_kwargs["json"]["contents"][0]["role"] == "user"

    gem_post.reset_mock()
    with patch("agent.httpx.Client", return_value=gem_client):
        vertex_res = client.post(
            "/api/ai/test",
            headers={"X-AI-Provider": "gemini", "X-AI-Api-Key": "AQ.fake_express_key"},
        )
    assert vertex_res.status_code == 200
    vertex_args, vertex_kwargs = gem_post.call_args
    assert (
        vertex_args[0]
        == "https://aiplatform.googleapis.com/v1/publishers/google/models/gemini-2.5-flash:generateContent"
    )
    assert vertex_kwargs["headers"]["x-goog-api-key"] == "AQ.fake_express_key"
    assert "params" not in vertex_kwargs

    err_resp = MagicMock()
    err_resp.status_code = 404
    err_resp.reason_phrase = "Not Found"
    err_resp.json.return_value = {"error": {"message": "Model not found for key=AQ.secret_value"}}
    err_client = MagicMock()
    err_client.__enter__.return_value.post.return_value = err_resp
    with patch("agent.httpx.Client", return_value=err_client):
        fail_res = client.post(
            "/api/ai/test",
            headers={"X-AI-Provider": "gemini", "X-AI-Api-Key": "AQ.secret_value"},
        )
    assert fail_res.status_code == 400
    assert "AQ.secret_value" not in fail_res.json()["detail"]
    assert "HTTP 404: Model not found for key=[REDACTED]" in fail_res.json()["detail"]


def test_ssrf_protection_and_repo_validation():
    assert monitors.validate_public_url("https://example.com/health") == "https://example.com/health"
    for bad in (
        "http://127.0.0.1:8000",
        "http://localhost:6379",
        "http://169.254.169.254/latest/meta-data",
        "http://10.0.0.5/secret",
        "file:///etc/passwd",
    ):
        with pytest.raises(ValueError):
            monitors.validate_public_url(bad)

    assert monitors.validate_github_repo("NR0498/agentpulse") == "NR0498/agentpulse"
    assert monitors.validate_github_repo("https://github.com/NR0498/agentpulse.git") == "NR0498/agentpulse"
    with pytest.raises(ValueError):
        monitors.validate_github_repo("not-a-repo")


def test_live_url_monitor_crud_and_check():
    bad = client.post(
        "/api/monitors",
        json={"name": "Internal", "kind": "url", "target": "http://127.0.0.1:8000"},
    )
    assert bad.status_code == 400

    created = client.post(
        "/api/monitors",
        json={"name": "Storefront API", "kind": "url", "target": "https://example.com/health"},
    )
    assert created.status_code == 200
    mid = created.json()["id"]

    mock_503 = MagicMock()
    mock_503.status_code = 503
    mock_503.text = "Service Unavailable"
    with patch("monitors.httpx.get", return_value=mock_503):
        checked = client.post(f"/api/monitors/{mid}/check")
    assert checked.status_code == 200
    assert checked.json()["monitor"]["last_status"] == "FAILED"

    diag = client.post("/api/agent/run")
    matching = [d for d in diag.json()["decisions"] if d["task_id"] == checked.json()["task"]["id"]]
    assert matching and matching[0]["action"] == "RETRY"

    assert client.delete(f"/api/monitors/{mid}").json()["deleted"] is True


def test_github_actions_monitor_detects_failed_run():
    created = client.post(
        "/api/monitors",
        json={"name": "Demo CI", "kind": "github_actions", "target": "https://github.com/NR0498/agentpulse"},
    )
    mid = created.json()["id"]

    runs_resp = MagicMock()
    runs_resp.status_code = 200
    runs_resp.raise_for_status = MagicMock()
    runs_resp.json.return_value = {
        "workflow_runs": [
            {
                "name": "CI",
                "head_branch": "main",
                "conclusion": "failure",
                "html_url": "https://github.com/NR0498/agentpulse/actions/runs/123",
                "jobs_url": "https://api.github.com/repos/NR0498/agentpulse/actions/runs/123/jobs",
            }
        ]
    }
    jobs_resp = MagicMock()
    jobs_resp.status_code = 200
    jobs_resp.json.return_value = {
        "jobs": [
            {
                "name": "Redis Integration",
                "conclusion": "failure",
                "steps": [{"name": "Run demo", "conclusion": "failure"}],
            }
        ]
    }
    mock_client = MagicMock()
    mock_client.__enter__.return_value.get.side_effect = [runs_resp, jobs_resp]

    with patch("monitors.httpx.Client", return_value=mock_client):
        checked = client.post(f"/api/monitors/{mid}/check", headers={"X-GitHub-Token": "ghp_secret_never_saved"})

    task = checked.json()["task"]
    assert task["status"] == "FAILED"
    assert "Redis Integration" in task["error_message"]
    assert "ghp_secret_never_saved" not in str(task)

    diag = client.post("/api/agent/run")
    matching = [d for d in diag.json()["decisions"] if d["task_id"] == task["id"]]
    assert matching and matching[0]["action"] == "ESCALATE"

    client.delete(f"/api/monitors/{mid}")


def test_failure_diagnosis_idempotency_and_retry_recovery():
    task = client.post(
        "/api/tasks/submit",
        json={"task_type": "network_sync", "payload": {"succeed_after": 2}, "execution": "inline"},
    ).json()
    assert task["status"] == "FAILED"

    before_count = len(list_decisions(limit=500))
    first_run = client.post("/api/agent/run")
    matching = [d for d in first_run.json()["decisions"] if d["task_id"] == task["id"]]
    assert len(matching) == 1 and matching[0]["action"] == "RETRY"
    assert client.post("/api/agent/run").json()["processed"] == 0

    recovery = client.post(f"/api/tasks/{task['id']}/recover", json={"execution": "inline"})
    assert recovery.json()["decision"]["id"] == matching[0]["id"]
    assert recovery.json()["task"]["status"] == "SUCCESS"
    assert len(list_decisions(limit=500)) == before_count + first_run.json()["processed"]


def test_retry_with_fix_recovery():
    task = client.post(
        "/api/tasks/submit",
        json={"task_type": "data_validation", "payload": {"records": [{"id": 1, "email": ""}]}, "execution": "inline"},
    ).json()
    recovery = client.post(f"/api/tasks/{task['id']}/recover", json={"execution": "inline"})
    assert recovery.json()["decision"]["action"] == "RETRY_WITH_FIX"
    assert recovery.json()["task"]["status"] == "SUCCESS"


def test_reassign_recovery_inline_and_distributed():
    task = client.post(
        "/api/tasks/submit",
        json={"task_type": "report_generation", "payload": {"rows": 75000}, "execution": "inline"},
    ).json()
    recovery = client.post(f"/api/tasks/{task['id']}/recover", json={"execution": "inline"})
    assert recovery.json()["decision"]["action"] == "REASSIGN"
    assert recovery.json()["task"]["status"] == "SUCCESS"
    assert recovery.json()["task"]["worker"] == "high-memory"

    dist_task = client.post(
        "/api/tasks/submit",
        json={"task_type": "report_generation", "payload": {"rows": 80000}, "execution": "inline"},
    ).json()
    with patch.object(main, "dispatch_task", return_value=SimpleNamespace(id="celery-job-123")) as mock_dispatch:
        dist_recovery = client.post(f"/api/tasks/{dist_task['id']}/recover", json={"execution": "distributed"})
    assert dist_recovery.json()["task"]["queue"] == "high-memory"
    assert mock_dispatch.call_args.kwargs["queue"] == "high-memory"


def test_dead_letter_and_escalate_terminal_statuses():
    dlq_task = client.post(
        "/api/tasks/submit",
        json={"task_type": "clean_dataset", "payload": {"source_corrupt": True}, "execution": "inline"},
    ).json()
    dlq_recovery = client.post(f"/api/tasks/{dlq_task['id']}/recover")
    assert dlq_recovery.json()["decision"]["action"] == "DEAD_LETTER"
    assert dlq_recovery.json()["task"]["status"] == "DEAD_LETTERED"

    esc_task = client.post(
        "/api/tasks/submit",
        json={"task_type": "flaky_api", "payload": {"failures_before_success": 10}, "execution": "inline"},
    ).json()
    for _ in range(2):
        step = client.post(f"/api/tasks/{esc_task['id']}/recover", json={"execution": "inline"}).json()
        assert step["decision"]["action"] == "RETRY"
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
        assert client.get("/api/tasks").status_code == 401
        assert client.get("/api/tasks", headers={"X-API-Key": "wrong"}).status_code == 401
        assert client.get("/api/tasks", headers={"X-API-Key": "secret-token"}).status_code == 200


def test_normalize_database_url(tmp_path):
    assert normalize_database_url("postgres://u:p@host/db") == "postgresql+psycopg://u:p@host/db"
    assert normalize_database_url("postgresql://u:p@host/db?sslmode=require") == (
        "postgresql+psycopg://u:p@host/db?sslmode=require"
    )
    supabase_url = (
        "postgres://u:p@aws-0-us-east-1.pooler.supabase.com:6543/postgres"
        "?sslmode=require&supa=base-pooler.x&pgbouncer=true&connection_limit=1"
    )
    assert normalize_database_url(supabase_url) == (
        "postgresql+psycopg://u:p@aws-0-us-east-1.pooler.supabase.com:6543/postgres?sslmode=require"
    )
    nested_db = tmp_path / "fresh_ci_dir" / "ci-smoke.db"
    assert ensure_sqlite_parent_dir(f"sqlite:///{nested_db.as_posix()}") == f"sqlite:///{nested_db.as_posix()}"
    assert nested_db.parent.exists()


def test_vercel_marketplace_env_fallbacks(monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv("POSTGRES_URL", "postgres://u:p@db.supabase.co:6543/postgres?sslmode=require&pgbouncer=true")
    monkeypatch.delenv("CLERK_PUBLISHABLE_KEY", raising=False)
    monkeypatch.setenv("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY", "pk_test_example")

    resolved = Settings()
    assert resolved.resolved_database_url == "postgresql+psycopg://u:p@db.supabase.co:6543/postgres?sslmode=require"
    assert resolved.clerk_publishable_key == "pk_test_example"


def test_llm_decision_validation_and_fallback():
    with pytest.raises(ValueError):
        agent._validate_decision({"action": "DROP_TABLE", "confidence": 0.9, "reasoning": "x", "postmortem": "y"})
    cfg = AIConfig(provider="groq", api_key="test-key", model="llama-3.3-70b-versatile")
    with patch.object(agent, "_llm_decision", side_effect=RuntimeError("API unreachable")):
        decision = agent.diagnose(
            {
                "id": "t1",
                "task_type": "network_sync",
                "attempts": 1,
                "error_type": "TimeoutError",
                "error_message": "timed out",
            },
            ai_config=cfg,
        )
    assert decision["action"] == "RETRY"
    assert "Policy fallback activated after groq" in decision["reasoning"]


def test_autopilot_auto_heals_and_respects_confidence_guardrail():
    client.post("/api/autopilot", json={"enabled": True, "min_confidence": 0.85})
    try:
        body = client.post(
            "/api/tasks/submit",
            json={"task_type": "network_sync", "payload": {"succeed_after": 2}, "execution": "inline"},
        ).json()
        assert body["status"] == "SUCCESS"
        assert body["autopilot"]["auto_applied"] is True

        client.post("/api/autopilot", json={"enabled": True, "min_confidence": 0.99})
        paused = client.post(
            "/api/tasks/submit",
            json={"task_type": "network_sync", "payload": {"succeed_after": 2}, "execution": "inline"},
        ).json()
        assert paused["status"] == "FAILED"
        assert paused["autopilot"]["auto_applied"] is False
    finally:
        client.post("/api/autopilot", json={"enabled": False, "min_confidence": 0.85})


def test_ai_ops_assistant_answers_in_plain_english():
    res = client.post(
        "/api/assistant/ask",
        json={"question": "Summarize today's system health for my manager"},
    )
    assert res.status_code == 200
    assert res.json()["source"] == "built-in-assistant"
    mon = client.post("/api/assistant/ask", json={"question": "Check my live websites and GitHub monitors"})
    assert "monitor" in mon.json()["answer"].lower()


def test_rejects_unknown_task_type():
    assert client.post("/api/tasks/submit", json={"task_type": "shell", "payload": {}}).status_code == 422
