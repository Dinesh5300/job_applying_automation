"""Durable Postgres task queue using SELECT ... FOR UPDATE SKIP LOCKED.

Callers own the transaction: commit after claiming/finishing so that concurrent
workers can skip locked rows instead of blocking or double-claiming.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from job_db.models import DeadLetterJob, TaskQueue
from sqlalchemy import select, update
from sqlalchemy.orm import Session

ALLOWED_AGENTS: frozenset[str] = frozenset(
    {"scout_bulk", "scout_careers", "ranker", "tailor", "executor", "tracker", "watchdog"}
)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def enqueue_task(
    session: Session,
    *,
    agent_name: str,
    task_type: str,
    payload: Mapping[str, Any] | None = None,
    event_name: str | None = None,
    priority: int = 0,
    max_attempts: int = 3,
    available_at: datetime | None = None,
    dedupe_key: str | None = None,
) -> TaskQueue:
    if agent_name not in ALLOWED_AGENTS:
        raise ValueError(f"unknown agent_name: {agent_name!r}")
    if not task_type.strip():
        raise ValueError("task_type is required")
    if priority < 0:
        raise ValueError("priority must be >= 0")
    if max_attempts <= 0:
        raise ValueError("max_attempts must be > 0")
    task = TaskQueue(
        agent_name=agent_name,
        task_type=task_type,
        event_name=event_name,
        payload=dict(payload or {}),
        priority=priority,
        max_attempts=max_attempts,
        available_at=available_at or _utcnow(),
        dedupe_key=dedupe_key,
    )
    session.add(task)
    session.flush()
    return task


def claim_next_task(
    session: Session,
    *,
    agent_name: str,
    worker_id: str,
    lease_seconds: int = 300,
    now: datetime | None = None,
) -> TaskQueue | None:
    """Lease the highest-priority available queued task for this agent, if any."""
    if agent_name not in ALLOWED_AGENTS:
        raise ValueError(f"unknown agent_name: {agent_name!r}")
    if not worker_id.strip():
        raise ValueError("worker_id is required")
    if lease_seconds <= 0:
        raise ValueError("lease_seconds must be > 0")
    moment = now or _utcnow()

    candidate_id = (
        select(TaskQueue.id)
        .where(
            TaskQueue.agent_name == agent_name,
            TaskQueue.status == "queued",
            TaskQueue.available_at <= moment,
        )
        .order_by(TaskQueue.priority.desc(), TaskQueue.available_at.asc(), TaskQueue.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    stmt = (
        update(TaskQueue)
        .where(TaskQueue.id == candidate_id)
        .values(
            status="leased",
            leased_by=worker_id,
            lease_expires_at=moment + timedelta(seconds=lease_seconds),
            attempts=TaskQueue.attempts + 1,
            updated_at=moment,
        )
        .returning(TaskQueue)
    )
    return session.execute(stmt).scalar_one_or_none()


def complete_task(session: Session, task_id: int, *, now: datetime | None = None) -> bool:
    """Mark a leased task succeeded. Returns False when it was not leased."""
    moment = now or _utcnow()
    task = session.execute(
        select(TaskQueue)
        .where(TaskQueue.id == task_id, TaskQueue.status == "leased")
        .with_for_update()
    ).scalar_one_or_none()
    if task is None:
        return False
    task.status = "succeeded"
    task.completed_at = moment
    task.updated_at = moment
    task.leased_by = None
    task.lease_expires_at = None
    session.flush()
    return True


def fail_task(
    session: Session,
    task_id: int,
    error: str,
    *,
    retry_delay_seconds: int = 0,
    now: datetime | None = None,
) -> str:
    """Requeue a leased task for retry, or dead-letter it after max_attempts.

    Returns one of: "requeued", "dead_letter", "not_found".
    Caller must commit.
    """
    if retry_delay_seconds < 0:
        raise ValueError("retry_delay_seconds must be >= 0")
    moment = now or _utcnow()
    task = session.execute(
        select(TaskQueue).where(TaskQueue.id == task_id).with_for_update()
    ).scalar_one_or_none()
    if task is None or task.status != "leased":
        return "not_found"
    safe_error = error[:2000]
    if task.attempts >= task.max_attempts:
        task.status = "dead_letter"
        task.last_error = safe_error
        task.leased_by = None
        task.lease_expires_at = None
        task.updated_at = moment
        session.add(
            DeadLetterJob(
                task_id=task.id,
                agent_name=task.agent_name,
                payload=task.payload,
                error=safe_error,
                attempts=task.attempts,
                status="open",
            )
        )
        session.flush()
        return "dead_letter"
    task.status = "queued"
    task.last_error = safe_error
    task.leased_by = None
    task.lease_expires_at = None
    task.available_at = moment + timedelta(seconds=retry_delay_seconds)
    task.updated_at = moment
    session.flush()
    return "requeued"


def reclaim_expired_leases(
    session: Session,
    *,
    now: datetime | None = None,
    retry_delay_seconds: int = 0,
) -> dict[str, int]:
    """Requeue expired leases, dead-lettering tasks that exhausted max_attempts."""
    moment = now or _utcnow()
    expired = (
        session.execute(
            select(TaskQueue)
            .where(TaskQueue.status == "leased", TaskQueue.lease_expires_at <= moment)
            .order_by(TaskQueue.id)
            .with_for_update(skip_locked=True)
        )
        .scalars()
        .all()
    )
    requeued = 0
    dead_lettered = 0
    for task in expired:
        if task.attempts >= task.max_attempts:
            task.status = "dead_letter"
            task.last_error = "lease expired after max attempts"
            task.leased_by = None
            task.lease_expires_at = None
            task.updated_at = moment
            session.add(
                DeadLetterJob(
                    task_id=task.id,
                    agent_name=task.agent_name,
                    payload=task.payload,
                    error="lease expired after max attempts",
                    attempts=task.attempts,
                    status="open",
                )
            )
            dead_lettered += 1
        else:
            task.status = "queued"
            task.last_error = "lease expired"
            task.leased_by = None
            task.lease_expires_at = None
            task.available_at = moment + timedelta(seconds=retry_delay_seconds)
            task.updated_at = moment
            requeued += 1
    session.flush()
    return {"requeued": requeued, "dead_lettered": dead_lettered}
