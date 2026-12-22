from __future__ import annotations

import json
import logging
import threading
import uuid
from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    and_,
    create_engine,
    exists,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker
from sqlalchemy.pool import StaticPool

from config import settings

logger = logging.getLogger("agentpulse.database")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TaskLog(Base):
    __tablename__ = "task_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_type: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(24), index=True)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    result_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    error_type: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    worker: Mapped[str] = mapped_column(String(128), default="inline")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    duration_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decisions: Mapped[list["AgentDecision"]] = relationship(back_populates="task", cascade="all, delete-orphan")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_type": self.task_type,
            "status": self.status,
            "payload": json.loads(self.payload_json or "{}"),
            "result": json.loads(self.result_json) if self.result_json else None,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "worker": self.worker,
            "attempts": self.attempts,
            "duration_ms": self.duration_ms,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
        }


class AgentDecision(Base):
    __tablename__ = "agent_decisions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("task_logs.id"), index=True)
    attempt: Mapped[int] = mapped_column(Integer, default=1)
    action: Mapped[str] = mapped_column(String(32), index=True)
    reasoning: Mapped[str] = mapped_column(Text)
    postmortem: Mapped[str] = mapped_column(Text)
    confidence: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(32), default="heuristic")
    mode: Mapped[str] = mapped_column(String(24), default="manual")
    published: Mapped[bool] = mapped_column(default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    task: Mapped[TaskLog] = relationship(back_populates="decisions")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task_id": self.task_id,
            "attempt": self.attempt,
            "action": self.action,
            "reasoning": self.reasoning,
            "postmortem": self.postmortem,
            "confidence": self.confidence,
            "source": self.source,
            "mode": self.mode,
            "published": self.published,
            "created_at": self.created_at.isoformat(),
        }


class SystemConfig(Base):
    __tablename__ = "system_config"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


engine_kwargs: dict[str, Any] = {"pool_pre_ping": True}
if settings.resolved_database_url.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
if settings.resolved_database_url == "sqlite:///:memory:":
    engine_kwargs["poolclass"] = StaticPool
