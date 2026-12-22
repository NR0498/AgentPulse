from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

import httpx

from monitors import validate_public_url

logger = logging.getLogger("agentpulse.notifications")


def detect_channel(webhook_url: str) -> str:
    url = (webhook_url or "").strip().lower()
    if not url:
        return "none"
    if "hooks.slack.com" in url:
        return "slack"
    if "discord.com/api/webhooks" in url or "discordapp.com/api/webhooks" in url:
        return "discord"
    return "webhook"


def mask_webhook_url(webhook_url: str) -> str:
    url = (webhook_url or "").strip()
    if not url:
        return ""
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2:
        visible = "/".join(parts[:2])
        return f"{parsed.scheme}://{parsed.netloc}/{visible}/••••"
    return f"{parsed.scheme}://{parsed.netloc}/••••"


def _status_color(status: str, action: str | None) -> int:
    if status == "SUCCESS":
        return 0x1E7A51  # green
    if action == "DEAD_LETTER" or status == "DEAD_LETTERED":
        return 0x5A6260  # slate
    if action == "ESCALATE" or status == "ESCALATED":
        return 0xED8B3A  # orange
    return 0xD9534F  # red


def build_alert_payload(
    channel: str,
    title: str,
    summary: str,
    status: str,
    action: str | None = None,
    confidence: float | None = None,
    details: str = "",
) -> dict[str, Any]:
    conf_text = f"{round(confidence * 100)}%" if confidence is not None else "—"
    action_text = action or "PENDING"

    if channel == "slack":
        blocks: list[dict[str, Any]] = [
            {
                "type": "header",
                "text": {"type": "plain_text", "text": f"AgentPulse · {title}"[:150]},
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": summary[:2800]},
            },
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Status:*\n{status}"},
                    {"type": "mrkdwn", "text": f"*AI Action:*\n{action_text}"},
                    {"type": "mrkdwn", "text": f"*Confidence:*\n{conf_text}"},
                ],
            },
        ]
        if details:
            blocks.append(
                {
                    "type": "context",
                    "elements": [{"type": "mrkdwn", "text": details[:1800]}],
                }
            )
        return {"text": f"AgentPulse: {title} — {summary}"[:400], "blocks": blocks}

    if channel == "discord":
        fields = [
            {"name": "Status", "value": status, "inline": True},
            {"name": "AI Action", "value": action_text, "inline": True},
            {"name": "Confidence", "value": conf_text, "inline": True},
        ]
        embed: dict[str, Any] = {
            "title": f"AgentPulse · {title}"[:256],
            "description": summary[:4000],
            "color": _status_color(status, action),
            "fields": fields,
            "footer": {"text": details[:200] if details else "AgentPulse Self-Healing Control Plane"},
        }
        return {"embeds": [embed]}

    return {
        "source": "agentpulse",
        "title": title,
        "summary": summary,
        "status": status,
        "action": action_text,
        "confidence": confidence,
        "details": details,
    }


def send_alert(
    webhook_url: str,
    title: str,
    summary: str,
    status: str = "FAILED",
    action: str | None = None,
    confidence: float | None = None,
    details: str = "",
) -> tuple[bool, str]:
    url = (webhook_url or "").strip()
    if not url:
        return False, "No alert webhook URL configured."
    try:
        safe_url = validate_public_url(url)
    except ValueError as exc:
        return False, f"Invalid webhook URL: {exc}"

    channel = detect_channel(safe_url)
    payload = build_alert_payload(
        channel=channel,
        title=title,
        summary=summary,
        status=status,
        action=action,
        confidence=confidence,
        details=details,
    )
    try:
        response = httpx.post(
            safe_url,
            json=payload,
            timeout=httpx.Timeout(6.0, connect=4.0),
            headers={"Content-Type": "application/json", "User-Agent": "AgentPulse-Alerts/1.4"},
        )
        if 200 <= response.status_code < 300:
            return True, f"Alert delivered via {channel.title()}."
        return False, f"{channel.title()} returned HTTP {response.status_code}."
    except Exception as exc:
        logger.warning("Failed to send %s alert: %s", channel, exc)
        return False, f"Failed to reach {channel.title()} webhook: {type(exc).__name__}"
