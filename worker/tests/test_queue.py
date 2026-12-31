"""Durable Postgres task queue tests, including two-session SKIP LOCKED (integration)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from job_db.models import DeadLetterJob, TaskQueue
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.queue import (
    ALLOWED_AGENTS,
    claim_next_task,
    complete_task,
    enqueue_task,
    fail_task,
    reclaim_expired_leases,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)


def test_allowed_agents_match_runtime_agents() -> None:
    assert {
        "scout_bulk",
        "scout_careers",
        "ranker",
        "tailor",
        "executor",
        "tracker",
        "watchdog",
    } == ALLOWED_AGENTS


def test_enqueue_validates_arguments(db_session: Session) -> None:
    with pytest.raises(ValueError):
        enqueue_task(db_session, agent_name="not_an_agent", task_type="x")
    with pytest.raises(ValueError):
        enqueue_task(db_session, agent_name="ranker", task_type="  ")
    with pytest.raises(ValueError):
        enqueue_task(db_session, agent_name="ranker", task_type="x", priority=-1)
    with pytest.raises(ValueError):
        enqueue_task(db_session, agent_name="ranker", task_type="x", max_attempts=0)


def test_enqueue_and_claim_priority_and_fifo_order(db_session: Session) -> None:
    low = enqueue_task(
        db_session, agent_name="ranker", task_type="rank", priority=1, available_at=NOW
    )
    high_old = enqueue_task(
        db_session,
        agent_name="ranker",
        task_type="rank",
        priority=5,
        available_at=NOW - timedelta(minutes=2),
    )
    high_new = enqueue_task(
        db_session, agent_name="ranker", task_type="rank", priority=5, available_at=NOW
    )
    other_agent = enqueue_task(
        db_session, agent_name="tailor", task_type="tailor", priority=99, available_at=NOW
    )
    future = enqueue_task(
        db_session,
        agent_name="ranker",
        task_type="rank",
        priority=100,
        available_at=NOW + timedelta(hours=1),
    )
    db_session.flush()

    first = claim_next_task(db_session, agent_name="ranker", worker_id="w1", now=NOW)
    assert first is not None and first.id == high_old.id
    assert first.status == "leased"
    assert first.leased_by == "w1"
    assert first.attempts == 1
    assert first.lease_expires_at == NOW + timedelta(seconds=300)

    second = claim_next_task(db_session, agent_name="ranker", worker_id="w2", now=NOW)
    assert second is not None and second.id == high_new.id

    third = claim_next_task(db_session, agent_name="ranker", worker_id="w1", now=NOW)
    assert third is not None and third.id == low.id

    assert claim_next_task(db_session, agent_name="ranker", worker_id="w1", now=NOW) is None

    # Other agents and future tasks are untouched.
    db_session.refresh(other_agent)
    db_session.refresh(future)
    assert other_agent.status == "queued"
    assert future.status == "queued"


def test_claim_validates_arguments(db_session: Session) -> None:
    with pytest.raises(ValueError):
        claim_next_task(db_session, agent_name="unknown", worker_id="w1")
    with pytest.raises(ValueError):
        claim_next_task(db_session, agent_name="ranker", worker_id="  ")
    with pytest.raises(ValueError):
        claim_next_task(db_session, agent_name="ranker", worker_id="w1", lease_seconds=0)


def test_two_concurrent_sessions_skip_locked_never_double_claim(db_engine: object) -> None:
    factory = sessionmaker(bind=db_engine, expire_on_commit=False)
    session_a: Session = factory()
    session_b: Session = factory()
    try:
        # Clean slate for this agent within the test's committed rows.
        session_a.execute(text("DELETE FROM dead_letter_jobs"))
        session_a.execute(text("DELETE FROM task_queue"))
        session_a.commit()

        first = enqueue_task(
            session_a, agent_name="executor", task_type="submit", priority=10, available_at=NOW
        )
        second = enqueue_task(
            session_a, agent_name="executor", task_type="submit", priority=1, available_at=NOW
        )
        session_a.commit()

        # Session A claims the top task but does NOT commit yet (row lock held).
        claimed_a = claim_next_task(session_a, agent_name="executor", worker_id="worker-a", now=NOW)
        assert claimed_a is not None and claimed_a.id == first.id

        # Session B must skip the locked row and claim the second task instead.
        claimed_b = claim_next_task(session_b, agent_name="executor", worker_id="worker-b", now=NOW)
        assert claimed_b is not None and claimed_b.id == second.id
        assert claimed_b.leased_by == "worker-b"
        session_b.commit()

        # A third claim from B sees no available tasks while A's row is still locked/uncommitted.
        assert (
            claim_next_task(session_b, agent_name="executor", worker_id="worker-b", now=NOW) is None
        )
        session_b.rollback()

        session_a.commit()
        # After A commits, B sees the task as leased, not queued -> nothing to claim.
        assert (
            claim_next_task(session_b, agent_name="executor", worker_id="worker-b", now=NOW) is None
        )
        session_b.commit()

        rows = dict(
            session_b.execute(
                select(TaskQueue.id, TaskQueue.leased_by).where(TaskQueue.agent_name == "executor")
            ).all()
        )
        assert rows == {first.id: "worker-a", second.id: "worker-b"}
    finally:
        session_a.rollback()
        session_b.rollback()
        session_a.close()
        session_b.close()


def test_complete_task_only_when_leased(db_session: Session) -> None:
    task = enqueue_task(db_session, agent_name="ranker", task_type="rank", available_at=NOW)
    db_session.flush()
    assert complete_task(db_session, task.id, now=NOW) is False  # still queued
    claimed = claim_next_task(db_session, agent_name="ranker", worker_id="w1", now=NOW)
    assert claimed is not None
    assert complete_task(db_session, claimed.id, now=NOW) is True
    db_session.refresh(task)
    assert task.status == "succeeded"
    assert task.completed_at == NOW
    assert task.leased_by is None
    assert complete_task(db_session, claimed.id, now=NOW) is False  # already done
    assert complete_task(db_session, 999_999, now=NOW) is False


def test_fail_task_retries_then_dead_letters(db_session: Session) -> None:
    task = enqueue_task(
        db_session,
        agent_name="scout_bulk",
        task_type="scan",
        max_attempts=2,
        payload={"feed": "greenhouse"},
        available_at=NOW,
    )
    db_session.flush()

    # Not leased -> not_found
    assert fail_task(db_session, task.id, "boom", now=NOW) == "not_found"

    claim_next_task(db_session, agent_name="scout_bulk", worker_id="w1", now=NOW)
    assert (
        fail_task(db_session, task.id, "first failure", retry_delay_seconds=30, now=NOW)
        == "requeued"
    )
    db_session.refresh(task)
    assert task.status == "queued"
    assert task.last_error == "first failure"
    assert task.available_at == NOW + timedelta(seconds=30)
    assert task.leased_by is None
    assert task.lease_expires_at is None

    # Not yet available -> cannot claim
    assert claim_next_task(db_session, agent_name="scout_bulk", worker_id="w1", now=NOW) is None

    later = NOW + timedelta(seconds=30)
    claimed = claim_next_task(db_session, agent_name="scout_bulk", worker_id="w1", now=later)
    assert claimed is not None
    assert claimed.id == task.id
    assert claimed.attempts == 2

    assert fail_task(db_session, task.id, "second failure", now=later) == "dead_letter"
    db_session.refresh(task)
    assert task.status == "dead_letter"
    assert task.last_error == "second failure"

    dead = db_session.execute(
        select(DeadLetterJob).where(DeadLetterJob.task_id == task.id)
    ).scalar_one()
    assert dead.status == "open"
    assert dead.agent_name == "scout_bulk"
    assert dead.payload == {"feed": "greenhouse"}
    assert dead.attempts == 2
    assert dead.error == "second failure"


def test_reclaim_expired_leases_requeues_and_dead_letters(db_session: Session) -> None:
    retryable = enqueue_task(
        db_session, agent_name="tracker", task_type="poll", max_attempts=3, available_at=NOW
    )
    exhausted = enqueue_task(
        db_session, agent_name="tracker", task_type="poll", max_attempts=1, available_at=NOW
    )
    active = enqueue_task(
        db_session, agent_name="watchdog", task_type="check", max_attempts=3, available_at=NOW
    )
    db_session.flush()

    claim_next_task(db_session, agent_name="tracker", worker_id="w1", lease_seconds=60, now=NOW)
    claim_next_task(db_session, agent_name="tracker", worker_id="w2", lease_seconds=60, now=NOW)
    claim_next_task(db_session, agent_name="watchdog", worker_id="w1", lease_seconds=600, now=NOW)

    # Before expiry: nothing reclaimed.
    before = reclaim_expired_leases(db_session, now=NOW + timedelta(seconds=30))
    assert before == {"requeued": 0, "dead_lettered": 0}

    after = reclaim_expired_leases(db_session, now=NOW + timedelta(seconds=61))
    assert after == {"requeued": 1, "dead_lettered": 1}

    db_session.refresh(retryable)
    db_session.refresh(exhausted)
    db_session.refresh(active)
    assert retryable.status == "queued"
    assert retryable.last_error == "lease expired"
    assert retryable.available_at == NOW + timedelta(seconds=61)
    assert exhausted.status == "dead_letter"
    assert active.status == "leased"


def test_dedupe_key_blocks_active_duplicates_only(db_session: Session) -> None:
    first = enqueue_task(db_session, agent_name="ranker", task_type="rank", dedupe_key="job:1")
    db_session.flush()

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        enqueue_task(db_session, agent_name="ranker", task_type="rank", dedupe_key="job:1")
    savepoint.rollback()

    # Once the first task is completed, the same dedupe key can be enqueued again.
    claim_next_task(db_session, agent_name="ranker", worker_id="w1", now=datetime.now(UTC))
    assert complete_task(db_session, first.id, now=datetime.now(UTC)) is True
    again = enqueue_task(db_session, agent_name="ranker", task_type="rank", dedupe_key="job:1")
    db_session.flush()
    assert again.id != first.id
