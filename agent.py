from __future__ import annotations

import functools
import json
import logging
import re
from collections import Counter
from typing import Any

import boto3
import httpx
from botocore.config import Config

from config import AIConfig, settings
from database import get_decision_for_attempt, mark_decision_published, save_decision

logger = logging.getLogger("agentpulse.agent")

ALLOWED_ACTIONS = {"RETRY", "RETRY_WITH_FIX", "REASSIGN", "ESCALATE", "DEAD_LETTER"}

FRIENDLY_TASKS = {
    "network_sync": "Sync Store Inventory",
    "data_validation": "Check Customer List",
    "report_generation": "Monthly PDF Export",
    "flaky_api": "Payment Webhook",
    "clean_dataset": "Corrupted Backup",
    "url_health_check": "Website / API Monitor",
    "github_ci_check": "GitHub Actions CI Monitor",
    "external_incident": "Live App Webhook Incident",
}


def _heuristic(task: dict[str, Any]) -> dict[str, Any]:
    error = f"{task.get('error_type', '')} {task.get('error_message', '')}".lower()
    attempts = int(task.get("attempts", 0))
    task_type = task.get("task_type", "")

    if task_type == "github_ci_check":
        if any(term in error for term in ("timed_out", "timeout", "network", "cancelled")):
            action = "RETRY" if attempts < 3 else "ESCALATE"
            confidence = 0.89
            reason = "The GitHub Actions workflow appears to have failed due to a transient runner or timeout issue."
        else:
            action = "ESCALATE"
            confidence = 0.91
            reason = (
                "A GitHub Actions build or test failure typically requires a code or configuration fix; "
                "escalating with a clear summary prevents blind workflow reruns."
            )
    elif any(
        term in error
        for term in ("timeout", "503", "502", "504", "429", "connection", "temporar", "unreachable")
    ):
        action = "RETRY" if attempts < 3 else "ESCALATE"
        confidence = 0.92
        reason = "The failure signature is transient and commonly clears with exponential backoff."
    elif any(term in error for term in ("memory", "resource", "limit exceeded")):
        action = "REASSIGN"
        confidence = 0.94
        reason = "The task exceeded the current worker's resource envelope and should move to a high-memory queue."
    elif any(term in error for term in ("validation", "missing", "schema", "400", "422")):
        action = "RETRY_WITH_FIX"
        confidence = 0.96
        reason = "The input is structurally invalid; an unchanged retry would repeat the same failure."
    elif any(term in error for term in ("checksum", "corrupt", "cannot be repaired", "404", "410")):
        action = "DEAD_LETTER"
        confidence = 0.95
        reason = "The target or source artifact is permanently missing or corrupt and automated retry cannot fix it."
    else:
        action = "ESCALATE"
        confidence = 0.78
        reason = "The failure does not match a safe automated recovery policy and needs human review."

    return {
        "action": action,
        "confidence": confidence,
        "reasoning": reason,
        "postmortem": (
            f"{FRIENDLY_TASKS.get(task_type, task_type)} failed on attempt {attempts}: "
            f"{task.get('error_message')}. AgentPulse selected {action} to minimize repeated work "
            f"while preserving a full audit trail."
        ),
        "source": "policy-engine",
    }


def _extract_json(text: str) -> dict[str, Any]:
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("Model response did not contain JSON")
    return json.loads(match.group(0))


def _validate_decision(decision: dict[str, Any]) -> dict[str, Any]:
    action = decision.get("action")
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"Model returned an unsupported action: {action!r}")
    reasoning = str(decision.get("reasoning", "")).strip()
    postmortem = str(decision.get("postmortem", "")).strip()
    if not reasoning or not postmortem:
        raise ValueError("Model response missing required reasoning or postmortem")
    confidence = max(0.0, min(1.0, float(decision["confidence"])))
    return {
        "action": action,
        "confidence": confidence,
        "reasoning": reasoning,
        "postmortem": postmortem,
        "source": decision.get("source", "ai-model"),
    }


def _raise_for_llm_error(resp: httpx.Response) -> None:
    if resp.status_code < 400:
        return
    message = resp.reason_phrase or f"HTTP {resp.status_code}"
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict) and err.get("message"):
                message = str(err["message"])
            elif data.get("message"):
                message = str(data["message"])
            elif data.get("detail"):
                message = str(data["detail"])
    except Exception:
        text = (resp.text or "").strip()
        if text:
            message = text[:200]
    message = re.sub(r"(key=)[^&\s\"']+", r"\1[REDACTED]", message)
    raise RuntimeError(f"HTTP {resp.status_code}: {message}")


