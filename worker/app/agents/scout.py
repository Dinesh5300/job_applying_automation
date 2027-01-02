"""Scout agents: public read-only board/careers fetch -> dedup -> ranker queue.

Portal onboarding is enforced in code: the target's platform must have an
enabled ``portals`` row and a ``portal_policies`` row. robots.txt is checked
(fail-closed) before every conditional GET. ETag/Last-Modified cursors live in
``scout_cursors``; 304 responses update timestamps without ingesting.
"""

from __future__ import annotations

import contextlib
import logging
from collections import Counter
from datetime import datetime
from typing import Any

import httpx
from job_db.models import Portal, PortalPolicy, PortalStatusCheck, ScoutCursor, TaskQueue
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.common import AgentDependencies, safe_error
from app.config import Settings
from app.services.job_ingest import ingest_listings
from app.sources import get_adapter
from app.sources.http import HttpFetcher
from app.sources.models import FetchOutcome, ScoutListing, SourceFetchError
from app.sources.robots import RobotsChecker, RobotsDecision
from app.sources.targets import ScoutTarget

logger = logging.getLogger("app.agents.scout")


def _get_or_create_cursor(session: Session, target: ScoutTarget, portal_id: int) -> ScoutCursor:
    cursor = session.execute(
        select(ScoutCursor).where(ScoutCursor.target_key == target.target_key)
    ).scalar_one_or_none()
    if cursor is None:
        cursor = ScoutCursor(
            target_key=target.target_key,
            platform=target.platform,
            portal_id=portal_id,
            consecutive_failures=0,
        )
        session.add(cursor)
        session.flush()
    elif cursor.portal_id != portal_id:
        cursor.portal_id = portal_id
    return cursor


def _record_scout_failure(
    session: Session,
    *,
    target: ScoutTarget,
    portal_id: int,
    adapter_name: str,
    error: str,
    moment: datetime,
    http_status: int | None = None,
) -> None:
    """Persist cursor failure + portal status in a clean transaction before raising."""
    with contextlib.suppress(Exception):
        session.rollback()
    cursor = _get_or_create_cursor(session, target, portal_id)
    cursor.last_checked_at = moment
    cursor.last_http_status = http_status
    cursor.last_error = error[:500]
    cursor.consecutive_failures = (cursor.consecutive_failures or 0) + 1
    cursor.updated_at = moment
    session.add(
        PortalStatusCheck(
            portal_id=portal_id,
            adapter_name=adapter_name,
            checked_at=moment,
            status="failed",
            canary_ok=False,
            zero_yield=False,
            http_status=http_status,
            latency_ms=None,
            error=error[:500],
        )
    )
    session.commit()


def _count_results(results: list[Any]) -> Counter[str]:
    counts: Counter[str] = Counter()
    for item in results:
        counts[str(item.outcome)] += 1
    return counts


