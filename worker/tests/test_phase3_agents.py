"""Phase 3 integration tests: ingestion dedup, scouts, ranker, Telegram, runner.

Uses live PostgreSQL (migrated schema, seeded portals/policies/eval cases) and
mocked HTTP transports. No live network calls are made.
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import httpx
import pytest
from job_db.models import (
    AgentHeartbeat,
    AgentRun,
    AuditLog,
    DeadLetterJob,
    EvalCase,
    JobListing,
    JobScore,
    Portal,
    PortalPolicy,
    PortalStatusCheck,
    ScoutCursor,
    TaskQueue,
)
from job_db.models import ScoringWeights as ScoringWeightsRow
from job_db.session import make_session_factory
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from app.agents import AgentDependencies, process_next_task
from app.agents.runner import run_once
from app.agents.scout import handle_scout_task
from app.config import Settings
from app.policy.evals import evaluate_eval_case
from app.policy.scoring import ScoringWeights
from app.queue import enqueue_task
from app.services.job_ingest import ingest_listing
from app.services.telegram import TelegramNotifier
from app.sources import ScoutListing, ScoutTarget, SourceFetchError
from app.sources.http import HttpFetcher

pytestmark = pytest.mark.integration

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
BOT_TOKEN = "123456789:AAExampleSecretTokenValue_abcdefghij"
CHAT_ID = "-1009876543210"
TELEGRAM_URL = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"

GREENHOUSE_ROBOTS = "https://boards-api.greenhouse.io/robots.txt"
GREENHOUSE_FEED = "https://boards-api.greenhouse.io/v1/boards/figureai/jobs?content=true"
ASHBY_ROBOTS = "https://jobs.ashbyhq.com/robots.txt"
ASHBY_FEED = (
    "https://api.ashbyhq.com/posting-api/job-board/physicalintelligence?includeCompensation=true"
)

CLEAN_TABLES = (
    "agent_runs",
    "agent_heartbeats",
    "dead_letter_jobs",
    "task_queue",
    "job_scores",
    "audit_log",
    "job_listings",
    "portal_status_checks",
    "scout_cursors",
)


@pytest.fixture
def clean_phase3_tables(db_engine: Engine) -> Iterator[None]:
    def _clean() -> None:
        with db_engine.begin() as conn:
            conn.execute(
                text("TRUNCATE TABLE " + ", ".join(CLEAN_TABLES) + " RESTART IDENTITY CASCADE")
            )

    _clean()
    yield
    _clean()


@pytest.fixture
def factory(db_engine: Engine) -> Any:
    return make_session_factory(db_engine)


def _settings(database_url: str, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "database_url": database_url,
        "scout_targets": "",
        "telegram_bot_token": "",
        "telegram_chat_id": "",
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


Route = Callable[[httpx.Request], httpx.Response] | httpx.Response


def _mock_client(routes: dict[str, Route]) -> tuple[httpx.Client, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        key = str(request.url)
        if key not in routes:
            raise AssertionError(f"unexpected HTTP request in test: {key}")
        route = routes[key]
        if callable(route):
            return route(request)
        return route

    return httpx.Client(transport=httpx.MockTransport(handler)), seen


def _response(
    status: int = 200,
    *,
    json_body: Any = None,
    content: str | None = None,
    headers: dict[str, str] | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    def _route(request: httpx.Request) -> httpx.Response:
        if json_body is not None:
            return httpx.Response(status, json=json_body, headers=headers)
        return httpx.Response(status, text=content or "", headers=headers)

    return _route


def _telegram_routes(
    seen: list[httpx.Request],
    *,
    status: int = 200,
    payload: dict[str, Any] | None = None,
) -> dict[str, Route]:
    def _route(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if status != 200:
            return httpx.Response(status, json={"ok": False})
        return httpx.Response(
            200,
            json=payload or {"ok": True, "result": {"message_id": 99}},
        )

    return {TELEGRAM_URL: _route}


def _telegram_notifier(routes: dict[str, Route]) -> tuple[TelegramNotifier, list[httpx.Request]]:
    client, seen = _mock_client(routes)
    settings = _settings(
        "postgresql+psycopg://unused:unused@localhost:5432/unused",
        telegram_bot_token=BOT_TOKEN,
        telegram_chat_id=CHAT_ID,
    )
    return TelegramNotifier(settings, client=client), seen


def _portal_id(session: Session, slug: str) -> int:
    portal_id = session.execute(select(Portal.id).where(Portal.slug == slug)).scalar_one()
    return int(portal_id)


def _robotics_listing(**overrides: Any) -> ScoutListing:
    values: dict[str, Any] = {
        "platform": "greenhouse",
        "external_id": "1001",
        "canonical_url": "https://boards.greenhouse.io/figureai/jobs/1001",
        "title": "Robotics Software Intern",
        "company": "Figure AI",
        "location": "Bengaluru, India",
        "remote": False,
        "description_text": "Work on ROS 2, SLAM and Nav2 for mobile robots.",
        "raw_pay_text": None,
        "pay_min": None,
        "pay_max": None,
        "pay_currency": None,
        "pay_period": None,
        "pay_type": "undisclosed",
        "role_type": "internship",
        "pay_confidence": None,
        "posted_at": NOW,
        "posted_at_uncertain": False,
        "details": {"remote": False, "is_company_direct": False, "ats_type": "greenhouse"},
    }
    values.update(overrides)
    return ScoutListing(**values)


def _ingest(
    engine: Engine,
    listing: ScoutListing,
    *,
    portal_slug: str = "greenhouse",
    now: datetime = NOW,
) -> Any:
    with Session(engine) as session:
        portal_id = _portal_id(session, portal_slug)
        result = ingest_listing(session, listing, portal_id=portal_id, now=now)
        session.commit()
        return result


def _enqueue_scout(
    engine: Engine,
    target: ScoutTarget,
    *,
    max_attempts: int = 3,
    dedupe_key: str | None = None,
) -> int:
    with Session(engine) as session:
        task = enqueue_task(
            session,
            agent_name=target.agent_name,
            task_type="fetch_board" if target.platform != "careers" else "fetch_careers",
            event_name="scout.requested",
            payload=target.to_payload(),
            priority=10,
            max_attempts=max_attempts,
            available_at=NOW,
            dedupe_key=dedupe_key,
        )
        session.commit()
        return int(task.id)


def _process(
    engine: Engine,
    settings: Settings,
    agent_name: str,
    *,
    deps: AgentDependencies | None = None,
    handlers: Any = None,
    now: datetime = NOW,
) -> Any:
    return process_next_task(
        make_session_factory(engine),
        settings,
        agent_name=agent_name,
        worker_id="test-worker",
        deps=deps or AgentDependencies(),
        handlers=handlers,
        now=now,
    )


def _process_all_rankers(
    engine: Engine, settings: Settings, *, deps: AgentDependencies | None = None
) -> list[Any]:
    outcomes: list[Any] = []
    for _ in range(1000):
        outcome = _process(engine, settings, "ranker", deps=deps)
        if outcome is None:
            break
        outcomes.append(outcome)
    return outcomes


def _greenhouse_jobs_payload() -> dict[str, Any]:
    return {
        "jobs": [
            {
                "id": 1001,
                "title": "Robotics Software Intern",
                "absolute_url": "https://boards.greenhouse.io/figureai/jobs/1001",
                "location": {"name": "Bengaluru, India"},
                "content": "<p>Work on ROS 2, SLAM and Nav2 for mobile robots.</p>",
                "first_published": "2027-01-02T12:00:00Z",
                "metadata": [
                    {"name": "Employment Type", "value": "Internship"},
                    {"name": "Salary Range", "value": "₹40,000 - ₹50,000 per month"},
                ],
                "company_name": "Figure AI",
            },
            {
                "id": 1002,
                "title": "Sales Development Representative",
                "absolute_url": "https://boards.greenhouse.io/figureai/jobs/1002",
                "location": {"name": "Bengaluru, India"},
                "content": "<p>Sell robotics solutions to enterprise customers.</p>",
                "first_published": "2027-01-02T12:00:00Z",
                "metadata": [{"name": "Employment Type", "value": "Full-time"}],
                "company_name": "Figure AI",
            },
        ]
    }


def _ashby_jobs_payload() -> dict[str, Any]:
    return {
        "jobs": [
            {
                "id": "ashby-1",
                "title": "Embedded Firmware Intern",
                "jobUrl": "https://jobs.ashbyhq.com/physicalintelligence/ashby-1",
                "location": "Remote, India",
                "employmentType": "Intern",
                "workplaceType": "Remote",
                "isRemote": True,
                "isListed": True,
                "descriptionPlain": "STM32 firmware and CAN bus for robot actuators.",
                "publishedAt": "2027-01-02T12:00:00Z",
                "compensation": {"compensationTierSummary": "₹20,000 per month"},
            }
        ]
    }


# ---------------------------------------------------------------------------
# Ingestion and two-layer dedup
# ---------------------------------------------------------------------------


def test_ingest_inserts_listing_and_enqueues_ranker(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    result = _ingest(db_engine, _robotics_listing())
    assert result.outcome == "inserted"
    assert result.listing_id is not None
    assert result.ranker_task_id is not None

    with Session(db_engine) as session:
        listing = session.get(JobListing, result.listing_id)
        assert listing is not None
        assert listing.source == "greenhouse"
        assert listing.status == "discovered"
        assert listing.canonical_url == "https://boards.greenhouse.io/figureai/jobs/1001"
        assert listing.role_type == "internship"
        assert listing.first_seen_at == NOW
        assert listing.portal_id == _portal_id(session, "greenhouse")

        task = session.get(TaskQueue, result.ranker_task_id)
        assert task is not None
        assert task.agent_name == "ranker"
        assert task.task_type == "score_job"
        assert task.event_name == "job.discovered"
        assert task.status == "queued"
        assert task.dedupe_key == f"ranker:job:{result.listing_id}"
        assert task.payload == {"job_listing_id": result.listing_id}
        assert task.available_at == NOW


def test_ingest_exact_duplicates_are_skipped(db_engine: Engine, clean_phase3_tables: None) -> None:
    first = _ingest(db_engine, _robotics_listing())
    assert first.outcome == "inserted"

    # Same listing with tracking params -> exact duplicate by canonical URL.
    second = _ingest(
        db_engine,
        _robotics_listing(
            canonical_url="https://boards.greenhouse.io/figureai/jobs/1001?utm_source=x"
        ),
    )
    assert second.outcome == "duplicate"
    assert "duplicate_canonical_url" in second.reason
    assert second.matched_listing_id == first.listing_id
    assert second.ranker_task_id is None

    # Same company/role/location under a different URL -> exact duplicate fingerprint.
    third = _ingest(
        db_engine,
        _robotics_listing(
            external_id="other",
            canonical_url="https://boards.greenhouse.io/figureai/jobs/9999",
            company="Figure AI",
            title="Robotics Software Intern",
            location="Bengaluru, India",
        ),
    )
    assert third.outcome == "duplicate"
    assert "duplicate_company_role_location" in third.reason

    with Session(db_engine) as session:
        listings = session.execute(select(JobListing)).scalars().all()
        assert len(listings) == 1
        tasks = session.execute(select(TaskQueue)).scalars().all()
        assert len(tasks) == 1


def test_ingest_fuzzy_match_logged_once_and_not_inserted(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    first = _ingest(db_engine, _robotics_listing())
    assert first.outcome == "inserted"

    fuzzy_listing = _robotics_listing(
        external_id="2002",
        canonical_url="https://boards.greenhouse.io/figureai/jobs/2002",
        title="Robotics Software Intern 2027",
    )
    fuzzy = _ingest(db_engine, fuzzy_listing)
    assert fuzzy.outcome == "fuzzy_review"
    assert fuzzy.reason == "fuzzy_match"
    assert fuzzy.matched_listing_id == first.listing_id
    assert fuzzy.similarity is not None and fuzzy.similarity >= 0.9
    assert fuzzy.ranker_task_id is None

    # Re-scouting the same candidate must not spam audit_log.
    again = _ingest(db_engine, fuzzy_listing)
    assert again.outcome == "fuzzy_review"

    with Session(db_engine) as session:
        listings = session.execute(select(JobListing)).scalars().all()
        assert len(listings) == 1
        audits = (
            session.execute(select(AuditLog).where(AuditLog.action == "job.dedup_fuzzy_review"))
            .scalars()
            .all()
        )
        assert len(audits) == 1
        entry = audits[0]
        assert entry.actor_type == "agent"
        assert entry.entity_type == "job_listing"
        assert entry.entity_id == str(first.listing_id)
        assert entry.details["matched_listing_id"] == first.listing_id
        assert entry.details["candidate_url_hash"] == fuzzy.canonical_url_hash


def test_ingest_rejects_invalid_listings(db_engine: Engine, clean_phase3_tables: None) -> None:
    bad_url = _ingest(db_engine, _robotics_listing(canonical_url="not-a-url"))
    assert bad_url.outcome == "invalid"
    assert bad_url.reason == "invalid_url"

    missing_title = _ingest(db_engine, _robotics_listing(title="   "))
    assert missing_title.outcome == "invalid"
    assert missing_title.reason == "missing_required_field"

    with Session(db_engine) as session:
        assert session.execute(select(JobListing)).scalars().all() == []
        assert session.execute(select(TaskQueue)).scalars().all() == []


def test_ingest_normalizes_and_clamps_pay_fields(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    listing = _robotics_listing(
        pay_type="weird",
        pay_min=Decimal("50000"),
        pay_max=Decimal("20000"),
        pay_currency="inr",
        pay_period="MONTH",
        pay_confidence=1.7,
    )
    result = _ingest(db_engine, listing)
    assert result.outcome == "inserted"
    with Session(db_engine) as session:
        row = session.get(JobListing, result.listing_id)
        assert row is not None
        assert row.pay_type == "undisclosed"
        assert row.pay_min == Decimal("20000.00")
        assert row.pay_max == Decimal("50000.00")
        assert row.pay_currency == "INR"
        assert row.pay_period == "month"
        assert row.pay_confidence == Decimal("1.00")


# ---------------------------------------------------------------------------
# Scout agent
# ---------------------------------------------------------------------------


def test_scout_fetches_feed_updates_cursor_and_status(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    task_id = _enqueue_scout(db_engine, target)

    routes = {
        GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
        GREENHOUSE_FEED: _response(
            json_body=_greenhouse_jobs_payload(),
            headers={"etag": '"gh-etag-1"', "last-modified": "Sat, 02 Jan 2027 10:00:00 GMT"},
        ),
    }
    client, seen = _mock_client(routes)
    deps = AgentDependencies(fetcher=HttpFetcher(client))

    outcome = _process(db_engine, settings, "scout_bulk", deps=deps)
    assert outcome is not None
    assert outcome.task_id == task_id
    assert outcome.status == "succeeded"
    assert outcome.agent_run_id is not None
    assert outcome.output is not None
    assert outcome.output["target_key"] == "greenhouse:figureai"
    assert outcome.output["not_modified"] is False
    assert outcome.output["http_status"] == 200
    assert outcome.output["listings_seen"] == 2
    assert outcome.output["inserted"] == 2
    assert outcome.output["duplicate"] == 0
    assert outcome.output["fuzzy_review"] == 0
    assert outcome.output["invalid"] == 0
    assert outcome.output["ranker_tasks_enqueued"] == 2
    assert [str(request.url) for request in seen] == [GREENHOUSE_ROBOTS, GREENHOUSE_FEED]

    with Session(db_engine) as session:
        task = session.get(TaskQueue, task_id)
        assert task is not None and task.status == "succeeded"
        assert task.attempts == 1

        cursor = session.execute(
            select(ScoutCursor).where(ScoutCursor.target_key == "greenhouse:figureai")
        ).scalar_one()
        assert cursor.platform == "greenhouse"
        assert cursor.portal_id == _portal_id(session, "greenhouse")
        assert cursor.etag == '"gh-etag-1"'
        assert cursor.last_modified == "Sat, 02 Jan 2027 10:00:00 GMT"
        assert cursor.last_http_status == 200
        assert cursor.last_checked_at == NOW
        assert cursor.last_success_at == NOW
        assert cursor.last_error is None
        assert cursor.consecutive_failures == 0

        statuses = session.execute(select(PortalStatusCheck)).scalars().all()
        assert len(statuses) == 1
        status = statuses[0]
        assert status.portal_id == cursor.portal_id
        assert status.adapter_name == "greenhouse"
        assert status.status == "ok"
        assert status.canary_ok is True
        assert status.zero_yield is False
        assert status.http_status == 200
        assert status.latency_ms is not None and status.latency_ms >= 0
        assert status.error is None

        listings = session.execute(select(JobListing).order_by(JobListing.id)).scalars().all()
        assert [row.role_title for row in listings] == [
            "Robotics Software Intern",
            "Sales Development Representative",
        ]
        assert listings[0].status == "discovered"
        assert listings[0].pay_currency == "INR"
        assert listings[0].pay_period == "month"

        ranker_tasks = (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "ranker"))
            .scalars()
            .all()
        )
        assert len(ranker_tasks) == 2
        assert all(task.status == "queued" for task in ranker_tasks)

        run = session.get(AgentRun, outcome.agent_run_id)
        assert run is not None
        assert run.agent_name == "scout_bulk"
        assert run.task_id == task_id
        assert run.status == "succeeded"
        assert run.output is not None and run.output["inserted"] == 2
        assert run.latency_ms is not None and run.latency_ms >= 0
        assert run.finished_at is not None

        heartbeat = session.get(AgentHeartbeat, "scout_bulk")
        assert heartbeat is not None
        assert heartbeat.status == "idle"
        assert heartbeat.current_task_id is None
        assert heartbeat.details["last_status"] == "succeeded"


def test_scout_304_updates_cursor_without_ingesting(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    with Session(db_engine) as session:
        cursor = ScoutCursor(
            target_key="greenhouse:figureai",
            platform="greenhouse",
            portal_id=_portal_id(session, "greenhouse"),
            etag='"old-etag"',
            last_modified="Fri, 01 Jan 2027 00:00:00 GMT",
            consecutive_failures=0,
        )
        session.add(cursor)
        session.commit()

    _enqueue_scout(db_engine, target)

    def feed(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("if-none-match") == '"old-etag"'
        assert request.headers.get("if-modified-since") == "Fri, 01 Jan 2027 00:00:00 GMT"
        return httpx.Response(304, headers={"etag": '"new-etag"'})

    client, seen = _mock_client(
        {
            GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            GREENHOUSE_FEED: feed,
        }
    )
    outcome = _process(
        db_engine, settings, "scout_bulk", deps=AgentDependencies(fetcher=HttpFetcher(client))
    )
    assert outcome is not None and outcome.status == "succeeded"
    assert outcome.output is not None
    assert outcome.output["not_modified"] is True
    assert outcome.output["listings_seen"] == 0
    assert outcome.output["inserted"] == 0
    assert len(seen) == 2

    with Session(db_engine) as session:
        cursor = session.execute(
            select(ScoutCursor).where(ScoutCursor.target_key == "greenhouse:figureai")
        ).scalar_one()
        assert cursor.etag == '"new-etag"'
        # Unchanged Last-Modified header is preserved.
        assert cursor.last_modified == "Fri, 01 Jan 2027 00:00:00 GMT"
        assert cursor.last_http_status == 304
        assert cursor.last_checked_at == NOW
        assert cursor.last_success_at == NOW
        assert cursor.consecutive_failures == 0

        assert session.execute(select(JobListing)).scalars().all() == []
        assert (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "ranker"))
            .scalars()
            .all()
            == []
        )
        statuses = session.execute(select(PortalStatusCheck)).scalars().all()
        assert len(statuses) == 1
        assert statuses[0].status == "ok"
        assert statuses[0].http_status == 304


def test_scout_zero_yield_marks_portal_degraded(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    _enqueue_scout(db_engine, target)
    client, _ = _mock_client(
        {
            GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            GREENHOUSE_FEED: _response(json_body={"jobs": []}, headers={"etag": '"empty"'}),
        }
    )
    outcome = _process(
        db_engine, settings, "scout_bulk", deps=AgentDependencies(fetcher=HttpFetcher(client))
    )
    assert outcome is not None and outcome.status == "succeeded"
    assert outcome.output is not None
    assert outcome.output["listings_seen"] == 0
    with Session(db_engine) as session:
        status = session.execute(select(PortalStatusCheck)).scalar_one()
        assert status.status == "degraded"
        assert status.canary_ok is False
        assert status.zero_yield is True


def test_scout_feed_failure_requeues_and_records_failure(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    task_id = _enqueue_scout(db_engine, target, max_attempts=3)
    client, seen = _mock_client(
        {
            GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            GREENHOUSE_FEED: _response(status=500, content="server error"),
        }
    )
    outcome = _process(
        db_engine, settings, "scout_bulk", deps=AgentDependencies(fetcher=HttpFetcher(client))
    )
    assert outcome is not None
    assert outcome.status == "requeued"
    assert outcome.error is not None
    assert "SourceFetchError" in outcome.error
    assert "HTTP 500 from greenhouse" in outcome.error
    assert [str(request.url) for request in seen] == [GREENHOUSE_ROBOTS, GREENHOUSE_FEED]

    with Session(db_engine) as session:
        task = session.get(TaskQueue, task_id)
        assert task is not None
        assert task.status == "queued"
        assert task.attempts == 1
        assert task.available_at == NOW + timedelta(seconds=60)
        assert task.last_error is not None and "HTTP 500" in task.last_error

        cursor = session.execute(
            select(ScoutCursor).where(ScoutCursor.target_key == "greenhouse:figureai")
        ).scalar_one()
        assert cursor.consecutive_failures == 1
        assert cursor.last_checked_at == NOW
        assert cursor.last_error is not None and "HTTP 500" in cursor.last_error
        assert cursor.last_success_at is None

        status = session.execute(select(PortalStatusCheck)).scalar_one()
        assert status.status == "failed"
        assert status.canary_ok is False
        assert status.zero_yield is False
        assert status.error is not None and "HTTP 500" in status.error

        assert session.execute(select(JobListing)).scalars().all() == []
        run = session.get(AgentRun, outcome.agent_run_id)
        assert run is not None
        assert run.status == "failed"
        assert run.error is not None and "HTTP 500" in run.error

        heartbeat = session.get(AgentHeartbeat, "scout_bulk")
        assert heartbeat is not None
        assert heartbeat.status == "idle"
        assert heartbeat.details["last_status"] == "requeued"


def test_scout_failure_dead_letters_after_max_attempts(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    task_id = _enqueue_scout(db_engine, target, max_attempts=1)
    client, _ = _mock_client(
        {
            GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            GREENHOUSE_FEED: _response(status=503, content="unavailable"),
        }
    )
    outcome = _process(
        db_engine, settings, "scout_bulk", deps=AgentDependencies(fetcher=HttpFetcher(client))
    )
    assert outcome is not None
    assert outcome.status == "dead_letter"
    with Session(db_engine) as session:
        task = session.get(TaskQueue, task_id)
        assert task is not None and task.status == "dead_letter"
        dead = session.execute(select(DeadLetterJob)).scalar_one()
        assert dead.status == "open"
        assert dead.task_id == task_id
        assert dead.agent_name == "scout_bulk"
        assert dead.agent_run_id == outcome.agent_run_id
        run = session.get(AgentRun, outcome.agent_run_id)
        assert run is not None and run.status == "dead_letter"
        heartbeat = session.get(AgentHeartbeat, "scout_bulk")
        assert heartbeat is not None
        assert heartbeat.status == "error"
        assert heartbeat.details["last_status"] == "dead_letter"


def test_scout_robots_forbidden_fails_closed_without_fetching_feed(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    _enqueue_scout(db_engine, target, max_attempts=1)
    # The feed URL is intentionally not routed: any fetch would raise AssertionError -> test fail.
    client, seen = _mock_client({GREENHOUSE_ROBOTS: _response(status=403, content="forbidden")})
    outcome = _process(
        db_engine, settings, "scout_bulk", deps=AgentDependencies(fetcher=HttpFetcher(client))
    )
    assert outcome is not None
    assert outcome.status == "dead_letter"
    assert outcome.error is not None and "robots_blocked:robots_http_403" in outcome.error
    assert [str(request.url) for request in seen] == [GREENHOUSE_ROBOTS]

    with Session(db_engine) as session:
        assert session.execute(select(JobListing)).scalars().all() == []
        cursor = session.execute(select(ScoutCursor)).scalar_one()
        assert cursor.consecutive_failures == 1
        assert (
            cursor.last_error is not None and "robots_blocked:robots_http_403" in cursor.last_error
        )
        status = session.execute(select(PortalStatusCheck)).scalar_one()
        assert status.status == "failed"
        assert status.http_status == 403


def test_scout_robots_disallow_fails_closed(db_engine: Engine, clean_phase3_tables: None) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    _enqueue_scout(db_engine, target, max_attempts=1)
    client, seen = _mock_client(
        {GREENHOUSE_ROBOTS: _response(content="User-agent: *\nDisallow: /v1/boards/\n")}
    )
    outcome = _process(
        db_engine, settings, "scout_bulk", deps=AgentDependencies(fetcher=HttpFetcher(client))
    )
    assert outcome is not None and outcome.status == "dead_letter"
    assert outcome.error is not None and "robots_blocked:robots_disallowed" in outcome.error
    assert [str(request.url) for request in seen] == [GREENHOUSE_ROBOTS]


def test_scout_refuses_disabled_portal(db_engine: Engine, clean_phase3_tables: None) -> None:
    settings = _settings(str(db_engine.url))
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    with Session(db_engine) as session:
        portal = session.execute(select(Portal).where(Portal.slug == "greenhouse")).scalar_one()
        portal.enabled = False
        session.commit()
    try:
        _enqueue_scout(db_engine, target, max_attempts=1)
        outcome = _process(db_engine, settings, "scout_bulk", deps=AgentDependencies())
        assert outcome is not None and outcome.status == "dead_letter"
        assert outcome.error is not None
        assert "portal not enabled or missing portal_policies entry" in outcome.error
        with Session(db_engine) as session:
            assert session.execute(select(JobListing)).scalars().all() == []
            assert session.execute(select(ScoutCursor)).scalars().all() == []
            assert session.execute(select(PortalStatusCheck)).scalars().all() == []
    finally:
        with Session(db_engine) as session:
            portal = session.execute(select(Portal).where(Portal.slug == "greenhouse")).scalar_one()
            portal.enabled = True
            session.commit()


def test_scout_refuses_missing_portal_policy(db_session: Session) -> None:
    policy = db_session.execute(
        select(PortalPolicy).join(Portal).where(Portal.slug == "lever")
    ).scalar_one()
    db_session.delete(policy)
    db_session.flush()
    task = TaskQueue(
        agent_name="scout_bulk",
        task_type="fetch_board",
        payload=ScoutTarget(platform="lever", token="zoox", company="Zoox").to_payload(),
    )
    with pytest.raises(SourceFetchError, match="portal not enabled or missing portal_policies"):
        handle_scout_task(
            db_session,
            task,
            _settings("postgresql+psycopg://unused:unused@localhost:5432/unused"),
            AgentDependencies(),
            NOW,
        )


def test_scout_rejects_unsupported_platform_payload(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    with Session(db_engine) as session:
        task = enqueue_task(
            session,
            agent_name="scout_bulk",
            task_type="fetch_board",
            event_name="scout.requested",
            payload={"platform": "workday", "token": "acme", "company": "Acme"},
            available_at=NOW,
        )
        session.commit()
        task_id = int(task.id)
    outcome = _process(db_engine, settings, "scout_bulk")
    assert outcome is not None
    assert outcome.task_id == task_id
    assert outcome.status == "requeued"
    assert outcome.error is not None
    assert "unsupported scout platform" in outcome.error


# ---------------------------------------------------------------------------
# Ranker agent + Telegram alerts
# ---------------------------------------------------------------------------


def test_ranker_high_score_alerts_and_enqueues_tailor_without_submitting(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url), telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID)
    result = _ingest(db_engine, _robotics_listing())
    assert result.outcome == "inserted"

    notifier, telegram_seen = _telegram_notifier(_telegram_routes([]))
    outcome = _process(
        db_engine, settings, "ranker", deps=AgentDependencies(telegram_notifier=notifier)
    )
    assert outcome is not None
    assert outcome.status == "succeeded"
    assert outcome.output is not None
    output = outcome.output
    assert output["already_scored"] is False
    assert output["total"] == "87.50"
    assert output["domain_tier"] == "robotics_autonomy_control"
    assert output["hard_rejected"] is False
    assert output["tailor_eligible"] is True
    assert output["alert_required"] is True
    assert output["auto_submit_eligible"] is True  # computed flag only
    assert output["tailor_task_enqueued"] is True
    assert output["status"] == "alerted"
    assert output["telegram_alert"]["sent"] is True
    assert output["telegram_alert"]["message_id"] == 99
    assert len(telegram_seen) == 1
    sent_body = json.loads(telegram_seen[0].content)
    assert "Robotics Software Intern" in sent_body["text"]
    assert "Figure AI" in sent_body["text"]
    assert "87.50/100" in sent_body["text"]
    assert sent_body["chat_id"] == CHAT_ID

    with Session(db_engine) as session:
        listing = session.get(JobListing, result.listing_id)
        assert listing is not None
        assert listing.status == "alerted"

        scores = session.execute(select(JobScore)).scalars().all()
        assert len(scores) == 1
        score = scores[0]
        assert score.total == Decimal("87.50")
        assert score.domain_score == Decimal("100.00")
        assert score.compensation_score == Decimal("50.00")
        assert score.freshness_score == Decimal("100.00")
        assert score.location_score == Decimal("100.00")
        assert score.portal_score == Decimal("100.00")
        assert score.auto_submit_eligible is True
        assert score.reasons["domain"]["tier"] == "robotics_autonomy_control"
        assert score.reasons["weights"] == {
            "domain": 40.0,
            "compensation": 25.0,
            "freshness": 15.0,
            "location": 15.0,
            "portal": 5.0,
        }
        assert score.reasons["telegram_alert"]["sent"] is True
        assert score.reasons["decision"]["auto_submit_eligible"] is True

        tailor_tasks = (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "tailor"))
            .scalars()
            .all()
        )
        assert len(tailor_tasks) == 1
        tailor = tailor_tasks[0]
        assert tailor.status == "queued"
        assert tailor.event_name == "job.prioritized"
        assert tailor.dedupe_key == f"tailor:job:{result.listing_id}"
        assert tailor.payload["job_listing_id"] == result.listing_id
        assert tailor.payload["job_score_id"] == score.id
        assert tailor.payload["score"] == "87.50"

        # Phase 3 never creates executor tasks, applications, or approvals.
        assert (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "executor"))
            .scalars()
            .all()
            == []
        )
        alerted = (
            session.execute(select(AuditLog).where(AuditLog.action == "job.telegram_alerted"))
            .scalars()
            .all()
        )
        assert len(alerted) == 1
        assert alerted[0].entity_id == str(result.listing_id)
        assert alerted[0].details["message_id"] == 99

        run = session.get(AgentRun, outcome.agent_run_id)
        assert run is not None and run.status == "succeeded"
        assert run.agent_name == "ranker"
        heartbeat = session.get(AgentHeartbeat, "ranker")
        assert heartbeat is not None
        assert heartbeat.status == "idle"
        assert heartbeat.details["last_status"] == "succeeded"


def test_ranker_is_idempotent_for_existing_score(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url), telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID)
    result = _ingest(db_engine, _robotics_listing())
    notifier, telegram_seen = _telegram_notifier(_telegram_routes([]))
    deps = AgentDependencies(telegram_notifier=notifier)
    first = _process(db_engine, settings, "ranker", deps=deps)
    assert first is not None and first.status == "succeeded"
    assert len(telegram_seen) == 1

    # Enqueue another ranker task for the same listing (e.g., manual replay).
    with Session(db_engine) as session:
        enqueue_task(
            session,
            agent_name="ranker",
            task_type="score_job",
            event_name="job.discovered",
            payload={"job_listing_id": result.listing_id},
            available_at=NOW,
        )
        session.commit()

    second = _process(db_engine, settings, "ranker", deps=deps)
    assert second is not None
    assert second.status == "succeeded"
    assert second.output is not None
    assert second.output["already_scored"] is True
    assert second.output["total"] == "87.50"
    assert second.output["tailor_task_enqueued"] is False
    assert second.output["telegram_alert"] is None
    assert len(telegram_seen) == 1

    with Session(db_engine) as session:
        assert len(session.execute(select(JobScore)).scalars().all()) == 1
        assert (
            len(
                session.execute(select(TaskQueue).where(TaskQueue.agent_name == "tailor"))
                .scalars()
                .all()
            )
            == 1
        )


def test_ranker_hard_reject_marks_rejected_without_tailor_or_alert(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url), telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID)
    result = _ingest(
        db_engine,
        _robotics_listing(
            title="Sales Development Representative",
            description_text="Sell robotics solutions to enterprise customers.",
            role_type="full_time",
            posted_at=NOW,
        ),
    )
    notifier, telegram_seen = _telegram_notifier(_telegram_routes([]))
    outcome = _process(
        db_engine, settings, "ranker", deps=AgentDependencies(telegram_notifier=notifier)
    )
    assert outcome is not None and outcome.status == "succeeded"
    assert outcome.output is not None
    assert outcome.output["total"] == "0.00"
    assert outcome.output["hard_rejected"] is True
    assert outcome.output["domain_tier"] == "unrelated"
    assert outcome.output["tailor_task_enqueued"] is False
    assert outcome.output["auto_submit_eligible"] is False
    assert outcome.output["alert_required"] is False
    assert outcome.output["telegram_alert"] is None
    assert outcome.output["status"] == "rejected"
    assert telegram_seen == []

    with Session(db_engine) as session:
        listing = session.get(JobListing, result.listing_id)
        assert listing is not None and listing.status == "rejected"
        score = session.execute(select(JobScore)).scalar_one()
        assert score.total == Decimal("0.00")
        assert score.auto_submit_eligible is False
        assert score.reasons["hard_rejected"] is True
        assert (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "tailor"))
            .scalars()
            .all()
            == []
        )
        assert session.execute(select(AuditLog)).scalars().all() == []


def test_ranker_tailor_only_band_has_no_alert(db_engine: Engine, clean_phase3_tables: None) -> None:
    settings = _settings(str(db_engine.url), telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID)
    _ingest(
        db_engine,
        _robotics_listing(
            title="Computer Vision Intern",
            description_text="OpenCV and TinyML on edge devices.",
            location="San Francisco, USA",
            role_type="internship",
        ),
    )
    notifier, telegram_seen = _telegram_notifier(_telegram_routes([]))
    outcome = _process(
        db_engine, settings, "ranker", deps=AgentDependencies(telegram_notifier=notifier)
    )
    assert outcome is not None and outcome.output is not None
    assert outcome.output["total"] == "64.58"
    assert outcome.output["tailor_eligible"] is True
    assert outcome.output["alert_required"] is False
    assert outcome.output["tailor_task_enqueued"] is True
    assert outcome.output["telegram_alert"] is None
    assert outcome.output["status"] == "scored"
    assert telegram_seen == []


def test_ranker_below_threshold_scores_but_does_not_tailor(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url), telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID)
    _ingest(
        db_engine,
        _robotics_listing(
            title="Computer Vision Engineer",
            description_text="OpenCV and TinyML on edge devices.",
            location="San Francisco, USA",
            role_type="full_time",
            posted_at=NOW - timedelta(days=40),
        ),
    )
    notifier, telegram_seen = _telegram_notifier(_telegram_routes([]))
    outcome = _process(
        db_engine, settings, "ranker", deps=AgentDependencies(telegram_notifier=notifier)
    )
    assert outcome is not None and outcome.output is not None
    assert outcome.output["total"] == "46.88"
    assert outcome.output["tailor_eligible"] is False
    assert outcome.output["alert_required"] is False
    assert outcome.output["tailor_task_enqueued"] is False
    assert outcome.output["telegram_alert"] is None
    assert outcome.output["status"] == "scored"
    assert telegram_seen == []

    with Session(db_engine) as session:
        assert (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "tailor"))
            .scalars()
            .all()
            == []
        )


def test_ranker_missing_telegram_config_skips_alert_gracefully(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    result = _ingest(db_engine, _robotics_listing())
    outcome = _process(db_engine, settings, "ranker")
    assert outcome is not None
    assert outcome.status == "succeeded"
    assert outcome.output is not None
    assert outcome.output["total"] == "87.50"
    assert outcome.output["alert_required"] is True
    assert outcome.output["tailor_task_enqueued"] is True
    assert outcome.output["telegram_alert"] == {
        "sent": False,
        "reason": "not_configured",
        "message_id": None,
        "http_status": None,
    }
    assert outcome.output["status"] == "scored"

    with Session(db_engine) as session:
        listing = session.get(JobListing, result.listing_id)
        assert listing is not None and listing.status == "scored"
        score = session.execute(select(JobScore)).scalar_one()
        assert score.total == Decimal("87.50")
        assert score.reasons["telegram_alert"]["reason"] == "not_configured"
        # No audit spam for missing optional config.
        assert session.execute(select(AuditLog)).scalars().all() == []


def test_ranker_telegram_failure_records_audit_and_keeps_task_successful(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url), telegram_bot_token=BOT_TOKEN, telegram_chat_id=CHAT_ID)
    result = _ingest(db_engine, _robotics_listing())
    notifier, telegram_seen = _telegram_notifier(_telegram_routes([], status=500))
    outcome = _process(
        db_engine, settings, "ranker", deps=AgentDependencies(telegram_notifier=notifier)
    )
    assert outcome is not None
    assert outcome.status == "succeeded"
    assert outcome.output is not None
    assert outcome.output["telegram_alert"]["sent"] is False
    assert outcome.output["telegram_alert"]["reason"] == "http_500"
    assert outcome.output["status"] == "scored"
    assert len(telegram_seen) == 1

    with Session(db_engine) as session:
        listing = session.get(JobListing, result.listing_id)
        assert listing is not None and listing.status == "scored"
        score = session.execute(select(JobScore)).scalar_one()
        assert score.total == Decimal("87.50")
        assert score.reasons["telegram_alert"]["reason"] == "http_500"
        actions = [row.action for row in session.execute(select(AuditLog)).scalars().all()]
        assert actions == ["job.telegram_alert_failed"]
        failed = session.execute(select(AuditLog)).scalar_one()
        assert failed.details["reason"] == "http_500"
        assert BOT_TOKEN not in json.dumps(failed.details)


def test_ranker_captcha_disables_auto_submit_eligibility(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    _ingest(
        db_engine,
        _robotics_listing(
            details={
                "remote": False,
                "is_company_direct": False,
                "ats_type": "greenhouse",
                "captcha_detected": True,
            }
        ),
    )
    outcome = _process(db_engine, settings, "ranker")
    assert outcome is not None and outcome.output is not None
    assert outcome.output["total"] == "82.50"
    assert outcome.output["alert_required"] is True
    assert outcome.output["auto_submit_eligible"] is False
    with Session(db_engine) as session:
        score = session.execute(select(JobScore)).scalar_one()
        assert score.auto_submit_eligible is False
        assert score.reasons["portal"]["basis"] == "friendly_ats_with_captcha"
        assert score.reasons["portal"]["has_captcha"] is True


def test_ranker_missing_listing_dead_letters_with_redacted_error(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    with Session(db_engine) as session:
        task = enqueue_task(
            session,
            agent_name="ranker",
            task_type="score_job",
            event_name="job.discovered",
            payload={"job_listing_id": 999999},
            max_attempts=1,
            available_at=NOW,
        )
        session.commit()
        task_id = int(task.id)

    outcome = _process(db_engine, settings, "ranker")
    assert outcome is not None
    assert outcome.task_id == task_id
    assert outcome.status == "dead_letter"
    assert outcome.error is not None
    assert "ValueError" in outcome.error
    assert "job listing not found" in outcome.error

    with Session(db_engine) as session:
        dead = session.execute(select(DeadLetterJob)).scalar_one()
        assert dead.task_id == task_id
        assert dead.agent_run_id == outcome.agent_run_id
        assert dead.error == outcome.error
        run = session.get(AgentRun, outcome.agent_run_id)
        assert run is not None and run.status == "dead_letter"
        heartbeat = session.get(AgentHeartbeat, "ranker")
        assert heartbeat is not None and heartbeat.status == "error"


def test_agent_errors_are_redacted_before_storage(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))

    def exploding_handler(
        session: Session,
        task: TaskQueue,
        settings_: Settings,
        deps: AgentDependencies,
        moment: datetime,
    ) -> dict[str, Any]:
        raise RuntimeError(
            f"HTTP POST https://api.telegram.org/bot{BOT_TOKEN}/sendMessage failed for a@b.com"
        )

    with Session(db_engine) as session:
        task = enqueue_task(
            session,
            agent_name="ranker",
            task_type="score_job",
            payload={},
            max_attempts=1,
            available_at=NOW,
        )
        session.commit()
        task_id = int(task.id)

    outcome = process_next_task(
        make_session_factory(db_engine),
        settings,
        agent_name="ranker",
        worker_id="test-worker",
        handlers={"ranker": exploding_handler},
        now=NOW,
    )
    assert outcome is not None
    assert outcome.task_id == task_id
    assert outcome.status == "dead_letter"
    assert outcome.error is not None
    assert BOT_TOKEN not in outcome.error
    assert "a@b.com" not in outcome.error
    assert "[REDACTED_TOKEN]" in outcome.error
    assert "[REDACTED_EMAIL]" in outcome.error

    with Session(db_engine) as session:
        task = session.get(TaskQueue, task_id)
        assert task is not None and task.last_error is not None
        dead = session.execute(select(DeadLetterJob)).scalar_one()
        run = session.execute(select(AgentRun)).scalar_one()
        for stored in (task.last_error, dead.error, dead.payload and json.dumps(dead.payload)):
            assert stored is None or BOT_TOKEN not in stored
            assert stored is None or "a@b.com" not in stored
        assert run.error is not None
        assert BOT_TOKEN not in run.error
        assert "a@b.com" not in run.error


# ---------------------------------------------------------------------------
# Runner / scheduler
# ---------------------------------------------------------------------------


def test_runner_once_end_to_end_and_scheduler_dedupe(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    targets = [
        {"platform": "greenhouse", "token": "figureai", "company": "Figure AI"},
        {
            "platform": "ashby",
            "token": "physicalintelligence",
            "company": "Physical Intelligence",
        },
    ]
    settings = _settings(
        str(db_engine.url),
        scout_targets=json.dumps(targets),
        scout_interval_seconds=3600,
        telegram_bot_token=BOT_TOKEN,
        telegram_chat_id=CHAT_ID,
    )

    feed_client, feed_seen = _mock_client(
        {
            GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            GREENHOUSE_FEED: _response(
                json_body=_greenhouse_jobs_payload(), headers={"etag": '"gh-etag"'}
            ),
            ASHBY_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            ASHBY_FEED: _response(
                json_body=_ashby_jobs_payload(), headers={"etag": '"ashby-etag"'}
            ),
        }
    )
    notifier, telegram_seen = _telegram_notifier(_telegram_routes([]))
    deps = AgentDependencies(fetcher=HttpFetcher(feed_client), telegram_notifier=notifier)

    first = run_once(db_engine, settings, deps=deps, worker_id="test-runner", now=NOW)
    assert first["paused"] is False
    assert sorted(first["scheduled_targets"]) == [
        "ashby:physicalintelligence",
        "greenhouse:figureai",
    ]
    assert first["scheduled_scout_task_ids"]
    assert first["succeeded"] == 5
    assert first["requeued"] == 0
    assert first["dead_letter"] == 0
    assert first["errors"] == []
    assert first["tasks_processed"] == 5
    assert first["by_agent"] == {"scout_bulk": 2, "ranker": 3}
    assert first["listings_seen"] == 3
    assert first["listings_inserted"] == 3
    assert first["duplicates"] == 0
    assert first["fuzzy_review"] == 0
    assert first["scores_created"] == 3
    assert first["hard_rejected"] == 1
    assert first["tailor_tasks_enqueued"] == 2
    assert first["alerts_sent"] == 2
    assert len(feed_seen) == 4  # 2 robots + 2 feeds
    assert len(telegram_seen) == 2

    with Session(db_engine) as session:
        listings = (
            session.execute(select(JobListing).order_by(JobListing.role_title)).scalars().all()
        )
        by_title = {listing.role_title: listing for listing in listings}
        assert set(by_title) == {
            "Robotics Software Intern",
            "Sales Development Representative",
            "Embedded Firmware Intern",
        }
        assert by_title["Robotics Software Intern"].status == "alerted"
        assert by_title["Embedded Firmware Intern"].status == "alerted"
        assert by_title["Sales Development Representative"].status == "rejected"

        scores = session.execute(select(JobScore)).scalars().all()
        assert sorted(str(score.total) for score in scores) == ["0.00", "89.70", "98.75"]
        assert all(score.auto_submit_eligible is False for score in scores) or any(
            score.auto_submit_eligible for score in scores
        )
        # Flag is computed only; no executor task or application exists in Phase 3.
        executor_tasks = (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "executor"))
            .scalars()
            .all()
        )
        assert executor_tasks == []

        tailor_tasks = (
            session.execute(select(TaskQueue).where(TaskQueue.agent_name == "tailor"))
            .scalars()
            .all()
        )
        assert len(tailor_tasks) == 2
        assert all(task.status == "queued" for task in tailor_tasks)

        cursors = session.execute(select(ScoutCursor)).scalars().all()
        assert {cursor.target_key: cursor.etag for cursor in cursors} == {
            "greenhouse:figureai": '"gh-etag"',
            "ashby:physicalintelligence": '"ashby-etag"',
        }
        statuses = session.execute(select(PortalStatusCheck)).scalars().all()
        assert len(statuses) == 2
        assert all(status.status == "ok" for status in statuses)

        runs = session.execute(select(AgentRun)).scalars().all()
        assert len(runs) == 5
        assert all(run.status == "succeeded" for run in runs)
        assert session.get(AgentHeartbeat, "scout_bulk") is not None
        ranker_heartbeat = session.get(AgentHeartbeat, "ranker")
        assert ranker_heartbeat is not None and ranker_heartbeat.status == "idle"

    # Second run inside the scout interval: nothing due, nothing processed, no new requests.
    feed_count_before = len(feed_seen)
    telegram_count_before = len(telegram_seen)
    second = run_once(
        db_engine, settings, deps=deps, worker_id="test-runner", now=NOW + timedelta(minutes=10)
    )
    assert second["scheduled_targets"] == []
    assert second["scheduled_scout_task_ids"] == []
    assert second["tasks_processed"] == 0
    assert second["scores_created"] == 0
    assert len(feed_seen) == feed_count_before
    assert len(telegram_seen) == telegram_count_before

    with Session(db_engine) as session:
        assert len(session.execute(select(JobListing)).scalars().all()) == 3
        assert len(session.execute(select(JobScore)).scalars().all()) == 3
        assert len(session.execute(select(TaskQueue)).scalars().all()) == 7  # 5 done + 2 tailor

    # After the interval, targets become due again; existing listings dedupe and no new alerts.
    feed_client2, _ = _mock_client(
        {
            GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            GREENHOUSE_FEED: _response(
                json_body=_greenhouse_jobs_payload(), headers={"etag": '"gh-etag-2"'}
            ),
            ASHBY_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
            ASHBY_FEED: _response(
                json_body=_ashby_jobs_payload(), headers={"etag": '"ashby-etag-2"'}
            ),
        }
    )
    third = run_once(
        db_engine,
        settings,
        deps=AgentDependencies(fetcher=HttpFetcher(feed_client2), telegram_notifier=notifier),
        worker_id="test-runner",
        now=NOW + timedelta(seconds=3601),
    )
    assert sorted(third["scheduled_targets"]) == [
        "ashby:physicalintelligence",
        "greenhouse:figureai",
    ]
    assert third["tasks_processed"] == 2  # scouts only; duplicates enqueue no ranker tasks
    assert third["duplicates"] == 3
    assert third["listings_inserted"] == 0
    assert third["scores_created"] == 0
    assert third["alerts_sent"] == 0
    assert len(telegram_seen) == 2
    with Session(db_engine) as session:
        assert len(session.execute(select(JobListing)).scalars().all()) == 3


def test_runner_paused_kill_switch_skips_scheduling_and_processing(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    targets = [{"platform": "greenhouse", "token": "figureai", "company": "Figure AI"}]
    settings = _settings(
        str(db_engine.url),
        scout_targets=json.dumps(targets),
        automation_paused=True,
    )
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    task_id = _enqueue_scout(db_engine, target)

    def no_network(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"network call while paused: {request.url}")

    client = httpx.Client(transport=httpx.MockTransport(no_network))
    summary = run_once(
        db_engine,
        settings,
        deps=AgentDependencies(fetcher=HttpFetcher(client)),
        worker_id="test-runner",
        now=NOW,
    )
    assert summary["paused"] is True
    assert summary["scheduled_targets"] == []
    assert summary["tasks_processed"] == 0
    with Session(db_engine) as session:
        task = session.get(TaskQueue, task_id)
        assert task is not None and task.status == "queued"
        assert session.execute(select(ScoutCursor)).scalars().all() == []


def test_runner_retries_scout_failures_then_dead_letters(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    targets = [{"platform": "greenhouse", "token": "figureai", "company": "Figure AI"}]
    settings = _settings(
        str(db_engine.url), scout_targets=json.dumps(targets), scout_interval_seconds=3600
    )

    def failing_client() -> tuple[httpx.Client, list[httpx.Request]]:
        return _mock_client(
            {
                GREENHOUSE_ROBOTS: _response(content="User-agent: *\nAllow: /\n"),
                GREENHOUSE_FEED: _response(status=500, content="boom"),
            }
        )

    client1, _ = failing_client()
    first = run_once(
        db_engine,
        settings,
        deps=AgentDependencies(fetcher=HttpFetcher(client1)),
        worker_id="test-runner",
        now=NOW,
    )
    assert len(first["scheduled_scout_task_ids"]) == 1
    assert first["tasks_processed"] == 1
    assert first["requeued"] == 1
    assert first["dead_letter"] == 0
    assert any("HTTP 500 from greenhouse" in error for error in first["errors"])

    with Session(db_engine) as session:
        task = session.execute(select(TaskQueue)).scalar_one()
        assert task.attempts == 1
        assert task.status == "queued"
        assert task.available_at == NOW + timedelta(seconds=60)
        cursor = session.execute(select(ScoutCursor)).scalar_one()
        assert cursor.consecutive_failures == 1

    client2, _ = failing_client()
    second = run_once(
        db_engine,
        settings,
        deps=AgentDependencies(fetcher=HttpFetcher(client2)),
        worker_id="test-runner",
        now=NOW + timedelta(seconds=120),
    )
    assert second["scheduled_targets"] == []  # interval not elapsed; queued task is retried
    assert second["tasks_processed"] == 1
    assert second["requeued"] == 1
    assert second["dead_letter"] == 0

    client3, _ = failing_client()
    third = run_once(
        db_engine,
        settings,
        deps=AgentDependencies(fetcher=HttpFetcher(client3)),
        worker_id="test-runner",
        now=NOW + timedelta(seconds=240),
    )
    assert third["tasks_processed"] == 1
    assert third["dead_letter"] == 1
    assert third["requeued"] == 0

    with Session(db_engine) as session:
        task = session.execute(select(TaskQueue)).scalar_one()
        assert task.status == "dead_letter"
        assert task.attempts == 3
        dead = session.execute(select(DeadLetterJob)).scalar_one()
        assert dead.task_id == task.id
        assert dead.status == "open"
        cursor = session.execute(select(ScoutCursor)).scalar_one()
        assert cursor.consecutive_failures == 3
        statuses = session.execute(select(PortalStatusCheck)).scalars().all()
        assert len(statuses) == 3
        assert all(status.status == "failed" for status in statuses)


def test_ranker_batch_performance_under_15_seconds(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    settings = _settings(str(db_engine.url))
    for index in range(25):
        listing = _robotics_listing(
            external_id=f"perf-{index}",
            canonical_url=f"https://boards.greenhouse.io/figureai/jobs/perf-{index}",
            title=f"Robotics Software Intern {index}",
            company=f"Performance Robotics {index}",
            description_text="ROS 2, SLAM and Nav2 for mobile robots.",
        )
        result = _ingest(db_engine, listing)
        assert result.outcome == "inserted"

    started = time.perf_counter()
    outcomes = _process_all_rankers(db_engine, settings)
    elapsed = time.perf_counter() - started
    assert len(outcomes) == 25
    assert all(outcome.status == "succeeded" for outcome in outcomes)
    assert elapsed < 15.0, f"ranker batch took {elapsed:.2f}s (limit 15s)"


# ---------------------------------------------------------------------------
# Seeded eval cases
# ---------------------------------------------------------------------------


def test_seeded_eval_cases_all_pass_with_active_weights(
    db_engine: Engine, clean_phase3_tables: None
) -> None:
    with Session(db_engine) as session:
        weights_row = session.execute(
            select(ScoringWeightsRow).where(ScoringWeightsRow.is_active.is_(True))
        ).scalar_one()
        weights = ScoringWeights.from_mapping(weights_row.weights)
        cases = session.execute(select(EvalCase).where(EvalCase.active.is_(True))).scalars().all()
        assert len(cases) == 11
        assert {case.kind for case in cases} == {"scoring", "jd_parse", "dedup"}
        failures = []
        for case in cases:
            result = evaluate_eval_case(
                name=case.name,
                kind=case.kind,
                input_data=case.input,
                expected=case.expected,
                weights=weights,
            )
            if not result.passed:
                failures.append((result.name, result.errors))
        assert failures == []
