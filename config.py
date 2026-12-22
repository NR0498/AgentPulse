from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from dotenv import load_dotenv

load_dotenv()


def _bool(name: str, default: bool = False) -> bool:
    return os.getenv(name, str(default)).strip().lower() in {"1", "true", "yes", "on"}


def _csv(name: str) -> tuple[str, ...]:
    raw = os.getenv(name, "")
    return tuple(item.strip() for item in raw.split(",") if item.strip())


_STRIP_DB_PARAMS = {"supa", "pgbouncer", "connection_limit"}


def normalize_database_url(database_url: str) -> str:
    url = database_url.strip()
    if url.startswith("postgres://"):
        url = url.replace("postgres://", "postgresql+psycopg://", 1)
    elif url.startswith("postgresql://"):
        url = url.replace("postgresql://", "postgresql+psycopg://", 1)
    if url.startswith("postgresql+psycopg://"):
        parts = urlsplit(url)
        filtered_query = [
            (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k.lower() not in _STRIP_DB_PARAMS
        ]
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered_query), parts.fragment))
    return url


def ensure_sqlite_parent_dir(url: str) -> str:
    if not url.startswith("sqlite:///") or url == "sqlite:///:memory:":
        return url
    raw_path = url[len("sqlite:///") :].split("?", 1)[0]
    if raw_path and raw_path != ":memory:":
        Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
    return url


AI_PROVIDERS: dict[str, dict[str, Any]] = {
    "policy": {
        "id": "policy",
        "label": "Built-in Free Engine (No API Key)",
        "free_tier": True,
        "requires_key": False,
        "default_model": "deterministic-v1",
        "base_url": "",
        "hint": "100% free, instant, works with zero setup.",
    },
    "groq": {
        "id": "groq",
        "label": "Groq (Free Tier · Fast Llama)",
        "free_tier": True,
        "requires_key": True,
        "default_model": "llama-3.3-70b-versatile",
        "base_url": "https://api.groq.com/openai/v1",
        "hint": "Free API key at console.groq.com",
    },
    "gemini": {
        "id": "gemini",
        "label": "Google Gemini (Free Tier)",
        "free_tier": True,
        "requires_key": True,
        "default_model": "gemini-2.5-flash",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "hint": "Supports free Google AI Studio (AIza...) and Vertex AI Express Mode (AQ...) keys.",
    },
    "openrouter": {
        "id": "openrouter",
        "label": "OpenRouter (Free Models Available)",
        "free_tier": True,
        "requires_key": True,
        "default_model": "meta-llama/llama-3.3-70b-instruct:free",
        "base_url": "https://openrouter.ai/api/v1",
        "hint": "Free keys & :free models at openrouter.ai",
    },
    "openai": {
        "id": "openai",
        "label": "OpenAI (GPT-4o Mini / GPT-4.1)",
        "free_tier": False,
        "requires_key": True,
        "default_model": "gpt-4o-mini",
        "base_url": "https://api.openai.com/v1",
        "hint": "API key from platform.openai.com",
    },
    "anthropic": {
        "id": "anthropic",
        "label": "Anthropic (Claude)",
        "free_tier": False,
        "requires_key": True,
        "default_model": "claude-sonnet-4-20250514",
        "base_url": "https://api.anthropic.com/v1",
        "hint": "API key from console.anthropic.com",
    },
    "custom": {
        "id": "custom",
        "label": "Custom OpenAI-Compatible (Ollama / DeepSeek / Mistral)",
        "free_tier": True,
        "requires_key": False,
        "default_model": "llama3.2",
        "base_url": "",
        "hint": "Provide any OpenAI-compatible base URL (e.g. DeepSeek, Together, Mistral, Ollama).",
    },
}


@dataclass(frozen=True)
class AIConfig:
    provider: str
    api_key: str = ""
    model: str = ""
    base_url: str = ""

    @property
    def active_label(self) -> str:
        if self.provider == "policy" or (AI_PROVIDERS.get(self.provider, {}).get("requires_key") and not self.api_key):
            return "free-built-in"
        return f"{self.provider}:{self.model}" if self.model else self.provider


