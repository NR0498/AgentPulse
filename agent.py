from __future__ import annotations

import functools
import json
import logging
import re
from collections import Counter
from typing import Any

import boto3
from botocore.config import Config

from config import settings
from database import get_decision_for_attempt, mark_decision_published, save_decision

logger = logging.getLogger("agentpulse.agent")

ALLOWED_ACTIONS = {"RETRY", "RETRY_WITH_FIX", "REASSIGN", "ESCALATE", "DEAD_LETTER"}


def _heuristic(task: dict[str, Any]) -> dict[str, Any]:
    error = f"{task.get('error_type', '')} {task.get('error_message', '')}".lower()
    attempts = int(task.get("attempts", 0))

    if any(term in error for term in ("timeout", "503", "connection", "temporar")):
        action = "RETRY" if attempts < 3 else "ESCALATE"
        confidence = 0.92
        reason = "The failure signature is transient and commonly clears with exponential backoff."
    elif any(term in error for term in ("memory", "resource", "limit exceeded")):
        action = "REASSIGN"
        confidence = 0.94
        reason = "The task exceeded the current worker's resource envelope and should move to a high-memory queue."
    elif any(term in error for term in ("validation", "missing", "schema")):
        action = "RETRY_WITH_FIX"
        confidence = 0.96
        reason = "The input is structurally invalid; an unchanged retry would repeat the same failure."
    elif any(term in error for term in ("checksum", "corrupt", "cannot be repaired")):
        action = "DEAD_LETTER"
        confidence = 0.97
        reason = "The source artifact is permanently corrupt and automated retry cannot recover it."
    else:
        action = "ESCALATE"
        confidence = 0.72
        reason = "The failure does not match a safe automated recovery policy."

    return {
        "action": action,
        "confidence": confidence,
        "reasoning": reason,
        "postmortem": (
            f"{task['task_type']} failed on attempt {attempts}: {task.get('error_message')}. "
            f"AgentPulse selected {action} to minimize repeated work while preserving an audit trail."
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
        "source": decision.get("source", "anthropic"),
    }


def _llm_decision(task: dict[str, Any]) -> dict[str, Any]:
    from anthropic import Anthropic

    client = Anthropic(api_key=settings.anthropic_api_key)
    prompt = f"""
You are a cautious distributed-systems incident recovery agent.
Choose exactly one action: RETRY, RETRY_WITH_FIX, REASSIGN, ESCALATE, DEAD_LETTER.
Never invent missing facts. Prefer escalation when automated recovery is unsafe.

Failure context:
{json.dumps(task, default=str)}

Return only JSON with: action, confidence (0-1), reasoning, postmortem.
"""
    response = client.messages.create(
        model=settings.anthropic_model,
        max_tokens=650,
        temperature=0,
        messages=[{"role": "user", "content": prompt}],
    )
    content = "".join(block.text for block in response.content if getattr(block, "type", "") == "text")
    decision = _extract_json(content)
    decision["source"] = "anthropic"
    return _validate_decision(decision)


def diagnose(task: dict[str, Any]) -> dict[str, Any]:
    if settings.anthropic_api_key:
        try:
            return _llm_decision(task)
        except Exception as exc:
            logger.warning(
                "Anthropic diagnosis failed for task_id=%s (%s); falling back to policy engine",
                task.get("id"),
                type(exc).__name__,
            )
            fallback = _heuristic(task)
            fallback["reasoning"] += f" LLM fallback activated after {type(exc).__name__}."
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
) -> dict[str, Any]:
    attempt = int(task.get("attempts", 0))
    if reuse_existing:
        existing = get_decision_for_attempt(task["id"], attempt)
        if existing:
            return existing
    decision = diagnose(task)
    saved = save_decision(task["id"], decision, attempt=attempt, mode=mode)
    event = {**saved, "task": task}
    if publish_decision(event):
        mark_decision_published(saved["id"])
        saved["published"] = True
    return saved


FRIENDLY_TASKS = {
    "network_sync": "Sync Store Inventory",
    "data_validation": "Check Customer List",
    "report_generation": "Monthly PDF Export",
    "flaky_api": "Payment Webhook",
    "clean_dataset": "Corrupted Backup",
}


def _assistant_fallback(question: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    q = question.lower().strip()
    stats = snapshot["stats"]
    tasks = snapshot["recent_tasks"]
    decisions = snapshot["recent_decisions"]
    autopilot = snapshot["autopilot"]

    total = stats["total"]
    if total == 0:
        return {
            "answer": (
                "No jobs have run yet, so everything is quiet. Click 'Launch all 4 failure demos' on the "
                "dashboard, or turn on Autopilot Mode to watch AgentPulse diagnose and fix failures automatically."
            ),
            "highlights": ["0 jobs recorded", f"Autopilot is {'ON' if autopilot['enabled'] else 'OFF'}"],
            "source": "assistant-engine",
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

    if any(word in q for word in ("why", "fail", "broke", "error", "wrong", "issue")):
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
            f"Quarantined: {stats.get('dead_lettered', 0)} · Escalated to humans: {stats.get('escalated', 0)}."
        )

    highlights = [
        f"Success rate: {stats['success_rate']}% ({stats['success']}/{total})",
        f"Open failures: {stats['failure']}",
        f"Autonomous AI fixes: {stats.get('autonomous_decisions', 0)}/{stats['decisions']}",
        f"Autopilot: {'ON' if autopilot['enabled'] else 'OFF'}",
    ]
    if failed_tasks:
        highlights.append(f"Next step: click 'Fix all failures with AI' to heal {len(failed_tasks)} open job(s)")
    elif decisions:
        highlights.append(f"Latest AI action: {decisions[0]['action']} ({round(decisions[0]['confidence'] * 100)}%)")

    return {"answer": answer, "highlights": highlights, "source": "assistant-engine"}


def ask_assistant(question: str, snapshot: dict[str, Any]) -> dict[str, Any]:
    if settings.anthropic_api_key:
        try:
            from anthropic import Anthropic

            client = Anthropic(api_key=settings.anthropic_api_key)
            prompt = f"""
You are the AgentPulse AI Operations Assistant.
Answer the user's question in clear, friendly, plain English suitable for a non-technical manager or operator.
Stay strictly grounded in the live system data below. Keep it concise (3-5 sentences max).

Live system snapshot:
{json.dumps(snapshot, default=str)}

User question: {question}

Return ONLY JSON with keys:
- answer (string, plain English explanation)
- highlights (list of 3-4 short key bullet strings)
"""
            response = client.messages.create(
                model=settings.anthropic_model,
                max_tokens=450,
                temperature=0.2,
                messages=[{"role": "user", "content": prompt}],
            )
            content = "".join(block.text for block in response.content if getattr(block, "type", "") == "text")
            parsed = _extract_json(content)
            answer = str(parsed.get("answer", "")).strip()
            highlights = [str(item) for item in parsed.get("highlights", [])][:5]
            if not answer:
                raise ValueError("Empty assistant answer")
            return {"answer": answer, "highlights": highlights, "source": "anthropic"}
        except Exception as exc:
            logger.warning("Anthropic assistant failed (%s); falling back to local engine", type(exc).__name__)
    return _assistant_fallback(question, snapshot)