def call_llm(prompt: str, ai_config: AIConfig, max_tokens: int = 650, temperature: float = 0.0) -> str:
    """Call any configured AI provider via standard HTTPS (Groq, Gemini, OpenRouter, OpenAI, Anthropic, Custom)."""
    provider = ai_config.provider
    timeout = httpx.Timeout(25.0, connect=8.0)

    if provider == "gemini":
        is_vertex_express = ai_config.api_key.startswith("AQ.")
        default_ai_studio = "https://generativelanguage.googleapis.com/v1beta"
        base = (ai_config.base_url or default_ai_studio).rstrip("/")
        if is_vertex_express and base == default_ai_studio:
            url = f"https://aiplatform.googleapis.com/v1/publishers/google/models/{ai_config.model}:generateContent"
        else:
            url = f"{base}/models/{ai_config.model}:generateContent"
        headers = {
            "x-goog-api-key": ai_config.api_key,
            "Content-Type": "application/json",
        }
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, headers=headers, json=payload)
            _raise_for_llm_error(resp)
            data = resp.json()
        candidates = data.get("candidates") or []
        parts = candidates[0].get("content", {}).get("parts", []) if candidates else []
        return "".join(part.get("text", "") for part in parts)

    if provider == "anthropic":
        base = (ai_config.base_url or "https://api.anthropic.com/v1").rstrip("/")
        headers = {
            "x-api-key": ai_config.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json",
        }
        payload = {
            "model": ai_config.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [{"role": "user", "content": prompt}],
        }
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(f"{base}/messages", headers=headers, json=payload)
            _raise_for_llm_error(resp)
            data = resp.json()
        return "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")

    # OpenAI-compatible providers: Groq, OpenRouter, OpenAI, Custom (Ollama/DeepSeek/Mistral/Together)
    base = ai_config.base_url.rstrip("/")
    url = base if base.endswith("/chat/completions") else f"{base}/chat/completions"
    headers = {"Content-Type": "application/json"}
    if ai_config.api_key:
        headers["Authorization"] = f"Bearer {ai_config.api_key}"
    if provider == "openrouter":
        headers["HTTP-Referer"] = "https://agentpulse.vercel.app"
        headers["X-Title"] = "AgentPulse"

    payload = {
        "model": ai_config.model,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": prompt}],
    }
    with httpx.Client(timeout=timeout) as client:
        resp = client.post(url, headers=headers, json=payload)
        _raise_for_llm_error(resp)
        data = resp.json()
    choices = data.get("choices") or []
    return str(choices[0]["message"]["content"]) if choices else ""


def test_ai_connection(ai_config: AIConfig) -> dict[str, Any]:
    if ai_config.provider == "policy":
        return {
            "ok": True,
            "provider": "policy",
            "model": "deterministic-v1",
            "message": "Built-in Free Engine is active — no API key needed.",
        }
    reply = call_llm('Reply with ONLY valid JSON: {"status": "ok"}', ai_config, max_tokens=40, temperature=0.0)
    return {
        "ok": True,
        "provider": ai_config.provider,
        "model": ai_config.model,
        "message": f"Connected to {ai_config.provider} ({ai_config.model}).",
        "sample": reply[:80],
    }


def _llm_decision(task: dict[str, Any], ai_config: AIConfig) -> dict[str, Any]:
    prompt = f"""
You are a cautious distributed-systems and DevOps incident recovery agent.
Choose exactly one action: RETRY, RETRY_WITH_FIX, REASSIGN, ESCALATE, DEAD_LETTER.
Never invent missing facts. Prefer ESCALATE when automated recovery is unsafe.
Write reasoning and postmortem in clear, plain English suitable for both engineers and non-technical operators.

Failure context:
{json.dumps(task, default=str)}

Return ONLY valid JSON with keys: action, confidence (0-1), reasoning, postmortem.
"""
    content = call_llm(prompt, ai_config, max_tokens=650, temperature=0.0)
    decision = _extract_json(content)
    decision["source"] = f"{ai_config.provider}:{ai_config.model}"[:32]
    return _validate_decision(decision)


