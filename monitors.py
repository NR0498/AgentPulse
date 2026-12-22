from __future__ import annotations

import ipaddress
import re
import time
from typing import Any
from urllib.parse import urlparse

import httpx

REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
FAILED_CONCLUSIONS = {"failure", "timed_out", "cancelled", "startup_failure", "action_required"}


def validate_public_url(url: str, allow_local: bool = False) -> str:
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("URL must start with http:// or https:// and include a valid hostname.")

    host = parsed.hostname.lower().strip("[]")
    if not allow_local:
        if host == "localhost" or host.endswith(".local") or host.endswith(".internal"):
            raise ValueError("Local or internal hostnames are not allowed on public deployments.")
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            ip = None
        if ip is not None and (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            raise ValueError("Private, loopback, and metadata IP addresses are blocked for security.")
    return cleaned


def validate_github_repo(repo: str) -> str:
    cleaned = repo.strip()
    cleaned = re.sub(r"^https?://github\.com/", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.strip("/").removesuffix(".git")
    parts = cleaned.split("/")
    if len(parts) >= 2:
        cleaned = f"{parts[0]}/{parts[1]}"
    if not REPO_PATTERN.match(cleaned):
        raise ValueError("GitHub repo must look like 'owner/repo' (e.g. 'NR0498/agentpulse').")
    return cleaned


def check_url_health(url: str, expected_status: int | None = None, timeout_seconds: float = 8.0) -> dict[str, Any]:
    safe_url = validate_public_url(url)
    started = time.perf_counter()
    try:
        response = httpx.get(
            safe_url,
            follow_redirects=True,
            timeout=httpx.Timeout(min(float(timeout_seconds), 15.0), connect=5.0),
            headers={"User-Agent": "AgentPulse-Monitor/1.2"},
        )
    except httpx.TimeoutException as exc:
        raise TimeoutError(f"Website {safe_url} timed out after {timeout_seconds}s") from exc
    except httpx.RequestError as exc:
        raise ConnectionError(f"Website {safe_url} is unreachable: {type(exc).__name__}") from exc

    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    status_code = response.status_code
    healthy = (status_code == expected_status) if expected_status else (200 <= status_code < 400)
    if not healthy:
        snippet = response.text[:160].replace("\n", " ").strip()
        extra = f" — {snippet}" if snippet else ""
        if status_code in {429, 502, 503, 504}:
            raise ConnectionError(f"HTTP {status_code} from {safe_url} ({latency_ms} ms){extra}")
        raise RuntimeError(f"HTTP {status_code} from {safe_url} ({latency_ms} ms){extra}")

    return {
        "url": safe_url,
        "status_code": status_code,
        "latency_ms": latency_ms,
        "ok": True,
    }


def check_github_actions(repo: str, github_token: str = "") -> dict[str, Any]:
    safe_repo = validate_github_repo(repo)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "AgentPulse-Monitor/1.2",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if github_token:
        headers["Authorization"] = f"Bearer {github_token}"

    timeout = httpx.Timeout(10.0, connect=5.0)
    try:
        with httpx.Client(timeout=timeout, headers=headers) as client:
            runs_resp = client.get(
                f"https://api.github.com/repos/{safe_repo}/actions/runs",
                params={"per_page": 5},
            )
            if runs_resp.status_code == 404:
                raise RuntimeError(f"GitHub repo '{safe_repo}' was not found or is private (404).")
            if runs_resp.status_code == 403:
                raise ConnectionError(f"GitHub API rate limit or permission error (403) for {safe_repo}.")
            runs_resp.raise_for_status()
            runs = runs_resp.json().get("workflow_runs") or []

            if not runs:
                return {
                    "repo": safe_repo,
                    "status": "no_runs",
                    "message": "No GitHub Actions runs found yet for this repository.",
                    "ok": True,
                }

            latest = runs[0]
            conclusion = (latest.get("conclusion") or latest.get("status") or "unknown").lower()
            workflow = latest.get("name") or "Workflow"
            branch = latest.get("head_branch") or "main"
            html_url = latest.get("html_url") or f"https://github.com/{safe_repo}/actions"

            if conclusion in FAILED_CONCLUSIONS:
                failed_steps: list[str] = []
                jobs_url = latest.get("jobs_url")
                if jobs_url:
                    jobs_resp = client.get(jobs_url, params={"per_page": 20})
                    if jobs_resp.status_code == 200:
                        for job in jobs_resp.json().get("jobs") or []:
                            if (job.get("conclusion") or "").lower() in FAILED_CONCLUSIONS:
                                bad_steps = [
                                    step.get("name", "step")
                                    for step in job.get("steps") or []
                                    if (step.get("conclusion") or "").lower() in FAILED_CONCLUSIONS
                                ]
                                step_text = f" ({', '.join(bad_steps)})" if bad_steps else ""
                                failed_steps.append(f"{job.get('name', 'job')}{step_text}")

                details = "; ".join(failed_steps) if failed_steps else "check workflow logs"
                raise RuntimeError(
                    f"GitHub Actions '{workflow}' on {safe_repo}@{branch} ended with '{conclusion}': "
                    f"failed {details}. Run: {html_url}"
                )

            return {
                "repo": safe_repo,
                "workflow": workflow,
                "branch": branch,
                "conclusion": conclusion,
                "run_url": html_url,
                "ok": True,
            }
    except httpx.TimeoutException as exc:
        raise TimeoutError(f"GitHub API request for {safe_repo} timed out.") from exc
    except httpx.RequestError as exc:
        raise ConnectionError(f"Could not reach GitHub API for {safe_repo}: {type(exc).__name__}") from exc
