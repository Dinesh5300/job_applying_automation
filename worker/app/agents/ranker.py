"""Ranker agent: score a discovered listing, persist JobScore, queue tailor/alert.

Executable scoring rules live in ``app.policy.scoring``; the active versioned
``scoring_weights`` row supplies weights (v1 default 40/25/15/15/5). This agent
never submits anything: ``auto_submit_eligible`` is a computed flag only. It
enqueues a ``tailor`` task for scores >= 60 (left queued until Phase 4) and
sends a Telegram alert for scores >= 80 when configured.
"""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from typing import Any

from job_db.models import (
    AuditLog,
    JobListing,
    JobScore,
    Portal,
    PortalPolicy,
    TaskQueue,
)
from job_db.models import ScoringWeights as ScoringWeightsRow
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.common import AgentDependencies
from app.config import Settings
from app.policy.scoring import (
    CompensationInput,
    ScoringInput,
    ScoringWeights,
    evaluate_scoring,
)
from app.policy.types import (
    AUTO_SUBMIT_MIN_SCORE,
    TAILOR_MIN_SCORE,
    TELEGRAM_ALERT_MIN_SCORE,
    ActorType,
)
from app.queue import enqueue_task
from app.services.audit import record_audit
from app.services.telegram import TelegramNotifier, TelegramResult, send_job_alert

logger = logging.getLogger("app.agents.ranker")


def _active_weights(session: Session) -> ScoringWeightsRow:
    row = session.execute(
        select(ScoringWeightsRow).where(ScoringWeightsRow.is_active.is_(True))
    ).scalar_one_or_none()
    if row is None:
        raise RuntimeError("no active scoring_weights row")
    return row


def _portal_policy(session: Session, listing: JobListing) -> PortalPolicy | None:
    if listing.portal_id is None:
        return None
    portal = session.get(Portal, listing.portal_id)
    if portal is None or not portal.enabled:
        return None
    return session.execute(
        select(PortalPolicy).where(PortalPolicy.portal_id == portal.id)
    ).scalar_one_or_none()


def _active_tailor_task_exists(session: Session, dedupe_key: str) -> bool:
    task_id = session.execute(
        select(TaskQueue.id).where(
            TaskQueue.dedupe_key == dedupe_key,
            TaskQueue.status.in_(("queued", "leased")),
        )
    ).scalar_one_or_none()
    return task_id is not None


def _alert_already_sent(session: Session, listing_id: int) -> bool:
    audit_id = session.execute(
        select(AuditLog.id).where(
            AuditLog.action == "job.telegram_alerted",
            AuditLog.entity_type == "job_listing",
            AuditLog.entity_id == str(listing_id),
        )
    ).scalar_one_or_none()
    return audit_id is not None


def _pay_summary(listing: JobListing) -> str:
    if listing.raw_pay_text:
        return " ".join(listing.raw_pay_text.split())[:140]
    if listing.pay_type == "undisclosed":
        return "Undisclosed"
    if listing.pay_min is not None or listing.pay_max is not None:
        low = listing.pay_min if listing.pay_min is not None else listing.pay_max
        high = listing.pay_max if listing.pay_max is not None else listing.pay_min
        amount = f"{low}" if low == high else f"{low}-{high}"
        currency = listing.pay_currency or ""
        period = f"/{listing.pay_period}" if listing.pay_period else ""
        return f"{currency} {amount}{period}".strip()
    return listing.pay_type


def _resolve_notifier(settings: Settings, deps: AgentDependencies) -> TelegramNotifier:
    if deps.telegram_notifier is not None:
        return deps.telegram_notifier
    if deps.http_client is not None:
        return TelegramNotifier(settings, client=deps.http_client)
    return TelegramNotifier(settings)