def diagnose(task: dict[str, Any], ai_config: AIConfig | None = None) -> dict[str, Any]:
    cfg = ai_config or settings.resolve_ai_config()
    if cfg.provider != "policy":
        try:
            return _llm_decision(task, cfg)
        except Exception as exc:
            logger.warning(
                "AI provider=%s diagnosis failed for task_id=%s (%s); falling back to policy engine",
                cfg.provider,
                task.get("id"),
                type(exc).__name__,
            )
            fallback = _heuristic(task)
            fallback["reasoning"] += f" Policy fallback activated after {cfg.provider} {type(exc).__name__}."
            return fallback
    return _heuristic(task)


@functools.lru_cache(maxsize=4)
def _sqs_client(endpoint_url: str | None, region_name: str) -> Any:
    return boto3.client(
        "sqs",
        endpoint_url=endpoint_url,
        region_name=region_name,
        config=Config(connect_timeout=2, read_timeout=2, retries={"max_attempts": 1}),
    )


def publish_decision(decision: dict[str, Any]) -> bool:
    if not settings.sqs_configured:
        return False
    try:
        client = _sqs_client(settings.aws_endpoint_url, settings.aws_region)
        queue_url = client.get_queue_url(QueueName=settings.sqs_queue_name)["QueueUrl"]
        client.send_message(QueueUrl=queue_url, MessageBody=json.dumps(decision, default=str))
        return True
    except Exception as exc:
        logger.warning("Failed to publish decision to SQS queue=%s: %s", settings.sqs_queue_name, exc)
        return False


def process_failure(
    task: dict[str, Any],
    reuse_existing: bool = False,
    mode: str = "manual",
    ai_config: AIConfig | None = None,
) -> dict[str, Any]:
    attempt = int(task.get("attempts", 0))
    if reuse_existing:
        existing = get_decision_for_attempt(task["id"], attempt)
        if existing:
            return existing
    decision = diagnose(task, ai_config=ai_config)
    saved = save_decision(task["id"], decision, attempt=attempt, mode=mode)
    event = {**saved, "task": task}
    if publish_decision(event):
        mark_decision_published(saved["id"])
        saved["published"] = True
    return saved


