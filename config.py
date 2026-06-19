from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    app_name: str = os.getenv("APP_NAME", "AgentPulse")
    app_env: str = os.getenv("APP_ENV", "development")
    api_key: str = os.getenv("API_KEY", "")
    public_demo: bool = _bool("PUBLIC_DEMO", True)
    database_url: str = os.getenv("DATABASE_URL", "")
    redis_url: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
    celery_eager: bool = _bool("CELERY_TASK_ALWAYS_EAGER", False)
    anthropic_api_key: str = os.getenv("ANTHROPIC_API_KEY", "")
    anthropic_model: str = os.getenv("ANTHROPIC_MODEL", "claude-3-5-sonnet-20240620")
    aws_endpoint_url: str | None = os.getenv("AWS_ENDPOINT_URL") or None
    aws_region: str = os.getenv("AWS_REGION", "us-east-1")
    sqs_queue_name: str = os.getenv("SQS_QUEUE_NAME", "agentpulse-decisions")
    is_vercel: bool = bool(os.getenv("VERCEL"))

    @property
    def resolved_database_url(self) -> str:
        if self.database_url:
            return self.database_url.replace("postgres://", "postgresql+psycopg://", 1)
        base = Path("/tmp" if self.is_vercel else "data")
        base.mkdir(parents=True, exist_ok=True)
        return f"sqlite:///{(base / 'agentpulse.db').as_posix()}"


settings = Settings()

