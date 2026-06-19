from __future__ import annotations

import json
import re
from typing import Any

import boto3

from config import settings
from database import mark_decision_published, save_decision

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
    if decision.get("action") not in ALLOWED_ACTIONS:
        raise ValueError("Model returned an unsupported action")
    decision["confidence"] = max(0.0, min(1.0, float(decision["confidence"])))
    decision["source"] = "anthropic"
    return decision


def diagnose(task: dict[str, Any]) -> dict[str, Any]:
    if settings.anthropic_api_key:
        try:
            return _llm_decision(task)
        except Exception as exc:
            fallback = _heuristic(task)
            fallback["reasoning"] += f" LLM fallback activated after {type(exc).__name__}."
            return fallback
    return _heuristic(task)


def publish_decision(decision: dict[str, Any]) -> bool:
    try:
        client = boto3.client(
            "sqs",
            endpoint_url=settings.aws_endpoint_url,
            region_name=settings.aws_region,
        )
        queue_url = client.get_queue_url(QueueName=settings.sqs_queue_name)["QueueUrl"]
        client.send_message(QueueUrl=queue_url, MessageBody=json.dumps(decision, default=str))
        return True
    except Exception:
        return False


def process_failure(task: dict[str, Any]) -> dict[str, Any]:
    decision = diagnose(task)
    saved = save_decision(task["id"], decision)
    event = {**saved, "task": task}
    if publish_decision(event):
        mark_decision_published(saved["id"])
        saved["published"] = True
    return saved

