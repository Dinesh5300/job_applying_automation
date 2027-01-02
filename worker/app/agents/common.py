"""Shared runtime-agent plumbing: task leasing, agent_runs, heartbeats, errors.

``process_next_task`` leases one queued task, records an ``agent_runs`` row and
running heartbeat, executes the handler in a transaction, and then atomically
completes the task or fails/requeues/dead-letters it. Errors are PII/secret
redacted before storage or logging.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
from job_db.models import AgentHeartbeat, AgentRun, DeadLetterJob, TaskQueue
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.policy.redaction import redact_pii
from app.queue import claim_next_task, complete_task, fail_task
from app.services.telegram import TelegramNotifier
from app.sources.http import HttpFetcher
from app.sources.robots import RobotsChecker

logger = logging.getLogger("app.agents")

DEFAULT_LEASE_SECONDS = 300
DEFAULT_RETRY_DELAY_SECONDS = 60
MAX_OUTPUT_ERROR_CHARS = 1500


@dataclass
class AgentDependencies:
    """Optional injected collaborators (tests / local smoke)."""

    http_client: httpx.Client | None = None
    fetcher: HttpFetcher | None = None
    robots_checker: RobotsChecker | None = None
    telegram_notifier: TelegramNotifier | None = None

    def now(self, override: datetime | None = None) -> datetime:
        if override is None:
            return datetime.now(UTC)
        if override.tzinfo is None:
            return override.replace(tzinfo=UTC)
        return override.astimezone(UTC)


@dataclass(frozen=True)
class TaskOutcome:
    task_id: int
    agent_name: str
    status: str  # succeeded | requeued | dead_letter | not_found
    agent_run_id: int | None
    output: dict[str, Any] | None = None
    error: str | None = None
    latency_ms: int | None = None

    @property
    def succeeded(self) -> bool:
        return self.status == "succeeded"

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "agent_name": self.agent_name,
            "status": self.status,
            "agent_run_id": self.agent_run_id,
            "output": self.output,
            "error": self.error,
            "latency_ms": self.latency_ms,
        }


TaskHandler = Callable[
    [Session, TaskQueue, Settings, AgentDependencies, datetime],
    dict[str, Any],
]


def safe_error(exc: BaseException) -> str:
    message = f"{type(exc).__name__}: {exc}"
    return redact_pii(message)[:MAX_OUTPUT_ERROR_CHARS]


def _utc_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _upsert_heartbeat(
    session: Session,
    agent_name: str,
    *,
    status_value: str,
    now: datetime,
    task_id: int | None,
    details: Mapping[str, Any] | None = None,
) -> AgentHeartbeat:
    heartbeat = session.get(AgentHeartbeat, agent_name)
    if heartbeat is None:
        heartbeat = AgentHeartbeat(agent_name=agent_name)
        session.add(heartbeat)
    heartbeat.status = status_value
    heartbeat.last_heartbeat_at = now
    heartbeat.current_task_id = task_id
    heartbeat.details = dict(details or {})
    session.flush()
    return heartbeat


def default_handlers() -> dict[str, TaskHandler]:
    # Imported lazily to avoid circular imports during module initialization.
    from app.agents.ranker import handle_ranker_task
    from app.agents.scout import handle_scout_task

    return {
        "scout_bulk": handle_scout_task,
        "scout_careers": handle_scout_task,
        "ranker": handle_ranker_task,
    }


def process_next_task(
    session_factory: sessionmaker[Session],
    settings: Settings,
    *,
    agent_name: str,
    worker_id: str,
    deps: AgentDependencies | None = None,
    handlers: Mapping[str, TaskHandler] | None = None,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
    retry_delay_seconds: int = DEFAULT_RETRY_DELAY_SECONDS,
    now: datetime | None = None,
) -> TaskOutcome | None:
    """Lease and execute one queued task for ``agent_name`` (None when idle)."""
    resolved_deps = deps or AgentDependencies()
    resolved_handlers = handlers or default_handlers()
    handler = resolved_handlers.get(agent_name)
    if handler is None:
        raise ValueError(f"no handler registered for agent: {agent_name!r}")
    moment = _utc_now(now)

    with session_factory() as claim_session:
        task = claim_next_task(
            claim_session,
            agent_name=agent_name,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            now=moment,
        )
        if task is None:
            claim_session.rollback()
            return None
        task_id = int(task.id)
        task_type = task.task_type
        task_payload = dict(task.payload or {})
        claim_session.commit()

    with session_factory() as run_session:
        run = AgentRun(
            agent_name=agent_name,
            task_id=task_id,
            status="running",
            input={"task_type": task_type, "payload": task_payload},
            started_at=moment,
        )
        run_session.add(run)
        run_session.flush()
        agent_run_id = int(run.id)
        _upsert_heartbeat(
            run_session,
            agent_name,
            status_value="running",
            now=moment,
            task_id=task_id,
            details={"task_type": task_type},
        )
        run_session.commit()

    started = time.perf_counter()
    try:
        with session_factory() as work_session:
            task = work_session.get(TaskQueue, task_id)
            if task is None or task.status != "leased":
                raise RuntimeError("task lease is not held")
            output = handler(work_session, task, settings, resolved_deps, moment)
            finished = _utc_now(now)
            latency_ms = max(0, int((time.perf_counter() - started) * 1000))
            complete_task(work_session, task_id, now=finished)
            run_row = work_session.get(AgentRun, agent_run_id)
            if run_row is not None:
                run_row.status = "succeeded"
                run_row.output = output
                run_row.error = None
                run_row.latency_ms = latency_ms
                run_row.finished_at = finished
            _upsert_heartbeat(
                work_session,
                agent_name,
                status_value="idle",
                now=finished,
                task_id=None,
                details={
                    "last_task_id": task_id,
                    "last_status": "succeeded",
                    "last_latency_ms": latency_ms,
                },
            )
            work_session.commit()
        logger.info(
            "agent task succeeded agent=%s task_id=%s latency_ms=%s",
            agent_name,
            task_id,
            latency_ms,
        )
        return TaskOutcome(
            task_id=task_id,
            agent_name=agent_name,
            status="succeeded",
            agent_run_id=agent_run_id,
            output=output,
            latency_ms=latency_ms,
        )
    except Exception as exc:  # noqa: BLE001 - every task failure must be recorded
        error = safe_error(exc)
        finished = _utc_now(now)
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        with session_factory() as fail_session:
            result = fail_task(
                fail_session,
                task_id,
                error,
                retry_delay_seconds=retry_delay_seconds,
                now=finished,
            )
            run_row = fail_session.get(AgentRun, agent_run_id)
            if run_row is not None:
                run_row.status = "dead_letter" if result == "dead_letter" else "failed"
                run_row.output = None
                run_row.error = error
                run_row.latency_ms = latency_ms
                run_row.finished_at = finished
            if result == "dead_letter":
                dead_letter = (
                    fail_session.execute(
                        select(DeadLetterJob)
                        .where(DeadLetterJob.task_id == task_id, DeadLetterJob.status == "open")
                        .order_by(DeadLetterJob.id.desc())
                    )
                    .scalars()
                    .first()
                )
                if dead_letter is not None and dead_letter.agent_run_id is None:
                    dead_letter.agent_run_id = agent_run_id
            _upsert_heartbeat(
                fail_session,
                agent_name,
                status_value="error" if result == "dead_letter" else "idle",
                now=finished,
                task_id=None,
                details={
                    "last_task_id": task_id,
                    "last_status": result,
                    "last_error": error,
                },
            )
            fail_session.commit()
        logger.warning(
            "agent task failed agent=%s task_id=%s status=%s error=%s",
            agent_name,
            task_id,
            result,
            error,
        )
        return TaskOutcome(
            task_id=task_id,
            agent_name=agent_name,
            status=result,
            agent_run_id=agent_run_id,
            error=error,
            latency_ms=latency_ms,
        )


__all__ = [
    "AgentDependencies",
    "DEFAULT_LEASE_SECONDS",
    "DEFAULT_RETRY_DELAY_SECONDS",
    "TaskHandler",
    "TaskOutcome",
    "default_handlers",
    "process_next_task",
    "safe_error",
]