def handle_ranker_task(
    session: Session,
    task: TaskQueue,
    settings: Settings,
    deps: AgentDependencies,
    moment: datetime,
) -> dict[str, Any]:
    payload = dict(task.payload or {})
    raw_listing_id = payload.get("job_listing_id")
    if raw_listing_id is None:
        raise ValueError("ranker task payload missing job_listing_id")
    try:
        listing_id = int(raw_listing_id)
    except (TypeError, ValueError):
        raise ValueError("job_listing_id must be an integer") from None

    listing = session.get(JobListing, listing_id)
    if listing is None:
        raise ValueError(f"job listing not found: {listing_id}")
    weights_row = _active_weights(session)
    existing_score = session.execute(
        select(JobScore).where(
            JobScore.job_listing_id == listing.id,
            JobScore.scoring_weights_id == weights_row.id,
        )
    ).scalar_one_or_none()
    if existing_score is not None:
        return {
            "job_listing_id": int(listing.id),
            "job_score_id": int(existing_score.id),
            "already_scored": True,
            "total": str(existing_score.total),
            "status": listing.status,
            "tailor_task_enqueued": False,
            "telegram_alert": None,
        }

    try:
        weights = ScoringWeights.from_mapping(weights_row.weights)
    except ValueError as exc:
        raise RuntimeError(f"active scoring_weights invalid: {exc}") from None

    policy = _portal_policy(session, listing)
    portal_capability = policy.capability if policy is not None else "gated"
    details = listing.details or {}
    is_company_direct = bool(details.get("is_company_direct", listing.source == "careers"))
    has_captcha = bool(details.get("captcha_detected", False))
    remote = bool(details.get("remote", False))

    pay_confidence: float | None = None
    if listing.pay_confidence is not None:
        pay_confidence = float(listing.pay_confidence)
    compensation = CompensationInput(
        pay_type=listing.pay_type,
        pay_min=listing.pay_min,
        pay_max=listing.pay_max,
        pay_currency=listing.pay_currency,
        pay_period=listing.pay_period,
        pay_confidence=pay_confidence,
        role_type=listing.role_type,
    )
    scoring_input = ScoringInput(
        title=listing.role_title,
        company=listing.company,
        location=listing.location,
        remote=remote,
        description=listing.jd_text or "",
        posted_at=listing.posted_at,
        first_seen_at=listing.first_seen_at,
        posted_at_uncertain=listing.posted_at_uncertain,
        role_type=listing.role_type,
        compensation=compensation,
        portal_capability=portal_capability,
        is_company_direct=is_company_direct,
        has_captcha=has_captcha,
        now=moment,
    )
    decision = evaluate_scoring(scoring_input, weights, now=moment)
    total_text = str(decision.total.quantize(Decimal("0.01")))

    reasons: dict[str, Any] = dict(decision.reasons)
    reasons["thresholds"] = {
        "telegram_alert_min_score": str(TELEGRAM_ALERT_MIN_SCORE),
        "tailor_min_score": str(TAILOR_MIN_SCORE),
        "auto_submit_min_score": str(AUTO_SUBMIT_MIN_SCORE),
    }
    reasons["decision"] = {
        "tailor_eligible": decision.tailor_eligible,
        "alert_required": decision.alert_required,
        "auto_submit_eligible": decision.auto_submit_eligible,
    }

    score = JobScore(
        job_listing_id=listing.id,
        scoring_weights_id=weights_row.id,
        total=decision.total,
        domain_score=decision.domain,
        compensation_score=decision.compensation,
        freshness_score=decision.freshness,
        location_score=decision.location,
        portal_score=decision.portal,
        reasons=reasons,
        auto_submit_eligible=decision.auto_submit_eligible,
        scored_at=moment,
    )
    session.add(score)
    session.flush()

    if decision.hard_rejected:
        listing.status = "rejected"
    else:
        listing.status = "scored"

    tailor_task_id: int | None = None
    if decision.tailor_eligible and not decision.hard_rejected:
        dedupe_key = f"tailor:job:{listing.id}"
        if not _active_tailor_task_exists(session, dedupe_key):
            tailor_task = enqueue_task(
                session,
                agent_name="tailor",
                task_type="tailor_package",
                event_name="job.prioritized",
                payload={
                    "job_listing_id": int(listing.id),
                    "job_score_id": int(score.id),
                    "score": total_text,
                },
                priority=max(0, int(decision.total)),
                available_at=moment,
                dedupe_key=dedupe_key,
            )
            tailor_task_id = int(tailor_task.id)

    telegram_info: dict[str, Any] | None = None
    if decision.alert_required and not decision.hard_rejected:
        if _alert_already_sent(session, int(listing.id)):
            telegram_info = {
                "sent": False,
                "reason": "already_alerted",
                "message_id": None,
                "http_status": None,
            }
        else:
            notifier = _resolve_notifier(settings, deps)
            result: TelegramResult = send_job_alert(
                notifier,
                title=listing.role_title,
                company=listing.company,
                location=listing.location,
                url=listing.canonical_url,
                total=decision.total,
                role_type=listing.role_type,
                pay_summary=_pay_summary(listing),
                domain_tier=decision.domain_tier,
            )
            telegram_info = result.as_dict()
            if result.sent:
                listing.status = "alerted"
                record_audit(
                    session,
                    actor_type=ActorType.AGENT,
                    actor_id="ranker",
                    action="job.telegram_alerted",
                    entity_type="job_listing",
                    entity_id=str(listing.id),
                    summary=(
                        f"Telegram alert sent: {listing.company} — {listing.role_title} "
                        f"(score {total_text})"
                    ),
                    details={
                        "job_score_id": int(score.id),
                        "score": total_text,
                        "message_id": result.message_id,
                    },
                )
            elif notifier.configured:
                record_audit(
                    session,
                    actor_type=ActorType.AGENT,
                    actor_id="ranker",
                    action="job.telegram_alert_failed",
                    entity_type="job_listing",
                    entity_id=str(listing.id),
                    summary=(
                        f"Telegram alert failed ({result.reason}) for "
                        f"{listing.company} — {listing.role_title}"
                    ),
                    details={
                        "job_score_id": int(score.id),
                        "reason": result.reason,
                        "http_status": result.http_status,
                    },
                )
    if telegram_info is not None:
        # Assign a fresh dict: in-place JSON mutation is not tracked by SQLAlchemy.
        score.reasons = {**reasons, "telegram_alert": telegram_info}

    session.flush()
    output = {
        "job_listing_id": int(listing.id),
        "job_score_id": int(score.id),
        "already_scored": False,
        "total": total_text,
        "domain_tier": decision.domain_tier,
        "hard_rejected": decision.hard_rejected,
        "tailor_eligible": decision.tailor_eligible,
        "alert_required": decision.alert_required,
        "auto_submit_eligible": decision.auto_submit_eligible,
        "tailor_task_enqueued": tailor_task_id is not None,
        "tailor_task_id": tailor_task_id,
        "telegram_alert": telegram_info,
        "status": listing.status,
    }
    logger.info(
        "ranker scored listing=%s total=%s tier=%s status=%s tailor_task=%s alert=%s",
        listing.id,
        decision.total,
        decision.domain_tier,
        listing.status,
        tailor_task_id,
        telegram_info.get("reason") if telegram_info else "not_required",
    )
    return output


__all__ = ["handle_ranker_task"]