def handle_scout_task(
    session: Session,
    task: TaskQueue,
    settings: Settings,
    deps: AgentDependencies,
    moment: datetime,
) -> dict[str, Any]:
    payload = dict(task.payload or {})
    try:
        target = ScoutTarget.from_payload(payload)
    except ValueError as exc:
        raise SourceFetchError(str(exc)) from None

    portal = session.execute(
        select(Portal).where(Portal.slug == target.platform)
    ).scalar_one_or_none()
    policy = None
    if portal is not None:
        policy = session.execute(
            select(PortalPolicy).where(PortalPolicy.portal_id == portal.id)
        ).scalar_one_or_none()
    if portal is None or not portal.enabled or policy is None:
        raise SourceFetchError(
            f"portal not enabled or missing portal_policies entry: {target.platform}"
        )
    portal_id = int(portal.id)
    adapter = get_adapter(target.platform)
    fetch_url = adapter.build_url(target)
    robots_url = adapter.robots_url(target)
    agent_name = target.agent_name

    cursor = _get_or_create_cursor(session, target, portal_id)
    etag = cursor.etag
    last_modified = cursor.last_modified

    owned_client: httpx.Client | None = None
    try:
        fetcher = deps.fetcher
        if fetcher is None:
            client = deps.http_client
            if client is None:
                owned_client = httpx.Client()
                client = owned_client
            fetcher = HttpFetcher(client)
        robots = deps.robots_checker or RobotsChecker(fetcher, user_agent=fetcher.user_agent)

        try:
            robots_decision: RobotsDecision = robots.check(robots_url, fetch_url, now=moment)
        except Exception as exc:  # noqa: BLE001 - fail closed
            error = f"robots_check_failed:{safe_error(exc)}"
            _record_scout_failure(
                session,
                target=target,
                portal_id=portal_id,
                adapter_name=adapter.platform,
                error=error,
                moment=moment,
            )
            raise SourceFetchError(error) from None

        if not robots_decision.allowed:
            reason = robots_decision.reason or "disallowed"
            error = f"robots_blocked:{reason}"
            _record_scout_failure(
                session,
                target=target,
                portal_id=portal_id,
                adapter_name=adapter.platform,
                error=error,
                moment=moment,
                http_status=robots_decision.http_status,
            )
            raise SourceFetchError(error)

        try:
            outcome: FetchOutcome = adapter.fetch(
                fetcher,
                target,
                etag=etag,
                last_modified=last_modified,
                now=moment,
            )
        except SourceFetchError as exc:
            error = safe_error(exc)
            _record_scout_failure(
                session,
                target=target,
                portal_id=portal_id,
                adapter_name=adapter.platform,
                error=error,
                moment=moment,
            )
            raise SourceFetchError(error) from None

        if outcome.not_modified:
            cursor = _get_or_create_cursor(session, target, portal_id)
            cursor.etag = outcome.etag or cursor.etag
            cursor.last_modified = outcome.last_modified or cursor.last_modified
            cursor.last_http_status = outcome.http_status
            cursor.last_checked_at = moment
            cursor.last_success_at = moment
            cursor.last_error = None
            cursor.consecutive_failures = 0
            cursor.updated_at = moment
            session.add(
                PortalStatusCheck(
                    portal_id=portal_id,
                    adapter_name=adapter.platform,
                    checked_at=moment,
                    status="ok",
                    canary_ok=True,
                    zero_yield=False,
                    http_status=outcome.http_status,
                    latency_ms=outcome.latency_ms,
                    error=None,
                )
            )
            output: dict[str, Any] = {
                "target_key": target.target_key,
                "platform": target.platform,
                "agent": agent_name,
                "not_modified": True,
                "http_status": outcome.http_status,
                "latency_ms": outcome.latency_ms,
                "listings_seen": 0,
                "inserted": 0,
                "duplicate": 0,
                "fuzzy_review": 0,
                "invalid": 0,
                "ranker_tasks_enqueued": 0,
            }
            return output

        listings: list[ScoutListing] = outcome.listings
        results = ingest_listings(
            session,
            listings,
            portal_id=portal_id,
            actor_id=agent_name,
            now=moment,
        )
        counts = _count_results(results)
        inserted = counts.get("inserted", 0)
        duplicate = counts.get("duplicate", 0)
        fuzzy = counts.get("fuzzy_review", 0)
        invalid = counts.get("invalid", 0)
        ranker_tasks = sum(1 for item in results if item.ranker_task_id is not None)

        cursor = _get_or_create_cursor(session, target, portal_id)
        cursor.etag = outcome.etag
        cursor.last_modified = outcome.last_modified
        cursor.last_http_status = outcome.http_status
        cursor.last_checked_at = moment
        cursor.last_success_at = moment
        cursor.last_error = None
        cursor.consecutive_failures = 0
        cursor.updated_at = moment
        zero_yield = len(listings) == 0
        session.add(
            PortalStatusCheck(
                portal_id=portal_id,
                adapter_name=adapter.platform,
                checked_at=moment,
                status="degraded" if zero_yield else "ok",
                canary_ok=not zero_yield,
                zero_yield=zero_yield,
                http_status=outcome.http_status,
                latency_ms=outcome.latency_ms,
                error=None,
            )
        )
        session.flush()
        output = {
            "target_key": target.target_key,
            "platform": target.platform,
            "agent": agent_name,
            "not_modified": False,
            "http_status": outcome.http_status,
            "latency_ms": outcome.latency_ms,
            "listings_seen": len(listings),
            "inserted": inserted,
            "duplicate": duplicate,
            "fuzzy_review": fuzzy,
            "invalid": invalid,
            "ranker_tasks_enqueued": ranker_tasks,
        }
        logger.info(
            "scout fetched target=%s listings=%s inserted=%s duplicate=%s fuzzy=%s invalid=%s",
            target.target_key,
            len(listings),
            inserted,
            duplicate,
            fuzzy,
            invalid,
        )
        return output
    finally:
        if owned_client is not None:
            owned_client.close()


__all__ = ["handle_scout_task"]