def _assistant_fallback(question: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    q = question.lower().strip()
    stats = snapshot["stats"]
    tasks = snapshot["recent_tasks"]
    decisions = snapshot["recent_decisions"]
    autopilot = snapshot["autopilot"]
    monitors = snapshot.get("monitors", [])

    total = stats["total"]
    if total == 0:
        return {
            "answer": (
                "No jobs have run yet, so everything is quiet. Click 'Launch all 4 failure demos', "
                "check a real website or GitHub repo in Live Monitors, or turn on Autopilot Mode."
            ),
            "highlights": [
                "0 jobs recorded",
                f"Live monitors: {len(monitors)}",
                f"Autopilot is {'ON' if autopilot['enabled'] else 'OFF'}",
            ],
            "source": "built-in-assistant",
        }

    failed_tasks = [t for t in tasks if t["status"] == "FAILED"]
    error_counts = Counter(
        f"{FRIENDLY_TASKS.get(t['task_type'], t['task_type'])} ({t.get('error_type') or 'Error'})"
        for t in tasks
        if t.get("error_message")
    )
    type_counts = Counter(
        FRIENDLY_TASKS.get(t["task_type"], t["task_type"])
        for t in tasks
        if t["attempts"] > 1 or t["status"] != "SUCCESS"
    )
    action_summary = ", ".join(f"{k}: {v}" for k, v in stats.get("actions", {}).items()) or "none yet"

    if any(word in q for word in ("monitor", "website", "url", "github", "action", "ci")):
        if monitors:
            down = [m for m in monitors if m.get("last_status") == "FAILED"]
            answer = (
                f"You are watching {len(monitors)} live monitor(s): "
                f"{len(down)} currently showing issues and {len(monitors) - len(down)} healthy/unchecked. "
                "Click 'Check all monitors' anytime to run live website and GitHub Actions health checks."
            )
        else:
            answer = (
                "No live websites or GitHub repositories are being monitored yet. "
                "Add any public URL or GitHub repo (like owner/repo) in the Live DevOps Monitors section!"
            )
    elif any(word in q for word in ("why", "fail", "broke", "error", "wrong", "issue")):
        if error_counts:
            top_reasons = "; ".join(f"{name} ({count}x)" for name, count in error_counts.most_common(3))
            answer = (
                f"Recently, jobs failed due to: {top_reasons}. "
                f"Right now {stats['failure']} job(s) still need attention, {stats['success']} succeeded, "
                f"and the AI has logged {stats['decisions']} diagnosis decision(s) ({action_summary})."
            )
        else:
            answer = (
                f"All {stats['success']} recent jobs are currently healthy! "
                f"Past recoveries handled {stats['decisions']} issue(s) ({action_summary})."
            )
    elif any(word in q for word in ("most", "often", "worst", "frequent", "cost", "retry")):
        if type_counts:
            top_name, top_count = type_counts.most_common(1)[0]
            answer = (
                f"'{top_name}' has needed the most recovery attention ({top_count} recent incident(s)). "
                f"Overall success rate is {stats['success_rate']}% across {total} total jobs, "
                f"with action breakdown: {action_summary}."
            )
        else:
            answer = f"No single job type is failing repeatedly — all {total} job(s) ran cleanly."
    elif any(word in q for word in ("autopilot", "auto", "fix", "heal", "decision")):
        ap_state = "ON" if autopilot["enabled"] else "OFF"
        answer = (
            f"Autopilot Mode is currently {ap_state} (minimum confidence: {int(autopilot['min_confidence'] * 100)}%). "
            f"So far, AgentPulse made {stats['decisions']} AI decision(s), of which "
            f"{stats.get('autonomous_decisions', 0)} ran autonomously without a human clicking a button. "
            f"Actions taken: {action_summary}."
        )
    else:
        ap_state = "ON" if autopilot["enabled"] else "OFF"
        status_line = (
            "Everything is healthy with no open failures."
            if stats["failure"] == 0
            else f"{stats['failure']} job(s) currently need attention."
        )
        answer = (
            f"System health summary: {stats['success']} of {total} jobs succeeded "
            f"({stats['success_rate']}% success rate). {status_line} "
            f"AgentPulse has made {stats['decisions']} recovery decision(s) at "
            f"{stats['avg_confidence']}% average confidence "
            f"({stats.get('autonomous_decisions', 0)} autonomous; Autopilot is {ap_state}). "
            f"Live monitors: {len(monitors)} · Quarantined: {stats.get('dead_lettered', 0)} · "
            f"Escalated: {stats.get('escalated', 0)}."
        )

    highlights = [
        f"Success rate: {stats['success_rate']}% ({stats['success']}/{total})",
        f"Open failures: {stats['failure']}",
        f"Autonomous AI fixes: {stats.get('autonomous_decisions', 0)}/{stats['decisions']}",
        f"Live monitors: {len(monitors)}",
    ]
    if failed_tasks:
        highlights.append(f"Next step: click 'Fix all failures with AI' to heal {len(failed_tasks)} open job(s)")
    elif decisions:
        highlights.append(f"Latest AI action: {decisions[0]['action']} ({round(decisions[0]['confidence'] * 100)}%)")

    return {"answer": answer, "highlights": highlights, "source": "built-in-assistant"}


def ask_assistant(question: str, snapshot: dict[str, Any], ai_config: AIConfig | None = None) -> dict[str, Any]:
    cfg = ai_config or settings.resolve_ai_config()
    if cfg.provider != "policy":
        try:
            prompt = f"""
You are the AgentPulse AI Operations Assistant.
Answer the user's question in clear, friendly, plain English suitable for a non-technical manager or operator.
Stay strictly grounded in the live system data below. Keep it concise (3-5 sentences max).

Live system snapshot:
{json.dumps(snapshot, default=str)}

User question: {question}

Return ONLY valid JSON with keys:
- answer (string, plain English explanation)
- highlights (list of 3-4 short key bullet strings)
"""
            content = call_llm(prompt, cfg, max_tokens=450, temperature=0.2)
            parsed = _extract_json(content)
            answer = str(parsed.get("answer", "")).strip()
            highlights = [str(item) for item in parsed.get("highlights", [])][:5]
            if not answer:
                raise ValueError("Empty assistant answer")
            return {"answer": answer, "highlights": highlights, "source": f"{cfg.provider}:{cfg.model}"}
        except Exception as exc:
            logger.warning(
                "AI assistant provider=%s failed (%s); using built-in fallback",
                cfg.provider,
                type(exc).__name__,
            )
    return _assistant_fallback(question, snapshot)
