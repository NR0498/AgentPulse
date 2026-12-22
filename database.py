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
    delete,
    exists,
    func,
    inspect,
    select,
    text,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, relationship, sessionmaker
from sqlalchemy.pool import NullPool, StaticPool

from config import settings

logger = logging.getLogger("agentpulse.database")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TaskLog(Base):
    __tablename__ = "task_logs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(128), default="demo", index=True)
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
            "owner_id": self.owner_id,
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

    key: Mapped[str] = mapped_column(String(192), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class MonitorTarget(Base):
    __tablename__ = "monitor_targets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    owner_id: Mapped[str] = mapped_column(String(128), default="demo", index=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(32), index=True)
    target: Mapped[str] = mapped_column(String(500))
    last_status: Mapped[str] = mapped_column(String(24), default="UNCHECKED")
    last_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "owner_id": self.owner_id,
            "name": self.name,
            "kind": self.kind,
            "target": self.target,
            "last_status": self.last_status,
            "last_message": self.last_message,
            "last_checked_at": self.last_checked_at.isoformat() if self.last_checked_at else None,
            "created_at": self.created_at.isoformat(),
        }


_db_url = settings.resolved_database_url
engine_kwargs: dict[str, Any] = {"pool_pre_ping": True}
if _db_url.startswith("sqlite"):
    engine_kwargs["connect_args"] = {"check_same_thread": False}
    if _db_url == "sqlite:///:memory:":
        engine_kwargs["poolclass"] = StaticPool
elif _db_url.startswith("postgresql"):
    if _db_url.startswith("postgresql+psycopg"):
        # Disable server-side prepared statements for Supavisor / PgBouncer transaction poolers.
        engine_kwargs["connect_args"] = {"prepare_threshold": None}
    if settings.is_vercel:
        # Avoid exhausting free-tier Postgres connection pools in serverless functions.
        engine_kwargs["poolclass"] = NullPool
engine = create_engine(_db_url, **engine_kwargs)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)

_init_lock = threading.Lock()
_initialized = False


def init() -> None:
    global _initialized
    with _init_lock:
        try:
            Base.metadata.create_all(engine)
        except IntegrityError as exc:
            # Handle concurrent serverless cold starts racing on CREATE TABLE IF NOT EXISTS in Postgres.
            if "pg_type_typname_nsp_index" not in str(exc) and "already exists" not in str(exc):
                raise
            logger.info("Concurrent table initialization detected; continuing")
        _ensure_schema_columns()
        _initialized = True


def _ensure_schema_columns() -> None:
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())

    if "agent_decisions" in tables:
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

    if "task_logs" in tables:
        columns = {column["name"] for column in inspector.get_columns("task_logs")}
        if "owner_id" not in columns:
            with engine.begin() as connection:
                connection.execute(
                    text("ALTER TABLE task_logs ADD COLUMN owner_id VARCHAR(128) NOT NULL DEFAULT 'demo'")
                )
            logger.info("Added missing 'owner_id' column to task_logs table")

    if "monitor_targets" in tables:
        columns = {column["name"] for column in inspector.get_columns("monitor_targets")}
        if "owner_id" not in columns:
            with engine.begin() as connection:
                connection.execute(
                    text("ALTER TABLE monitor_targets ADD COLUMN owner_id VARCHAR(128) NOT NULL DEFAULT 'demo'")
                )
            logger.info("Added missing 'owner_id' column to monitor_targets table")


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