engine = create_engine(settings.resolved_database_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

_init_lock = threading.Lock()
_initialized = False


def init() -> None:
    global _initialized
    with _init_lock:
        Base.metadata.create_all(engine)
        _ensure_schema_columns()
        _initialized = True


def _ensure_schema_columns() -> None:
    inspector = inspect(engine)
    if "agent_decisions" not in inspector.get_table_names():
        return
    columns = {column["name"] for column in inspector.get_columns("agent_decisions")}
    if "attempt" not in columns:
        with engine.begin() as connection:
            connection.execute(text("ALTER TABLE agent_decisions ADD COLUMN attempt INTEGER NOT NULL DEFAULT 1"))
        logger.info("Added missing 'attempt' column to agent_decisions table")
    if "mode" not in columns:
        with engine.begin() as connection:
            connection.execute(
                text("ALTER TABLE agent_decisions ADD COLUMN mode VARCHAR(24) NOT NULL DEFAULT 'manual'")
            )
        logger.info("Added missing 'mode' column to agent_decisions table")


def ensure_initialized() -> None:
    if _initialized or settings.skip_auto_init:
        return
    init()


def _session() -> Session:
    ensure_initialized()
    return SessionLocal()


def check_database_health() -> bool:
    try:
        ensure_initialized()
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.warning("Database health check failed: %s", exc)
        return False


def create_task(task_type: str, payload: dict[str, Any], worker: str = "inline") -> dict[str, Any]:
    task = TaskLog(
        id=str(uuid.uuid4()),
        task_type=task_type,
        status="PENDING",
        payload_json=json.dumps(payload),
        worker=worker,
    )
    with _session() as session:
        session.add(task)
        session.commit()
        return task.to_dict()


def update_task(task_id: str, **fields: Any) -> dict[str, Any] | None:
    with _session() as session:
        task = session.get(TaskLog, task_id)
        if not task:
            return None
        for key, value in fields.items():
            if key in {"payload", "result"}:
                setattr(task, f"{key}_json", json.dumps(value))
            elif hasattr(task, key):
                setattr(task, key, value)
        task.updated_at = utcnow()
        session.commit()
        return task.to_dict()


def get_task(task_id: str) -> dict[str, Any] | None:
    with _session() as session:
        task = session.get(TaskLog, task_id)
        return task.to_dict() if task else None


def list_tasks(status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    with _session() as session:
        query = select(TaskLog).order_by(TaskLog.created_at.desc()).limit(limit)
        if status:
            query = query.where(TaskLog.status == status)
        return [item.to_dict() for item in session.scalars(query)]


def unresolved_failures(limit: int = 100, undecided_only: bool = False) -> list[dict[str, Any]]:
    with _session() as session:
        query = select(TaskLog).where(TaskLog.status == "FAILED", TaskLog.resolved_at.is_(None))
        if undecided_only:
            has_decision = exists(
                select(AgentDecision.id).where(
                    and_(
                        AgentDecision.task_id == TaskLog.id,
                        AgentDecision.attempt == TaskLog.attempts,
                    )
                )
            )
            query = query.where(~has_decision)
        query = query.order_by(TaskLog.created_at.asc()).limit(limit)
        return [item.to_dict() for item in session.scalars(query)]


def get_decision_for_attempt(task_id: str, attempt: int) -> dict[str, Any] | None:
    with _session() as session:
        query = (
            select(AgentDecision)
            .where(AgentDecision.task_id == task_id, AgentDecision.attempt == attempt)
            .order_by(AgentDecision.created_at.desc())
            .limit(1)
        )
        record = session.scalar(query)
        return record.to_dict() if record else None


def save_decision(
    task_id: str,
    decision: dict[str, Any],
    attempt: int = 1,
    mode: str = "manual",
) -> dict[str, Any]:
    record = AgentDecision(
        id=str(uuid.uuid4()),
        task_id=task_id,
        attempt=attempt,
        action=decision["action"],
        reasoning=decision["reasoning"],
        postmortem=decision["postmortem"],
        confidence=float(decision["confidence"]),
        source=decision.get("source", "heuristic"),
        mode=mode,
        published=bool(decision.get("published", False)),
    )
    with _session() as session:
        session.add(record)
        session.commit()
        return record.to_dict()


def get_autopilot_config() -> dict[str, Any]:
    default_cfg = {
        "enabled": settings.autopilot_enabled,
        "min_confidence": settings.autopilot_min_confidence,
    }
    with _session() as session:
        row = session.get(SystemConfig, "autopilot")
        if not row:
            return default_cfg
        saved = json.loads(row.value_json or "{}")
        return {
            "enabled": bool(saved.get("enabled", default_cfg["enabled"])),
            "min_confidence": float(saved.get("min_confidence", default_cfg["min_confidence"])),
        }


def set_autopilot_config(enabled: bool, min_confidence: float | None = None) -> dict[str, Any]:
    current = get_autopilot_config()
    updated = {
        "enabled": bool(enabled),
        "min_confidence": round(
            max(0.5, min(0.99, float(min_confidence if min_confidence is not None else current["min_confidence"]))),
            2,
        ),
    }
    with _session() as session:
        row = session.get(SystemConfig, "autopilot")
        if row:
            row.value_json = json.dumps(updated)
            row.updated_at = utcnow()
        else:
            session.add(SystemConfig(key="autopilot", value_json=json.dumps(updated)))
        session.commit()
    return updated


def mark_decision_published(decision_id: str) -> None:
    with _session() as session:
        decision = session.get(AgentDecision, decision_id)
        if decision:
            decision.published = True
            session.commit()


def list_decisions(limit: int = 100) -> list[dict[str, Any]]:
    with _session() as session:
        query = select(AgentDecision).order_by(AgentDecision.created_at.desc()).limit(limit)
        return [item.to_dict() for item in session.scalars(query)]


def dashboard_stats() -> dict[str, Any]:
    with _session() as session:
        total = session.scalar(select(func.count()).select_from(TaskLog)) or 0
        by_status = dict(
            session.execute(select(TaskLog.status, func.count()).group_by(TaskLog.status)).all()
        )
        decisions = session.scalar(select(func.count()).select_from(AgentDecision)) or 0
        auto_decisions = (
            session.scalar(
                select(func.count()).select_from(AgentDecision).where(AgentDecision.mode == "autonomous")
            )
            or 0
        )
        avg_confidence = session.scalar(select(func.avg(AgentDecision.confidence))) or 0
        action_rows = session.execute(
            select(AgentDecision.action, func.count()).group_by(AgentDecision.action)
        ).all()
        escalated = by_status.get("ESCALATED", 0)
        dead_lettered = by_status.get("DEAD_LETTERED", 0)
        resolved = by_status.get("RESOLVED", 0) + escalated + dead_lettered
        return {
            "total": total,
            "pending": by_status.get("PENDING", 0),
            "running": by_status.get("RUNNING", 0),
            "success": by_status.get("SUCCESS", 0),
            "failure": by_status.get("FAILED", 0),
            "escalated": escalated,
            "dead_lettered": dead_lettered,
            "resolved": resolved,
            "decisions": decisions,
            "autonomous_decisions": auto_decisions,
            "success_rate": round((by_status.get("SUCCESS", 0) / total * 100), 1) if total else 0,
            "avg_confidence": round(float(avg_confidence) * 100, 1),
            "actions": {name: count for name, count in action_rows},
        }
