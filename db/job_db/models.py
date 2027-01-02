"""SQLAlchemy models for the Job_applying_auto PostgreSQL schema (Phase 1).

Spec tables (14):
  verified_facts, base_resumes, portals, job_listings, job_scores,
  application_packages, applications, email_events, portal_status_checks,
  agent_heartbeats, agent_runs, dead_letter_jobs, daily_metrics, llm_usage

Plan v2 additions (5):
  audit_log, portal_policies, scoring_weights, eval_cases, task_queue

Phase 3 addition (1):
  scout_cursors
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from job_db.base import Base

SHA256_PATTERN = "^[0-9a-f]{64}$"
EMPTY_JSONB = text("'{}'::jsonb")
EMPTY_JSONB_LIST = text("'[]'::jsonb")


class VerifiedFact(Base):
    """Evidence-backed candidate fact. Only `verified` facts may be used in packages."""

    __tablename__ = "verified_facts"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('proven_skill', 'roadmap_skill', 'project', 'experience', "
            "'education', 'certification')",
            name="kind_valid",
        ),
        CheckConstraint("status IN ('unverified', 'verified', 'rejected')", name="status_valid"),
        CheckConstraint("length(btrim(evidence_quote)) > 0", name="evidence_quote_not_empty"),
        CheckConstraint("length(btrim(source_ref)) > 0", name="source_ref_not_empty"),
        CheckConstraint(
            "valid_until IS NULL OR valid_from IS NULL OR valid_until >= valid_from",
            name="validity_window_ordered",
        ),
        CheckConstraint("code IS NULL OR length(btrim(code)) > 0", name="code_not_blank"),
        UniqueConstraint("code", name="uq_verified_facts_code"),
        Index("ix_verified_facts_status", "status"),
        Index("ix_verified_facts_kind", "kind"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # Stable seed code (e.g. "F001") used to link manifests/resumes to facts across environments.
    code: Mapped[str | None] = mapped_column(Text, nullable=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    statement: Mapped[str] = mapped_column(Text, nullable=False)
    evidence_quote: Mapped[str] = mapped_column(Text, nullable=False)
    source_ref: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'unverified'"))
    valid_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    valid_until: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class BaseResume(Base):
    __tablename__ = "base_resumes"
    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_base_resumes_name_version"),
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint(f"sha256 ~ '{SHA256_PATTERN}'", name="sha256_hex"),
        CheckConstraint("storage_backend IN ('local', 's3')", name="storage_backend_valid"),
        CheckConstraint(
            "job_type IS NULL OR job_type IN ('internship', 'new_grad', 'both')",
            name="job_type_valid",
        ),
        Index("ix_base_resumes_is_active", "is_active"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))
    file_path: Mapped[str] = mapped_column(Text, nullable=False)
    sha256: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    # Manifest metadata used to pick the right base resume for a job and trace its facts.
    domain_tier: Mapped[str | None] = mapped_column(Text, nullable=True)
    job_type: Mapped[str | None] = mapped_column(Text, nullable=True)
    target_roles: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB_LIST
    )
    fact_codes: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB_LIST
    )
    roadmap_fact_codes: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB_LIST
    )
    # Object storage location: backend "local" (path under local storage root) or "s3".
    storage_backend: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'local'")
    )
    storage_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Portal(Base):
    __tablename__ = "portals"
    __table_args__ = (
        CheckConstraint("category IN ('friendly_ats', 'gated')", name="category_valid"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    slug: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    category: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'gated'"))
    base_url: Mapped[str] = mapped_column(Text, nullable=False)
    adapter_name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    # A portal is disabled until a portal_policies entry and sign-off exist.
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PortalPolicy(Base):
    """Executable policy row for a portal. Adding a portal requires this entry + sign-off."""

    __tablename__ = "portal_policies"
    __table_args__ = (
        UniqueConstraint("portal_id", name="uq_portal_policies_portal_id"),
        CheckConstraint("capability IN ('friendly_ats', 'gated')", name="capability_valid"),
        CheckConstraint(
            "login_policy IN ('none', 'human_only', 'forbidden')", name="login_policy_valid"
        ),
        # CAPTCHA bypass is never permitted for any portal.
        CheckConstraint("captcha_allowed = false", name="captcha_never_allowed"),
        CheckConstraint(
            "robots_txt_checked = false OR robots_txt_checked_at IS NOT NULL",
            name="robots_checked_requires_timestamp",
        ),
        CheckConstraint(
            "rate_limit_per_hour IS NULL OR rate_limit_per_hour > 0",
            name="rate_limit_positive",
        ),
        # Auto-submit is only possible for a friendly ATS with no login, robots checked, sign-off.
        CheckConstraint(
            "auto_submit_allowed = false OR ("
            "capability = 'friendly_ats' AND login_policy = 'none' "
            "AND robots_txt_checked = true AND user_signoff_at IS NOT NULL "
            "AND captcha_allowed = false)",
            name="auto_submit_guard",
        ),
        CheckConstraint(
            "capability = 'friendly_ats' OR auto_submit_allowed = false",
            name="gated_never_auto_submit",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    portal_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("portals.id", ondelete="CASCADE"), nullable=False
    )
    capability: Mapped[str] = mapped_column(Text, nullable=False)
    allowed_surfaces: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB_LIST
    )
    robots_txt_checked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    robots_txt_checked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    rate_limit_per_hour: Mapped[int | None] = mapped_column(Integer, nullable=True)
    login_policy: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'human_only'")
    )
    auto_submit_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    captcha_allowed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    fixtures_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    canary_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    user_signoff_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ScoringWeights(Base):
    """Versioned scoring weights. Changing them requires user approval + passing eval_cases."""

    __tablename__ = "scoring_weights"
    __table_args__ = (
        CheckConstraint("version > 0", name="version_positive"),
        CheckConstraint(
            "weights ?& array['domain', 'compensation', 'freshness', 'location', 'portal']",
            name="weights_keys_present",
        ),
        CheckConstraint(
            "is_active = false OR (eval_cases_passed = true AND approved_by IS NOT NULL)",
            name="active_requires_approval_and_eval",
        ),
        Index(
            "uq_scoring_weights_single_active",
            "is_active",
            unique=True,
            postgresql_where=text("is_active = true"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, unique=True)
    weights: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    eval_cases_passed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    approved_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    change_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    rollback_of_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("scoring_weights.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class EvalCase(Base):
    __tablename__ = "eval_cases"
    __table_args__ = (
        CheckConstraint(
            "kind IN ('scoring', 'jd_parse', 'dedup', 'fact_gate', 'keyword_policy', "
            "'mail_classification', 'ats')",
            name="kind_valid",
        ),
        Index("ix_eval_cases_kind", "kind"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    name: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    input: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    expected: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class JobListing(Base):
    __tablename__ = "job_listings"
    __table_args__ = (
        CheckConstraint(f"canonical_url_hash ~ '{SHA256_PATTERN}'", name="canonical_url_hash_hex"),
        CheckConstraint(
            f"company_role_location_hash ~ '{SHA256_PATTERN}'",
            name="company_role_location_hash_hex",
        ),
        CheckConstraint(
            "role_type IN ('internship', 'full_time', 'unknown')", name="role_type_valid"
        ),
        CheckConstraint(
            "pay_type IN ('fixed', 'variable', 'esop', 'undisclosed')", name="pay_type_valid"
        ),
        CheckConstraint(
            "pay_period IS NULL OR pay_period IN ('hour', 'day', 'week', 'month', 'year')",
            name="pay_period_valid",
        ),
        CheckConstraint(
            "pay_confidence IS NULL OR (pay_confidence >= 0 AND pay_confidence <= 1)",
            name="pay_confidence_range",
        ),
        CheckConstraint("pay_min IS NULL OR pay_min >= 0", name="pay_min_non_negative"),
        CheckConstraint("pay_max IS NULL OR pay_max >= 0", name="pay_max_non_negative"),
        CheckConstraint(
            "pay_min IS NULL OR pay_max IS NULL OR pay_min <= pay_max", name="pay_range_ordered"
        ),
        CheckConstraint(
            "status IN ('discovered', 'scored', 'alerted', 'tailoring', 'package_ready', "
            "'applied', 'skipped', 'rejected', 'closed')",
            name="status_valid",
        ),
        Index("ix_job_listings_portal_id", "portal_id"),
        Index("ix_job_listings_status", "status"),
        Index("ix_job_listings_posted_at", "posted_at"),
        Index("ix_job_listings_company", "company"),
        Index("ix_job_listings_external", "portal_id", "external_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    portal_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("portals.id", ondelete="SET NULL"), nullable=True
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    external_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    canonical_url: Mapped[str] = mapped_column(Text, nullable=False)
    canonical_url_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    company: Mapped[str] = mapped_column(Text, nullable=False)
    role_title: Mapped[str] = mapped_column(Text, nullable=False)
    location: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("''"))
    company_role_location_hash: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    role_type: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'unknown'"))
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    posted_at_uncertain: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    jd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    raw_pay_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    pay_min: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    pay_max: Mapped[Decimal | None] = mapped_column(Numeric(14, 2), nullable=True)
    pay_currency: Mapped[str | None] = mapped_column(Text, nullable=True)
    pay_period: Mapped[str | None] = mapped_column(Text, nullable=True)
    pay_type: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'undisclosed'")
    )
    pay_confidence: Mapped[Decimal | None] = mapped_column(Numeric(3, 2), nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'discovered'"))
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class JobScore(Base):
    __tablename__ = "job_scores"
    __table_args__ = (
        UniqueConstraint(
            "job_listing_id", "scoring_weights_id", name="uq_job_scores_listing_weights"
        ),
        CheckConstraint("total >= 0 AND total <= 100", name="total_range"),
        CheckConstraint("domain_score >= 0 AND domain_score <= 100", name="domain_range"),
        CheckConstraint(
            "compensation_score >= 0 AND compensation_score <= 100", name="compensation_range"
        ),
        CheckConstraint("freshness_score >= 0 AND freshness_score <= 100", name="freshness_range"),
        CheckConstraint("location_score >= 0 AND location_score <= 100", name="location_range"),
        CheckConstraint("portal_score >= 0 AND portal_score <= 100", name="portal_range"),
        Index("ix_job_scores_job_listing_id", "job_listing_id"),
        Index("ix_job_scores_total", "total"),
        Index("ix_job_scores_scored_at", "scored_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    job_listing_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("job_listings.id", ondelete="CASCADE"), nullable=False
    )
    scoring_weights_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("scoring_weights.id", ondelete="RESTRICT"), nullable=False
    )
    total: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    domain_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    compensation_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    freshness_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    location_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    portal_score: Mapped[Decimal] = mapped_column(Numeric(5, 2), nullable=False)
    reasons: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    auto_submit_eligible: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    scored_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class ApplicationPackage(Base):
    __tablename__ = "application_packages"
    __table_args__ = (
        CheckConstraint(
            "status IN ('draft', 'revision_pending', 'qa_failed', 'ready', 'staged', "
            "'dead_letter', 'archived')",
            name="status_valid",
        ),
        CheckConstraint(
            f"resume_sha256 IS NULL OR resume_sha256 ~ '{SHA256_PATTERN}'",
            name="resume_sha256_hex",
        ),
        CheckConstraint("revision_count >= 0", name="revision_count_non_negative"),
        Index("ix_application_packages_job_listing_id", "job_listing_id"),
        Index("ix_application_packages_status", "status"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    job_listing_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("job_listings.id", ondelete="CASCADE"), nullable=False
    )
    job_score_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("job_scores.id", ondelete="SET NULL"), nullable=True
    )
    base_resume_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("base_resumes.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'draft'"))
    resume_pdf_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    resume_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    cover_letter: Mapped[str | None] = mapped_column(Text, nullable=True)
    qa_report: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    keyword_report: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    bullet_citations: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB_LIST
    )
    revision_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class Application(Base):
    __tablename__ = "applications"
    __table_args__ = (
        UniqueConstraint("package_id", name="uq_applications_package_id"),
        CheckConstraint("mode IN ('off', 'probation', 'live')", name="mode_valid"),
        CheckConstraint(
            "status IN ('awaiting_approval', 'approved', 'dry_run_submitted', 'submitted', "
            "'failed', 'rejected', 'withdrawn', 'ghosted_14d', 'closed')",
            name="status_valid",
        ),
        # Dry-run receipts must be clearly marked and never look like real submissions.
        CheckConstraint(
            "status <> 'dry_run_submitted' OR (dry_run = true AND receipt_id IS NOT NULL "
            "AND receipt_id LIKE 'DRY-RUN-%')",
            name="dry_run_receipt_marked",
        ),
        CheckConstraint(
            "status <> 'submitted' OR dry_run = false",
            name="submitted_is_not_dry_run",
        ),
        CheckConstraint(
            "dry_run = true OR status <> 'dry_run_submitted'",
            name="dry_run_flag_matches_status",
        ),
        Index("ix_applications_job_listing_id", "job_listing_id"),
        Index("ix_applications_status", "status"),
        Index("ix_applications_portal_id", "portal_id"),
        Index("ix_applications_submitted_at", "submitted_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    job_listing_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("job_listings.id", ondelete="RESTRICT"), nullable=False
    )
    package_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("application_packages.id", ondelete="RESTRICT"), nullable=False
    )
    portal_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("portals.id", ondelete="SET NULL"), nullable=True
    )
    mode: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'off'"))
    dry_run: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'awaiting_approval'")
    )
    adapter: Mapped[str | None] = mapped_column(Text, nullable=True)
    resume_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    receipt_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    confirmation_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class EmailEvent(Base):
    __tablename__ = "email_events"
    __table_args__ = (
        CheckConstraint(
            "classification IN ('offer', 'interview', 'assessment', 'rejection', "
            "'needs_review', 'noise', 'other')",
            name="classification_valid",
        ),
        CheckConstraint(
            "confidence IS NULL OR (confidence >= 0 AND confidence <= 1)",
            name="confidence_range",
        ),
        CheckConstraint(
            "classification <> 'needs_review' OR needs_review = true",
            name="needs_review_consistent",
        ),
        Index("ix_email_events_received_at", "received_at"),
        Index("ix_email_events_classification", "classification"),
        Index("ix_email_events_matched_application_id", "matched_application_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    gmail_message_id: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    thread_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    from_address: Mapped[str] = mapped_column(Text, nullable=False)
    subject: Mapped[str] = mapped_column(Text, nullable=False)
    snippet: Mapped[str | None] = mapped_column(Text, nullable=True)
    classification: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=text("'needs_review'")
    )
    confidence: Mapped[Decimal | None] = mapped_column(Numeric(4, 3), nullable=True)
    matched_application_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("applications.id", ondelete="SET NULL"), nullable=True
    )
    needs_review: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    raw_headers: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class PortalStatusCheck(Base):
    __tablename__ = "portal_status_checks"
    __table_args__ = (
        CheckConstraint(
            "status IN ('ok', 'degraded', 'failed', 'paused', 'captcha_detected', 'login_wall')",
            name="status_valid",
        ),
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="latency_non_negative"),
        Index("ix_portal_status_checks_portal_id", "portal_id"),
        Index("ix_portal_status_checks_checked_at", "checked_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    portal_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("portals.id", ondelete="CASCADE"), nullable=False
    )
    adapter_name: Mapped[str] = mapped_column(Text, nullable=False)
    checked_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    status: Mapped[str] = mapped_column(Text, nullable=False)
    canary_ok: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    zero_yield: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    screenshot_path: Mapped[str | None] = mapped_column(Text, nullable=True)


class TaskQueue(Base):
    """Durable Postgres task queue claimed with SELECT ... FOR UPDATE SKIP LOCKED."""

    __tablename__ = "task_queue"
    __table_args__ = (
        CheckConstraint(
            "agent_name IN ('scout_bulk', 'scout_careers', 'ranker', 'tailor', 'executor', "
            "'tracker', 'watchdog')",
            name="agent_name_valid",
        ),
        CheckConstraint(
            "status IN ('queued', 'leased', 'succeeded', 'failed', 'dead_letter', 'cancelled')",
            name="status_valid",
        ),
        CheckConstraint("priority >= 0", name="priority_non_negative"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        CheckConstraint("max_attempts > 0", name="max_attempts_positive"),
        CheckConstraint(
            "status <> 'leased' OR (lease_expires_at IS NOT NULL AND leased_by IS NOT NULL)",
            name="leased_requires_lease_fields",
        ),
        Index("ix_task_queue_claim", "status", "priority", "available_at"),
        Index("ix_task_queue_agent_name", "agent_name"),
        Index(
            "ix_task_queue_lease_expires_at",
            "lease_expires_at",
            postgresql_where=text("status = 'leased'"),
        ),
        Index(
            "uq_task_queue_active_dedupe_key",
            "dedupe_key",
            unique=True,
            postgresql_where=text("dedupe_key IS NOT NULL AND status IN ('queued', 'leased')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    agent_name: Mapped[str] = mapped_column(Text, nullable=False)
    task_type: Mapped[str] = mapped_column(Text, nullable=False)
    event_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'queued'"))
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    max_attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("3"))
    available_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    leased_by: Mapped[str | None] = mapped_column(Text, nullable=True)
    dedupe_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ScoutCursor(Base):
    """Per-target conditional-fetch cursor (ETag/Last-Modified/status) for scouts."""

    __tablename__ = "scout_cursors"
    __table_args__ = (
        CheckConstraint(
            "platform IN ('greenhouse', 'lever', 'ashby', 'careers')", name="platform_valid"
        ),
        CheckConstraint("consecutive_failures >= 0", name="consecutive_failures_non_negative"),
        Index("ix_scout_cursors_portal_id", "portal_id"),
        Index("ix_scout_cursors_last_checked_at", "last_checked_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    target_key: Mapped[str] = mapped_column(Text, nullable=False, unique=True)
    platform: Mapped[str] = mapped_column(Text, nullable=False)
    portal_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("portals.id", ondelete="SET NULL"), nullable=True
    )
    etag: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_modified: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_http_status: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'dead_letter', 'cancelled')",
            name="status_valid",
        ),
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="latency_non_negative"),
        CheckConstraint("token_cost_usd >= 0", name="token_cost_non_negative"),
        Index("ix_agent_runs_agent_name", "agent_name"),
        Index("ix_agent_runs_started_at", "started_at"),
        Index("ix_agent_runs_task_id", "task_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    agent_name: Mapped[str] = mapped_column(Text, nullable=False)
    task_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("task_queue.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'running'"))
    input: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, server_default=EMPTY_JSONB)
    output: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    token_cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, server_default=text("0")
    )
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentHeartbeat(Base):
    __tablename__ = "agent_heartbeats"
    __table_args__ = (
        CheckConstraint("status IN ('idle', 'running', 'paused', 'error')", name="status_valid"),
    )

    agent_name: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'idle'"))
    last_heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    current_task_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("task_queue.id", ondelete="SET NULL"), nullable=True
    )
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class DeadLetterJob(Base):
    __tablename__ = "dead_letter_jobs"
    __table_args__ = (
        CheckConstraint("status IN ('open', 'resolved', 'discarded')", name="status_valid"),
        CheckConstraint("attempts >= 0", name="attempts_non_negative"),
        Index("ix_dead_letter_jobs_status", "status"),
        Index("ix_dead_letter_jobs_created_at", "created_at"),
        Index("ix_dead_letter_jobs_task_id", "task_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    task_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("task_queue.id", ondelete="SET NULL"), nullable=True
    )
    agent_run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    agent_name: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    error: Mapped[str] = mapped_column(Text, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default=text("'open'"))
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class DailyMetric(Base):
    """Daily metrics keyed by IST business date (documented UTC storage for timestamps)."""

    __tablename__ = "daily_metrics"
    __table_args__ = (
        CheckConstraint("length(btrim(metric_key)) > 0", name="metric_key_not_empty"),
    )

    metric_date: Mapped[date] = mapped_column(Date, primary_key=True)
    metric_key: Mapped[str] = mapped_column(Text, primary_key=True)
    value: Mapped[Decimal] = mapped_column(Numeric(14, 4), nullable=False)
    dimensions: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
    computed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class LlmUsage(Base):
    __tablename__ = "llm_usage"
    __table_args__ = (
        CheckConstraint("tier IN ('cheap', 'strong')", name="tier_valid"),
        CheckConstraint("prompt_tokens >= 0", name="prompt_tokens_non_negative"),
        CheckConstraint("completion_tokens >= 0", name="completion_tokens_non_negative"),
        CheckConstraint("cost_usd >= 0", name="cost_non_negative"),
        CheckConstraint("latency_ms IS NULL OR latency_ms >= 0", name="latency_non_negative"),
        Index("ix_llm_usage_occurred_at", "occurred_at"),
        Index("ix_llm_usage_agent_run_id", "agent_run_id"),
        Index("ix_llm_usage_purpose", "purpose"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    agent_run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("agent_runs.id", ondelete="SET NULL"), nullable=True
    )
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    tier: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str] = mapped_column(Text, nullable=False)
    purpose: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    completion_tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    total_tokens: Mapped[int] = mapped_column(
        Integer, Computed("prompt_tokens + completion_tokens", persisted=True), nullable=False
    )
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, server_default=text("0")
    )
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_id: Mapped[str | None] = mapped_column(Text, nullable=True)


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (
        CheckConstraint(
            "actor_type IN ('user', 'system', 'agent', 'voice')", name="actor_type_valid"
        ),
        Index("ix_audit_log_occurred_at", "occurred_at"),
        Index("ix_audit_log_entity", "entity_type", "entity_id"),
        Index("ix_audit_log_action", "action"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    occurred_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    actor_type: Mapped[str] = mapped_column(Text, nullable=False)
    actor_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    entity_type: Mapped[str] = mapped_column(Text, nullable=False)
    entity_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    before_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    after_state: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    details: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=EMPTY_JSONB
    )
