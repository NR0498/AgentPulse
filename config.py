from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _csv(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def normalize_database_url(database_url: str) -> str:
    url = database_url.strip()
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    return url


def ensure_sqlite_parent_dir(url: str) -> str:
    if not url.startswith("sqlite:///") or url == "sqlite:///:memory:":
        return url
    raw_path = url[len("sqlite:///") :].split("?", 1)[0]
    if raw_path and raw_path != ":memory:":
        Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    return url


@dataclass(frozen=True)
class Settings:
    app_name: str = field(default_factory=lambda: os.getenv("APP_NAME", "AgentPulse"))
    app_env: str = field(default_factory=lambda: os.getenv("APP_ENV", "development"))
    api_key: str = field(default_factory=lambda: os.getenv("API_KEY", ""))
    public_demo: bool = field(default_factory=lambda: _bool("PUBLIC_DEMO", True))
    cors_origins_raw: tuple[str, ...] = field(default_factory=lambda: _csv("CORS_ORIGINS"))
    database_url: str = field(default_factory=lambda: os.getenv("DATABASE_URL", ""))
    skip_auto_init: bool = field(default_factory=lambda: _bool("SKIP_AUTO_INIT", False))
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    redis_configured: bool = field(default_factory=lambda: bool(os.getenv("REDIS_URL", "").strip()))
    celery_eager: bool = field(default_factory=lambda: _bool("CELERY_TASK_ALWAYS_EAGER", False))
    celery_default_queue: str = field(default_factory=lambda: os.getenv("CELERY_DEFAULT_QUEUE", "default"))
    celery_high_memory_queue: str = field(default_factory=lambda: os.getenv("CELERY_HIGH_MEMORY_QUEUE", "high-memory"))
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", ""))
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-20250514"))
    aws_endpoint_url: str | None = field(default_factory=lambda: os.getenv("AWS_ENDPOINT_URL") or None)
    aws_region: str = field(default_factory=lambda: os.getenv("AWS_REGION", "us-east-1"))
    sqs_queue_name: str = field(default_factory=lambda: os.getenv("SQS_QUEUE_NAME", "agentpulse-decisions"))
    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO").upper())
    autopilot_enabled: bool = field(default_factory=lambda: _bool("AUTOPILOT_ENABLED", False))
    autopilot_min_confidence: float = field(
        default_factory=lambda: float(os.getenv("AUTOPILOT_MIN_CONFIDENCE", "0.85"))
    )
    autopilot_poll_seconds: int = field(default_factory=lambda: int(os.getenv("AUTOPILOT_POLL_SECONDS", "15")))
    is_vercel: bool = field(default_factory=lambda: bool(os.getenv("VERCEL")))

    @property
    def cors_origins(self) -> list[str]:
        if self.cors_origins_raw:
            return list(self.cors_origins_raw)
        return ["*"] if self.public_demo else []

    @property
    def sqs_configured(self) -> bool:
        return bool(
            self.aws_endpoint_url
            or os.getenv("AWS_ACCESS_KEY_ID")
            or os.getenv("AWS_PROFILE")
            or os.getenv("AWS_WEB_IDENTITY_TOKEN_FILE")
            or os.getenv("SQS_ENABLED", "").strip().lower() in {"1", "true", "yes"}
        )

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return ensure_sqlite_parent_dir(normalize_database_url(self.database_url))
        base = Path("/tmp" if self.is_vercel else "data")
        base.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{(base / 'agentpulse.db').as_posix()}"


settings = Settings()