@dataclass(frozen=True)
class Settings:
    app_name: str = field(default_factory=lambda: os.getenv("APP_NAME", "AgentPulse"))
    app_env: str = field(default_factory=lambda: os.getenv("APP_ENV", "development"))
    api_key: str = field(default_factory=lambda: os.getenv("API_KEY", ""))
    public_demo: bool = field(default_factory=lambda: _bool("PUBLIC_DEMO", True))
    cors_origins_raw: tuple[str, ...] = field(default_factory=lambda: _csv("CORS_ORIGINS"))
    database_url: str = field(
        default_factory=lambda: (
            os.getenv("DATABASE_URL", "").strip()
            or os.getenv("POSTGRES_URL", "").strip()
            or os.getenv("POSTGRES_URL_NON_POOLING", "").strip()
            or os.getenv("POSTGRES_PRISMA_URL", "").strip()
        )
    )
    skip_auto_init: bool = field(default_factory=lambda: _bool("SKIP_AUTO_INIT", False))
    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379/0"))
    redis_configured: bool = field(default_factory=lambda: bool(os.getenv("REDIS_URL", "").strip()))
    celery_eager: bool = field(default_factory=lambda: _bool("CELERY_TASK_ALWAYS_EAGER", False))
    celery_default_queue: str = field(default_factory=lambda: os.getenv("CELERY_DEFAULT_QUEUE", "default"))
    celery_high_memory_queue: str = field(default_factory=lambda: os.getenv("CELERY_HIGH_MEMORY_QUEUE", "high-memory"))
    # Universal AI configuration (supports Groq, Gemini, OpenRouter, OpenAI, Anthropic, Custom)
    ai_provider: str = field(default_factory=lambda: os.getenv("AI_PROVIDER", "auto").strip().lower())
    ai_api_key: str = field(default_factory=lambda: os.getenv("AI_API_KEY", "").strip())
    ai_model: str = field(default_factory=lambda: os.getenv("AI_MODEL", "").strip())
    ai_base_url: str = field(default_factory=lambda: os.getenv("AI_BASE_URL", "").strip())
    groq_api_key: str = field(default_factory=lambda: os.getenv("GROQ_API_KEY", "").strip())
    gemini_api_key: str = field(default_factory=lambda: os.getenv("GEMINI_API_KEY", "").strip())
    openrouter_api_key: str = field(default_factory=lambda: os.getenv("OPENROUTER_API_KEY", "").strip())
    openai_api_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", "").strip())
    anthropic_api_key: str = field(default_factory=lambda: os.getenv("ANTHROPIC_API_KEY", "").strip())
    anthropic_model: str = field(default_factory=lambda: os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-20250514"))
    github_token: str = field(default_factory=lambda: os.getenv("GITHUB_TOKEN", "").strip())
    clerk_publishable_key: str = field(
        default_factory=lambda: (
            os.getenv("CLERK_PUBLISHABLE_KEY", "").strip()
            or os.getenv("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY", "").strip()
        )
    )
    clerk_secret_key: str = field(default_factory=lambda: os.getenv("CLERK_SECRET_KEY", "").strip())
    clerk_jwks_url: str = field(default_factory=lambda: os.getenv("CLERK_JWKS_URL", "").strip())
    require_auth: bool = field(default_factory=lambda: _bool("REQUIRE_AUTH", False))
    cron_secret: str = field(default_factory=lambda: os.getenv("CRON_SECRET", "").strip())
    default_alert_webhook_url: str = field(
        default_factory=lambda: (
            os.getenv("SLACK_WEBHOOK_URL", "").strip()
            or os.getenv("DISCORD_WEBHOOK_URL", "").strip()
            or os.getenv("ALERT_WEBHOOK_URL", "").strip()
        )
    )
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

    def resolve_ai_config(
        self,
        provider: str | None = None,
        api_key: str | None = None,
        model: str | None = None,
        base_url: str | None = None,
    ) -> AIConfig:
        chosen = (provider or "").strip().lower()
        key = (api_key or "").strip()
        mdl = (model or "").strip()
        url = (base_url or "").strip().rstrip("/")

        if chosen == "policy":
            return AIConfig(provider="policy", model="deterministic-v1")

        if chosen and chosen in AI_PROVIDERS and chosen != "policy":
            meta = AI_PROVIDERS[chosen]
            fallback_key = {
                "groq": self.groq_api_key,
                "gemini": self.gemini_api_key,
                "openrouter": self.openrouter_api_key,
                "openai": self.openai_api_key,
                "anthropic": self.anthropic_api_key,
                "custom": self.ai_api_key,
            }.get(chosen, "")
            final_key = key or (self.ai_api_key if self.ai_provider == chosen else "") or fallback_key
            final_model = mdl or (self.ai_model if self.ai_provider == chosen else "") or meta["default_model"]
            final_url = url or (self.ai_base_url if self.ai_provider == chosen else "") or meta["base_url"]
            if chosen == "custom" and not final_url:
                return AIConfig(provider="policy", model="deterministic-v1")
            if meta["requires_key"] and not final_key:
                return AIConfig(provider="policy", model="deterministic-v1")
            return AIConfig(provider=chosen, api_key=final_key, model=final_model, base_url=final_url)

        # Auto-detect from environment variables
        if self.ai_provider in AI_PROVIDERS and self.ai_provider != "policy":
            meta = AI_PROVIDERS[self.ai_provider]
            final_key = key or self.ai_api_key
            final_url = url or self.ai_base_url or meta["base_url"]
            final_model = mdl or self.ai_model or meta["default_model"]
            if (not meta["requires_key"] or final_key) and final_url:
                return AIConfig(provider=self.ai_provider, api_key=final_key, model=final_model, base_url=final_url)

        env_candidates = [
            ("groq", self.groq_api_key),
            ("gemini", self.gemini_api_key),
            ("openrouter", self.openrouter_api_key),
            ("openai", self.openai_api_key),
            ("anthropic", self.anthropic_api_key),
        ]
        for prov, env_key in env_candidates:
            if env_key:
                meta = AI_PROVIDERS[prov]
                default_mdl = self.anthropic_model if prov == "anthropic" else meta["default_model"]
                return AIConfig(
                    provider=prov,
                    api_key=env_key,
                    model=mdl or self.ai_model or default_mdl,
                    base_url=url or self.ai_base_url or meta["base_url"],
                )

        return AIConfig(provider="policy", model="deterministic-v1")


settings = Settings()
