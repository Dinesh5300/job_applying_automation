"""Scout scheduler + agent runner (CLI: ``python -m app.agents.runner --once``).

Phase 3 drains only ``scout_bulk``, ``scout_careers`` and ``ranker`` tasks.
``tailor`` tasks enqueued for scores >= 60 remain durably queued until Phase 4.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import time
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime
from types import FrameType
from typing import Any

from job_db.models import ScoutCursor, TaskQueue
from job_db.session import check_connection, make_engine, make_session_factory
from sqlalchemy import select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.common import (
    AgentDependencies,
    TaskHandler,
    default_handlers,
    process_next_task,
)
from app.config import Settings, get_settings
from app.logging_setup import configure_logging
from app.queue import enqueue_task, reclaim_expired_leases
from app.sources.targets import ScoutTarget, parse_scout_targets

logger = logging.getLogger("app.agents.runner")

DRAIN_AGENTS: tuple[str, ...] = ("scout_bulk", "scout_careers", "ranker")


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _active_or_existing_scout_dedupe(session: Session, dedupe_key: str) -> bool:
    task_id = session.execute(
        select(TaskQueue.id).where(TaskQueue.dedupe_key == dedupe_key).limit(1)
    ).scalar_one_or_none()
    return task_id is not None


def schedule_due_scouts(
    session: Session,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> list[TaskQueue]:
    """Enqueue one durable scout task per due target and commit.

    A target is due when it has no cursor or its ``last_checked_at`` is at least
    ``SCOUT_INTERVAL_SECONDS`` old. The dedupe key includes a time bucket so a
    crash/replay cannot enqueue two scout tasks for the same interval.
    """
    if settings.automation_paused:
        session.rollback()
        return []
    targets: list[ScoutTarget] = parse_scout_targets(settings.scout_targets)
    if not targets:
        session.rollback()
        return []
    moment = _utc(now)
    interval = max(1, int(settings.scout_interval_seconds))
    bucket = int(moment.timestamp()) // interval
    scheduled: list[TaskQueue] = []
    for target in targets:
        cursor = session.execute(
            select(ScoutCursor).where(ScoutCursor.target_key == target.target_key)
        ).scalar_one_or_none()
        if cursor is not None and cursor.last_checked_at is not None:
            elapsed = (moment - _utc(cursor.last_checked_at)).total_seconds()
            if elapsed < interval:
                continue
        dedupe_key = f"scout:{target.target_key}:{bucket}"
        if _active_or_existing_scout_dedupe(session, dedupe_key):
            continue
        try:
            with session.begin_nested():
                task = enqueue_task(
                    session,
                    agent_name=target.agent_name,
                    task_type="fetch_careers" if target.platform == "careers" else "fetch_board",
                    event_name="scout.requested",
                    payload={**target.to_payload(), "trigger": "schedule"},
                    priority=10,
                    available_at=moment,
                    dedupe_key=dedupe_key,
                )
                session.flush()
        except IntegrityError:
            continue
        scheduled.append(task)
    session.commit()
    return scheduled


def run_once(
    engine: Engine,
    settings: Settings,
    *,
    deps: AgentDependencies | None = None,
    handlers: dict[str, TaskHandler] | None = None,
    worker_id: str | None = None,
    now: datetime | None = None,
    max_tasks: int = 10_000,
) -> dict[str, Any]:
    """Schedule due scouts and drain available scout/ranker tasks once."""
    resolved_deps = deps or AgentDependencies()
    resolved_handlers = handlers or default_handlers()
    resolved_worker = worker_id or f"runner-{os.getpid()}"
    moment = _utc(now)
    summary: dict[str, Any] = {
        "paused": False,
        "scheduled_targets": [],
        "scheduled_scout_task_ids": [],
        "reaped_leases": {"requeued": 0, "dead_lettered": 0},
        "tasks_processed": 0,
        "by_agent": {},
        "succeeded": 0,
        "requeued": 0,
        "dead_letter": 0,
        "errors": [],
        "listings_seen": 0,
        "listings_inserted": 0,
        "duplicates": 0,
        "fuzzy_review": 0,
        "scores_created": 0,
        "hard_rejected": 0,
        "tailor_tasks_enqueued": 0,
        "alerts_sent": 0,
    }
    if settings.automation_paused:
        summary["paused"] = True
        return summary

    factory = make_session_factory(engine)
    with factory() as schedule_session:
        scheduled = schedule_due_scouts(schedule_session, settings, now=moment)
    summary["scheduled_scout_task_ids"] = [int(task.id) for task in scheduled]
    summary["scheduled_targets"] = [
        str((task.payload or {}).get("target_key", "")) for task in scheduled
    ]

    with factory() as reclaim_session:
        summary["reaped_leases"] = reclaim_expired_leases(
            reclaim_session, now=moment, retry_delay_seconds=60
        )
        reclaim_session.commit()

    by_agent: Counter[str] = Counter()
    errors: list[str] = []
    processed = 0
    while processed < max_tasks:
        did_work = False
        for agent_name in DRAIN_AGENTS:
            outcome = process_next_task(
                factory,
                settings,
                agent_name=agent_name,
                worker_id=resolved_worker,
                deps=resolved_deps,
                handlers=resolved_handlers,
                now=moment,
            )
            if outcome is None:
                continue
            did_work = True
            processed += 1
            by_agent[agent_name] += 1
            if outcome.status == "succeeded":
                summary["succeeded"] += 1
                output = outcome.output or {}
                if agent_name in ("scout_bulk", "scout_careers"):
                    summary["listings_seen"] += int(output.get("listings_seen") or 0)
                    summary["listings_inserted"] += int(output.get("inserted") or 0)
                    summary["duplicates"] += int(output.get("duplicate") or 0)
                    summary["fuzzy_review"] += int(output.get("fuzzy_review") or 0)
                elif agent_name == "ranker" and not output.get("already_scored"):
                    summary["scores_created"] += 1
                    if output.get("hard_rejected"):
                        summary["hard_rejected"] += 1
                    if output.get("tailor_task_enqueued"):
                        summary["tailor_tasks_enqueued"] += 1
                    alert = output.get("telegram_alert")
                    if isinstance(alert, dict) and alert.get("sent"):
                        summary["alerts_sent"] += 1
            elif outcome.status == "requeued":
                summary["requeued"] += 1
                if outcome.error:
                    errors.append(outcome.error)
            elif outcome.status == "dead_letter":
                summary["dead_letter"] += 1
                if outcome.error:
                    errors.append(outcome.error)
            break
        if not did_work:
            break
    summary["tasks_processed"] = processed
    summary["by_agent"] = dict(by_agent)
    summary["errors"] = errors[:20]
    return summary


def _sleep_interruptible(is_stopping: Callable[[], bool], seconds: float) -> None:
    deadline = time.monotonic() + seconds
    while not is_stopping() and time.monotonic() < deadline:
        time.sleep(min(0.2, max(0.0, deadline - time.monotonic())))


def run_worker_loop(
    engine: Engine,
    settings: Settings,
    *,
    is_stopping: Callable[[], bool],
    deps: AgentDependencies | None = None,
    worker_id: str | None = None,
    poll_seconds: float = 2.0,
    max_tasks_per_cycle: int = 200,
) -> int:
    """Process scout/ranker work until the stop callback flips."""
    resolved_worker = worker_id or f"worker-{os.getpid()}"
    while not is_stopping():
        try:
            summary = run_once(
                engine,
                settings,
                deps=deps,
                worker_id=resolved_worker,
                max_tasks=max_tasks_per_cycle,
            )
        except Exception as exc:  # noqa: BLE001 - loop must survive transient/config errors
            logger.error(
                "agent cycle failed: %s: %s",
                type(exc).__name__,
                str(exc).replace("\n", " ")[:500],
            )
            _sleep_interruptible(is_stopping, poll_seconds)
            continue
        if summary.get("paused"):
            _sleep_interruptible(is_stopping, poll_seconds)
            continue
        if int(summary.get("tasks_processed", 0)) == 0:
            _sleep_interruptible(is_stopping, poll_seconds)
    logger.info("worker runner stopped")
    return 0


def _install_stop_handlers() -> Callable[[], bool]:
    stopping = False

    def _handle_stop(signum: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        logger.info("received signal %s; shutting down", signum)
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, _handle_stop)
    return lambda: stopping


def main(argv: list[str] | None = None, settings: Settings | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Job_applying_auto Phase 3 scout/ranker agent runner"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="schedule due scouts and drain available tasks once, then exit",
    )
    parser.add_argument(
        "--max-tasks",
        type=int,
        default=10_000,
        help="maximum tasks to process in --once mode (default 10000)",
    )
    args = parser.parse_args(argv)
    resolved = settings or get_settings()
    configure_logging(resolved.log_level)
    engine = make_engine(resolved.database_url)
    try:
        if not check_connection(engine):
            logger.error("database is not reachable")
            return 1
        if args.once:
            summary = run_once(engine, resolved, max_tasks=max(1, int(args.max_tasks)))
            print(json.dumps(summary, indent=2, sort_keys=True, default=str))
            return 1 if (summary.get("requeued") or summary.get("dead_letter")) else 0
        is_stopping = _install_stop_handlers()
        return run_worker_loop(engine, resolved, is_stopping=is_stopping)
    except ValueError as exc:
        logger.error("configuration error: %s", exc)
        return 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
