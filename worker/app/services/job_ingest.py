"""Durable job-listing ingestion: exact + fuzzy dedup, insert, enqueue ranker.

Layer-1 duplicates (same canonical URL or same company/role/location
fingerprint) are skipped silently because re-scouting is expected. Layer-2
fuzzy matches are never silently merged: they are logged once to ``audit_log``
for human review and skipped. Unique listings are inserted and a durable
``ranker`` task (event ``job.discovered``) is enqueued.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from job_db.models import AuditLog, JobListing, TaskQueue
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.policy.dedup import (
    DedupCandidate,
    DedupOutcome,
    canonical_url_hash,
    evaluate_dedup,
    normalize_url,
)
from app.policy.types import ActorType
from app.queue import enqueue_task
from app.services.audit import record_audit
from app.sources.models import ScoutListing

_ALLOWED_ROLE_TYPES = frozenset({"internship", "full_time", "unknown"})
_ALLOWED_PAY_TYPES = frozenset({"fixed", "variable", "esop", "undisclosed"})
_ALLOWED_PAY_PERIODS = frozenset({"hour", "day", "week", "month", "year"})


@dataclass(frozen=True)
class IngestResult:
    outcome: str  # inserted | duplicate | fuzzy_review | invalid
    listing_id: int | None = None
    ranker_task_id: int | None = None
    reason: str = ""
    canonical_url_hash: str | None = None
    matched_listing_id: int | None = None
    similarity: float | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "listing_id": self.listing_id,
            "ranker_task_id": self.ranker_task_id,
            "reason": self.reason,
            "matched_listing_id": self.matched_listing_id,
            "similarity": self.similarity,
        }


def _coerce_utc(value: datetime | None, fallback: datetime) -> datetime:
    if value is None:
        return fallback
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _clean_pay(
    listing: ScoutListing,
) -> tuple[Decimal | None, Decimal | None, str | None, str | None, str, Decimal | None]:
    pay_type = (listing.pay_type or "undisclosed").strip().lower()
    if pay_type not in _ALLOWED_PAY_TYPES:
        pay_type = "undisclosed"
    pay_min = listing.pay_min
    pay_max = listing.pay_max
    if pay_min is not None and pay_max is not None and pay_min > pay_max:
        pay_min, pay_max = pay_max, pay_min
    if pay_min is not None and pay_min < 0:
        pay_min = None
    if pay_max is not None and pay_max < 0:
        pay_max = None
    pay_currency = listing.pay_currency.strip().upper() if listing.pay_currency else None
    pay_period = (listing.pay_period or "").strip().lower() or None
    if pay_type == "undisclosed" and pay_min is None and pay_max is None:
        # Do not keep unbacked currency/period on an undisclosed pay record.
        pay_currency = None
        pay_period = None
    if pay_period not in _ALLOWED_PAY_PERIODS:
        pay_period = None
    confidence: Decimal | None = None
    if listing.pay_confidence is not None:
        clamped = max(0.0, min(1.0, float(listing.pay_confidence)))
        confidence = Decimal(str(round(clamped, 2)))
    return pay_min, pay_max, pay_currency or None, pay_period, pay_type, confidence


def _active_ranker_task_exists(session: Session, dedupe_key: str) -> bool:
    existing_id = session.execute(
        select(TaskQueue.id).where(
            TaskQueue.dedupe_key == dedupe_key,
            TaskQueue.status.in_(("queued", "leased")),
        )
    ).scalar_one_or_none()
    return existing_id is not None


def _existing_candidates(session: Session) -> list[tuple[int, DedupCandidate]]:
    rows = session.execute(
        select(
            JobListing.id,
            JobListing.canonical_url,
            JobListing.company,
            JobListing.role_title,
            JobListing.location,
            JobListing.posted_at,
            JobListing.first_seen_at,
        )
    ).all()
    candidates: list[tuple[int, DedupCandidate]] = []
    for row in rows:
        reference = row.posted_at or row.first_seen_at
        candidates.append(
            (
                int(row.id),
                DedupCandidate(
                    canonical_url=row.canonical_url,
                    company=row.company,
                    role_title=row.role_title,
                    location=row.location,
                    posted_at=reference.date() if reference is not None else None,
                ),
            )
        )
    return candidates


def _fuzzy_audit_exists(session: Session, candidate_url_hash_value: str) -> bool:
    existing_id = session.execute(
        select(AuditLog.id).where(
            AuditLog.action == "job.dedup_fuzzy_review",
            AuditLog.details["candidate_url_hash"].astext == candidate_url_hash_value,
        )
    ).scalar_one_or_none()
    return existing_id is not None


def ingest_listing(
    session: Session,
    listing: ScoutListing,
    *,
    portal_id: int | None = None,
    actor_id: str = "scout",
    now: datetime | None = None,
) -> IngestResult:
    """Deduplicate and persist one normalized listing. Caller owns the transaction."""
    moment = _coerce_utc(now, datetime.now(UTC))
    try:
        normalized_url = normalize_url(listing.canonical_url)
    except ValueError:
        return IngestResult(outcome="invalid", reason="invalid_url")
    title = listing.title.strip()
    company = listing.company.strip()
    if not title or not company:
        return IngestResult(outcome="invalid", reason="missing_required_field")

    try:
        url_hash = canonical_url_hash(normalized_url)
    except ValueError:
        return IngestResult(outcome="invalid", reason="invalid_url")

    posted_at = _coerce_utc(listing.posted_at, moment) if listing.posted_at else None
    reference_date = (posted_at or moment).date()
    candidate = DedupCandidate(
        canonical_url=normalized_url,
        company=company,
        role_title=title,
        location=listing.location.strip(),
        posted_at=reference_date,
    )
    indexed_existing = _existing_candidates(session)
    existing_candidates = [item for _, item in indexed_existing]
    decision = evaluate_dedup(candidate, existing_candidates)
    if decision.outcome is not DedupOutcome.UNIQUE:
        matched_id: int | None = None
        if decision.matched_index is not None:
            matched_id = indexed_existing[decision.matched_index][0]
        if decision.outcome is DedupOutcome.FUZZY_REVIEW:
            if not _fuzzy_audit_exists(session, decision.canonical_url_hash):
                record_audit(
                    session,
                    actor_type=ActorType.AGENT,
                    actor_id=actor_id,
                    action="job.dedup_fuzzy_review",
                    entity_type="job_listing",
                    entity_id=matched_id,
                    summary=(
                        "Fuzzy duplicate candidate requires human review: "
                        f"{company} — {title} ({listing.location})"
                    ),
                    details={
                        "candidate_url": normalized_url,
                        "candidate_url_hash": decision.canonical_url_hash,
                        "company": company,
                        "role_title": title,
                        "location": listing.location.strip(),
                        "posted_at": reference_date.isoformat(),
                        "matched_listing_id": matched_id,
                        "similarity": decision.similarity,
                        "reasons": [reason.value for reason in decision.reasons],
                    },
                )
            return IngestResult(
                outcome="fuzzy_review",
                reason="fuzzy_match",
                canonical_url_hash=decision.canonical_url_hash,
                matched_listing_id=matched_id,
                similarity=decision.similarity,
            )
        return IngestResult(
            outcome="duplicate",
            listing_id=matched_id,
            reason=",".join(reason.value for reason in decision.reasons),
            canonical_url_hash=decision.canonical_url_hash,
            matched_listing_id=matched_id,
        )

    pay_min, pay_max, pay_currency, pay_period, pay_type, pay_confidence = _clean_pay(listing)
    role_type = (listing.role_type or "unknown").strip().lower()
    if role_type not in _ALLOWED_ROLE_TYPES:
        role_type = "unknown"
    details: dict[str, Any] = dict(listing.details)
    if listing.canonical_url.strip() != normalized_url:
        details.setdefault("original_url", listing.canonical_url.strip())

    row = JobListing(
        portal_id=portal_id,
        source=listing.platform,
        external_id=listing.external_id,
        canonical_url=normalized_url,
        canonical_url_hash=decision.canonical_url_hash,
        company=company,
        role_title=title,
        location=listing.location.strip(),
        company_role_location_hash=decision.company_role_location_hash,
        role_type=role_type,
        posted_at=posted_at,
        posted_at_uncertain=bool(listing.posted_at_uncertain),
        first_seen_at=moment,
        jd_text=listing.description_text or None,
        raw_pay_text=listing.raw_pay_text,
        pay_min=pay_min,
        pay_max=pay_max,
        pay_currency=pay_currency,
        pay_period=pay_period,
        pay_type=pay_type,
        pay_confidence=pay_confidence,
        status="discovered",
        details=details,
    )
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:
        # A concurrent scout inserted the same fingerprint between our check and flush.
        existing_id = session.execute(
            select(JobListing.id).where(
                (JobListing.canonical_url_hash == url_hash)
                | (JobListing.company_role_location_hash == decision.company_role_location_hash)
            )
        ).scalar_one_or_none()
        return IngestResult(
            outcome="duplicate",
            listing_id=int(existing_id) if existing_id is not None else None,
            reason="unique_constraint_race",
            canonical_url_hash=url_hash,
            matched_listing_id=int(existing_id) if existing_id is not None else None,
        )

    dedupe_key = f"ranker:job:{row.id}"
    task_id: int | None = None
    if not _active_ranker_task_exists(session, dedupe_key):
        task = enqueue_task(
            session,
            agent_name="ranker",
            task_type="score_job",
            event_name="job.discovered",
            payload={"job_listing_id": int(row.id)},
            priority=0,
            available_at=moment,
            dedupe_key=dedupe_key,
        )
        task_id = int(task.id)
    return IngestResult(
        outcome="inserted",
        listing_id=int(row.id),
        ranker_task_id=task_id,
        canonical_url_hash=decision.canonical_url_hash,
    )


def ingest_listings(
    session: Session,
    listings: Sequence[ScoutListing],
    *,
    portal_id: int | None = None,
    actor_id: str = "scout",
    now: datetime | None = None,
) -> list[IngestResult]:
    return [
        ingest_listing(
            session,
            listing,
            portal_id=portal_id,
            actor_id=actor_id,
            now=now,
        )
        for listing in listings
    ]


__all__ = ["IngestResult", "ingest_listing", "ingest_listings"]
