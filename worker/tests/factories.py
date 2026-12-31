"""Typed test factories (no production data here)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from job_db.models import JobListing, Portal, PortalPolicy, VerifiedFact

from app.policy.types import (
    FactKind,
    FactStatus,
    LoginPolicy,
    PortalCapability,
    PortalPolicySnapshot,
    SafetyConfig,
    SubmissionRequest,
)


def friendly_portal_snapshot(**overrides: Any) -> PortalPolicySnapshot:
    values: dict[str, Any] = {
        "portal_slug": "greenhouse",
        "capability": PortalCapability.FRIENDLY_ATS,
        "adapter_name": "greenhouse",
        "allowed_surfaces": ("https://boards.greenhouse.io/*",),
        "robots_txt_checked": True,
        "rate_limit_per_hour": 30,
        "login_policy": LoginPolicy.NONE,
        "auto_submit_allowed": True,
        "user_signed_off": True,
    }
    values.update(overrides)
    return PortalPolicySnapshot(**values)


def gated_portal_snapshot(**overrides: Any) -> PortalPolicySnapshot:
    values: dict[str, Any] = {
        "portal_slug": "linkedin",
        "capability": PortalCapability.GATED,
        "adapter_name": "linkedin",
        "allowed_surfaces": ("https://www.linkedin.com/jobs/*",),
        "robots_txt_checked": False,
        "rate_limit_per_hour": 10,
        "login_policy": LoginPolicy.HUMAN_ONLY,
        "auto_submit_allowed": False,
        "user_signed_off": False,
    }
    values.update(overrides)
    return PortalPolicySnapshot(**values)


def live_config(**overrides: Any) -> SafetyConfig:
    """Non-default live config used only in tests to exercise allow paths."""
    values: dict[str, Any] = {
        "dry_run": False,
        "auto_submit_mode": "live",
        "auto_submit_probation_count": 10,
        "voice_enabled": False,
        "automation_paused": False,
        "daily_llm_cost_cap_usd": 2,
    }
    values.update(overrides)
    return SafetyConfig(**values)


def submission_request(**overrides: Any) -> SubmissionRequest:
    values: dict[str, Any] = {
        "portal": friendly_portal_snapshot(),
        "adapter_in_allowlist": True,
        "captcha_detected": False,
        "package_ready": True,
        "qa_passed": True,
        "score": 85,
        "duplicate_exists": False,
        "probation_completed_count": 0,
    }
    values.update(overrides)
    return SubmissionRequest(**values)


def verified_fact(**overrides: Any) -> VerifiedFact:
    values: dict[str, Any] = {
        "kind": "proven_skill",
        "name": "ROS 2",
        "statement": "Built ROS 2 navigation nodes for a differential-drive robot.",
        "evidence_quote": (
            "Developed ROS 2 Nav2 navigation stack for an autonomous robot, 3,000 lines."
        ),
        "source_ref": "github.com/Dinesh5300/robot-nav",
        "status": "verified",
    }
    values.update(overrides)
    return VerifiedFact(**values)


def fact_evidence(**overrides: Any) -> Any:
    from app.policy.facts import FactEvidence

    values: dict[str, Any] = {
        "fact_id": "1",
        "kind": FactKind.PROVEN_SKILL,
        "status": FactStatus.VERIFIED,
        "evidence_quote": (
            "Developed ROS 2 Nav2 navigation stack for an autonomous robot, 3,000 lines."
        ),
        "source_ref": "github.com/Dinesh5300/robot-nav",
        "name": "ROS 2",
        "statement": "Built ROS 2 navigation nodes for a differential-drive robot.",
    }
    values.update(overrides)
    return FactEvidence(**values)


def make_portal(
    session: Any, *, slug: str = "greenhouse", category: str = "friendly_ats"
) -> Portal:
    portal = Portal(
        name=f"{slug.title()} Portal",
        slug=slug,
        category=category,
        base_url=f"https://{slug}.example",
        adapter_name=slug,
        enabled=True,
    )
    session.add(portal)
    session.flush()
    return portal


def make_portal_policy(session: Any, portal: Portal, **overrides: Any) -> PortalPolicy:
    values: dict[str, Any] = {
        "portal_id": portal.id,
        "capability": "friendly_ats",
        "allowed_surfaces": ["https://boards.greenhouse.io/*"],
        "robots_txt_checked": True,
        "robots_txt_checked_at": datetime.now(UTC),
        "rate_limit_per_hour": 30,
        "login_policy": "none",
        "auto_submit_allowed": True,
        "captcha_allowed": False,
        "canary_enabled": True,
        "user_signoff_at": datetime.now(UTC),
    }
    values.update(overrides)
    policy = PortalPolicy(**values)
    session.add(policy)
    session.flush()
    return policy


def make_job_listing(
    session: Any, *, url: str, company: str, title: str, location: str
) -> JobListing:
    import hashlib

    url_hash = hashlib.sha256(url.encode()).hexdigest()
    crl_hash = hashlib.sha256(f"{company}|{title}|{location}".encode()).hexdigest()
    listing = JobListing(
        source="greenhouse",
        canonical_url=url,
        canonical_url_hash=url_hash,
        company=company,
        role_title=title,
        location=location,
        company_role_location_hash=crl_hash,
    )
    session.add(listing)
    session.flush()
    return listing