def create_task(
    task_type: str,
    payload: dict[str, Any],
    worker: str = "inline",
    owner_id: str = "demo",
    status: str = "PENDING",
    attempts: int = 0,
    error_type: str | None = None,
    error_message: str | None = None,
) -> dict[str, Any]:
    task = TaskLog(
        id=str(uuid.uuid4()),
        owner_id=owner_id,
        task_type=task_type,
        status=status,
        payload_json=json.dumps(payload),
        worker=worker,
        attempts=attempts,
        error_type=error_type,
        error_message=error_message,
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


def get_task(task_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
    with _session() as session:
        task = session.get(TaskLog, task_id)
        if not task:
            return None
        if owner_id is not None and task.owner_id != owner_id:
            return None
        return task.to_dict()


def list_tasks(
    status: str | None = None,
    limit: int = 100,
    owner_id: str | None = "demo",
) -> list[dict[str, Any]]:
    with _session() as session:
        query = select(TaskLog).order_by(TaskLog.created_at.desc()).limit(limit)
        if owner_id is not None:
            query = query.where(TaskLog.owner_id == owner_id)
        if status:
            query = query.where(TaskLog.status == status)
        return [item.to_dict() for item in session.scalars(query)]


def unresolved_failures(
    limit: int = 100,
    undecided_only: bool = False,
    owner_id: str | None = None,
) -> list[dict[str, Any]]:
    with _session() as session:
        query = select(TaskLog).where(TaskLog.status == "FAILED", TaskLog.resolved_at.is_(None))
        if owner_id is not None:
            query = query.where(TaskLog.owner_id == owner_id)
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


def mark_decision_published(decision_id: str) -> None:
    with _session() as session:
        decision = session.get(AgentDecision, decision_id)
        if decision:
            decision.published = True
            session.commit()


def list_decisions(limit: int = 100, owner_id: str | None = None) -> list[dict[str, Any]]:
    with _session() as session:
        query = select(AgentDecision)
        if owner_id is not None:
            query = query.join(TaskLog, AgentDecision.task_id == TaskLog.id).where(TaskLog.owner_id == owner_id)
        query = query.order_by(AgentDecision.created_at.desc()).limit(limit)
        return [item.to_dict() for item in session.scalars(query)]


def get_autopilot_config(owner_id: str = "demo") -> dict[str, Any]:
    default_cfg = {
        "enabled": settings.autopilot_enabled,
        "min_confidence": settings.autopilot_min_confidence,
    }
    key = f"autopilot:{owner_id}"
    with _session() as session:
        row = session.get(SystemConfig, key)
        if not row and owner_id == "demo":
            row = session.get(SystemConfig, "autopilot")
        if not row:
            return default_cfg
        saved = json.loads(row.value_json or "{}")
        return {
            "enabled": bool(saved.get("enabled", default_cfg["enabled"])),
            "min_confidence": float(saved.get("min_confidence", default_cfg["min_confidence"])),
        }


def set_autopilot_config(
    enabled: bool,
    min_confidence: float | None = None,
    owner_id: str = "demo",
) -> dict[str, Any]:
    current = get_autopilot_config(owner_id=owner_id)
    updated = {
        "enabled": bool(enabled),
        "min_confidence": round(
            max(0.5, min(0.99, float(min_confidence if min_confidence is not None else current["min_confidence"]))),
            2,
        ),
    }
    key = f"autopilot:{owner_id}"
    with _session() as session:
        row = session.get(SystemConfig, key)
        if row:
            row.value_json = json.dumps(updated)
            row.updated_at = utcnow()
        else:
            session.add(SystemConfig(key=key, value_json=json.dumps(updated)))
        session.commit()
    return updated


def get_alert_config(owner_id: str = "demo") -> dict[str, Any]:
    default_url = settings.default_alert_webhook_url if owner_id == "demo" else ""
    default_cfg = {
        "webhook_url": default_url,
        "notify_on_failure": True,
        "notify_on_escalate": True,
        "notify_on_auto_heal": False,
    }
    key = f"alerts:{owner_id}"
    with _session() as session:
        row = session.get(SystemConfig, key)
        if not row:
            return default_cfg
        saved = json.loads(row.value_json or "{}")
        return {
            "webhook_url": str(saved.get("webhook_url", default_cfg["webhook_url"]) or "").strip(),
            "notify_on_failure": bool(saved.get("notify_on_failure", True)),
            "notify_on_escalate": bool(saved.get("notify_on_escalate", True)),
            "notify_on_auto_heal": bool(saved.get("notify_on_auto_heal", False)),
        }


def set_alert_config(
    webhook_url: str | None = None,
    notify_on_failure: bool | None = None,
    notify_on_escalate: bool | None = None,
    notify_on_auto_heal: bool | None = None,
    owner_id: str = "demo",
) -> dict[str, Any]:
    current = get_alert_config(owner_id=owner_id)
    updated = {
        "webhook_url": current["webhook_url"] if webhook_url is None else webhook_url.strip(),
        "notify_on_failure": current["notify_on_failure"] if notify_on_failure is None else bool(notify_on_failure),
        "notify_on_escalate": current["notify_on_escalate"] if notify_on_escalate is None else bool(notify_on_escalate),
        "notify_on_auto_heal": (
            current["notify_on_auto_heal"] if notify_on_auto_heal is None else bool(notify_on_auto_heal)
        ),
    }
    key = f"alerts:{owner_id}"
    with _session() as session:
        row = session.get(SystemConfig, key)
        if row:
            row.value_json = json.dumps(updated)
            row.updated_at = utcnow()
        else:
            session.add(SystemConfig(key=key, value_json=json.dumps(updated)))
        session.commit()
    return updated


def create_monitor(name: str, kind: str, target: str, owner_id: str = "demo") -> dict[str, Any]:
    monitor = MonitorTarget(
        id=str(uuid.uuid4()),
        owner_id=owner_id,
        name=name.strip(),
        kind=kind,
        target=target.strip(),
        last_status="UNCHECKED",
    )
    with _session() as session:
        session.add(monitor)
        session.commit()
        return monitor.to_dict()


def list_monitors(limit: int = 50, owner_id: str | None = None) -> list[dict[str, Any]]:
    with _session() as session:
        query = select(MonitorTarget).order_by(MonitorTarget.created_at.desc()).limit(limit)
        if owner_id is not None:
            query = query.where(MonitorTarget.owner_id == owner_id)
        return [item.to_dict() for item in session.scalars(query)]


def get_monitor(monitor_id: str, owner_id: str | None = None) -> dict[str, Any] | None:
    with _session() as session:
        monitor = session.get(MonitorTarget, monitor_id)
        if not monitor:
            return None
        if owner_id is not None and monitor.owner_id != owner_id:
            return None
        return monitor.to_dict()


def update_monitor(monitor_id: str, **fields: Any) -> dict[str, Any] | None:
    with _session() as session:
        monitor = session.get(MonitorTarget, monitor_id)
        if not monitor:
            return None
        for key, value in fields.items():
            if hasattr(monitor, key):
                setattr(monitor, key, value)
        session.commit()
        return monitor.to_dict()


def delete_monitor(monitor_id: str, owner_id: str | None = None) -> bool:
    with _session() as session:
        monitor = session.get(MonitorTarget, monitor_id)
        if not monitor:
            return False
        if owner_id is not None and monitor.owner_id != owner_id:
            return False
        session.delete(monitor)
        session.commit()
        return True


def reset_workspace(owner_id: str = "demo", include_monitors: bool = False) -> dict[str, Any]:
    with _session() as session:
        task_ids = list(session.scalars(select(TaskLog.id).where(TaskLog.owner_id == owner_id)))
        deleted_decisions = 0
        if task_ids:
            res_d = session.execute(delete(AgentDecision).where(AgentDecision.task_id.in_(task_ids)))
            deleted_decisions = res_d.rowcount or 0
        res_t = session.execute(delete(TaskLog).where(TaskLog.owner_id == owner_id))
        deleted_tasks = res_t.rowcount or 0
        deleted_monitors = 0
        if include_monitors:
            res_m = session.execute(delete(MonitorTarget).where(MonitorTarget.owner_id == owner_id))
            deleted_monitors = res_m.rowcount or 0
        session.commit()
        return {
            "deleted_tasks": deleted_tasks,
            "deleted_decisions": deleted_decisions,
            "deleted_monitors": deleted_monitors,
        }


def dashboard_stats(owner_id: str | None = "demo") -> dict[str, Any]:
    with _session() as session:
        task_filter = [TaskLog.owner_id == owner_id] if owner_id is not None else []
        total = session.scalar(select(func.count()).select_from(TaskLog).where(*task_filter)) or 0
        by_status = dict(
            session.execute(
                select(TaskLog.status, func.count()).where(*task_filter).group_by(TaskLog.status)
            ).all()
        )
        decision_query = select(func.count()).select_from(AgentDecision)
        auto_query = select(func.count()).select_from(AgentDecision).where(AgentDecision.mode == "autonomous")
        avg_query = select(func.avg(AgentDecision.confidence))
        action_query = select(AgentDecision.action, func.count())
        if owner_id is not None:
            decision_query = decision_query.join(TaskLog, AgentDecision.task_id == TaskLog.id).where(
                TaskLog.owner_id == owner_id
            )
            auto_query = auto_query.join(TaskLog, AgentDecision.task_id == TaskLog.id).where(
                TaskLog.owner_id == owner_id
            )
            avg_query = avg_query.join(TaskLog, AgentDecision.task_id == TaskLog.id).where(
                TaskLog.owner_id == owner_id
            )
            action_query = action_query.join(TaskLog, AgentDecision.task_id == TaskLog.id).where(
                TaskLog.owner_id == owner_id
            )
        decisions = session.scalar(decision_query) or 0
        auto_decisions = session.scalar(auto_query) or 0
        avg_confidence = session.scalar(avg_query) or 0
        action_rows = session.execute(action_query.group_by(AgentDecision.action)).all()

        monitor_filter = [MonitorTarget.owner_id == owner_id] if owner_id is not None else []
        monitors_count = session.scalar(select(func.count()).select_from(MonitorTarget).where(*monitor_filter)) or 0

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
            "monitors_count": monitors_count,
            "success_rate": round((by_status.get("SUCCESS", 0) / total * 100), 1) if total else 0,
            "avg_confidence": round(float(avg_confidence) * 100, 1),
            "actions": {name: count for name, count in action_rows},
        }
