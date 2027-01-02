"""PostgreSQL schema, constraint, and seed tests (integration: needs live Postgres)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from job_db.models import (
    Application,
    ApplicationPackage,
    AuditLog,
    EmailEvent,
    JobListing,
    JobScore,
    LlmUsage,
    Portal,
    ScoringWeights,
    TaskQueue,
)
from sqlalchemy import inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.factories import (
    make_job_listing,
    make_portal,
    make_portal_policy,
    verified_fact,
)

pytestmark = pytest.mark.integration

EXPECTED_TABLES = {
    "agent_heartbeats",
    "agent_runs",
    "alembic_version",
    "application_packages",
    "applications",
    "audit_log",
    "base_resumes",
    "daily_metrics",
    "dead_letter_jobs",
    "email_events",
    "eval_cases",
    "job_listings",
    "job_scores",
    "llm_usage",
    "portal_policies",
    "portal_status_checks",
    "portals",
    "scoring_weights",
    "scout_cursors",
    "task_queue",
    "verified_facts",
}


def _assert_constraint_violation(session: Session, fn: object) -> None:
    """Run fn inside a savepoint and assert an IntegrityError (leaves outer tx usable)."""
    savepoint = session.begin_nested()
    with pytest.raises(IntegrityError):
        fn()  # type: ignore[operator]
        session.flush()
    savepoint.rollback()


def test_all_expected_tables_exist(db_engine: object) -> None:
    inspector = inspect(db_engine)  # type: ignore[arg-type]
    assert set(inspector.get_table_names()) == EXPECTED_TABLES


def test_expected_foreign_keys_and_check_constraints_exist(db_engine: object) -> None:
    inspector = inspect(db_engine)  # type: ignore[arg-type]
    checks = {
        table: {constraint["name"] for constraint in inspector.get_check_constraints(table)}
        for table in EXPECTED_TABLES
    }
    assert "ck_portal_policies_captcha_never_allowed" in checks["portal_policies"]
    assert "ck_portal_policies_auto_submit_guard" in checks["portal_policies"]
    assert "ck_scoring_weights_active_requires_approval_and_eval" in checks["scoring_weights"]
    assert "ck_applications_dry_run_receipt_marked" in checks["applications"]
    assert "ck_task_queue_leased_requires_lease_fields" in checks["task_queue"]
    assert "ck_email_events_needs_review_consistent" in checks["email_events"]

    fks = {
        table: {fk["referred_table"] for fk in inspector.get_foreign_keys(table)}
        for table in EXPECTED_TABLES
    }
    assert {"portals"} <= fks["portal_policies"]
    assert {"job_listings", "scoring_weights"} <= fks["job_scores"]
    assert {"job_listings", "application_packages"} <= fks["applications"]
    assert {"applications"} <= fks["email_events"]
    assert {"task_queue"} <= fks["agent_runs"]


def test_partial_unique_indexes_exist(db_engine: object) -> None:
    inspector = inspect(db_engine)  # type: ignore[arg-type]
    queue_indexes = {ix["name"] for ix in inspector.get_indexes("task_queue")}
    assert "uq_task_queue_active_dedupe_key" in queue_indexes
    weight_indexes = {ix["name"] for ix in inspector.get_indexes("scoring_weights")}
    assert "uq_scoring_weights_single_active" in weight_indexes


def test_default_scoring_weights_seed(db_session: Session) -> None:
    active = (
        db_session.execute(select(ScoringWeights).where(ScoringWeights.is_active.is_(True)))
        .scalars()
        .all()
    )
    assert len(active) == 1
    row = active[0]
    assert row.version == 1
    assert row.eval_cases_passed is True
    assert row.approved_by
    assert row.weights == {
        "domain": 40,
        "compensation": 25,
        "freshness": 15,
        "location": 15,
        "portal": 5,
    }
    assert sum(int(v) for v in row.weights.values()) == 100


def test_scoring_weights_active_requires_eval_and_approval(db_session: Session) -> None:
    def insert_bad() -> None:
        db_session.add(
            ScoringWeights(
                version=99,
                weights={
                    "domain": 40,
                    "compensation": 25,
                    "freshness": 15,
                    "location": 15,
                    "portal": 5,
                },
                is_active=False,
                eval_cases_passed=False,
                approved_by=None,
            )
        )
        db_session.flush()
        # Now try activating without eval/approval: must violate the check.
        db_session.execute(text("UPDATE scoring_weights SET is_active = true WHERE version = 99"))

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        insert_bad()
    savepoint.rollback()


def test_scoring_weights_requires_all_five_keys(db_session: Session) -> None:
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            ScoringWeights(
                version=98,
                weights={"domain": 100},
                is_active=False,
            )
        )
        db_session.flush()
    savepoint.rollback()


def test_only_one_active_scoring_weights_row(db_session: Session) -> None:
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            ScoringWeights(
                version=97,
                weights={
                    "domain": 40,
                    "compensation": 25,
                    "freshness": 15,
                    "location": 15,
                    "portal": 5,
                },
                is_active=True,
                eval_cases_passed=True,
                approved_by="user",
            )
        )
        db_session.flush()
    savepoint.rollback()


def test_verified_fact_requires_evidence_and_valid_kind(db_session: Session) -> None:
    fact = verified_fact()
    db_session.add(fact)
    db_session.flush()
    assert fact.id > 0

    def blank_evidence() -> None:
        db_session.add(verified_fact(evidence_quote="   "))

    def bad_kind() -> None:
        db_session.add(verified_fact(kind="invented_skill"))

    _assert_constraint_violation(db_session, blank_evidence)
    _assert_constraint_violation(db_session, bad_kind)


def test_portal_policy_never_allows_captcha(db_session: Session) -> None:
    portal = make_portal(db_session, slug="captcha-portal")
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        make_portal_policy(db_session, portal, captcha_allowed=True)
    savepoint.rollback()


def test_portal_policy_auto_submit_guard(db_session: Session) -> None:
    portal = make_portal(db_session, slug="guard-portal")
    for overrides in (
        {"robots_txt_checked": False, "robots_txt_checked_at": None},
        {"login_policy": "human_only"},
        {"user_signoff_at": None},
        {"capability": "gated"},
    ):
        savepoint = db_session.begin_nested()
        with pytest.raises(IntegrityError):
            make_portal_policy(db_session, portal, **overrides)
        savepoint.rollback()


def test_portal_policy_gated_never_auto_submits(db_session: Session) -> None:
    portal = make_portal(db_session, slug="gated-portal", category="gated")
    savepoint = db_session.begin_nested()
    policy = make_portal_policy(
        db_session,
        portal,
        capability="gated",
        auto_submit_allowed=False,
        login_policy="human_only",
    )
    assert policy.id > 0
    savepoint.rollback()

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        # Even with every other guard satisfied, gated + auto_submit fails.
        make_portal_policy(
            db_session,
            portal,
            capability="gated",
            auto_submit_allowed=True,
        )
    savepoint.rollback()


def test_portal_policy_one_per_portal(db_session: Session) -> None:
    portal = make_portal(db_session, slug="dup-policy-portal")
    make_portal_policy(db_session, portal)
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        make_portal_policy(db_session, portal)
    savepoint.rollback()


def test_job_listing_exact_fingerprints_and_pay_checks(db_session: Session) -> None:
    listing = make_job_listing(
        db_session,
        url="https://boards.example.com/acme/1",
        company="Acme",
        title="Robotics Intern",
        location="Bengaluru",
    )
    assert listing.id > 0

    # Duplicate canonical_url_hash is blocked.
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        make_job_listing(
            db_session,
            url="https://boards.example.com/acme/1",
            company="Other",
            title="Other",
            location="Remote",
        )
    savepoint.rollback()

    # Duplicate company_role_location_hash is blocked even with a different URL.
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        make_job_listing(
            db_session,
            url="https://boards.example.com/acme/2",
            company="Acme",
            title="Robotics Intern",
            location="Bengaluru",
        )
    savepoint.rollback()

    # Pay range must be ordered and non-negative.
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            JobListing(
                source="greenhouse",
                canonical_url="https://boards.example.com/acme/3",
                canonical_url_hash="a" * 64,
                company="Acme",
                role_title="Role 3",
                location="Remote",
                company_role_location_hash="b" * 64,
                pay_min=Decimal("50000"),
                pay_max=Decimal("10000"),
            )
        )
        db_session.flush()
    savepoint.rollback()

    # Hash must be 64 hex characters.
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            JobListing(
                source="greenhouse",
                canonical_url="https://boards.example.com/acme/4",
                canonical_url_hash="not-a-hash",
                company="Acme",
                role_title="Role 4",
                location="Remote",
                company_role_location_hash="c" * 64,
            )
        )
        db_session.flush()
    savepoint.rollback()


def test_job_score_bounds_and_reference_to_active_weights(db_session: Session) -> None:
    listing = make_job_listing(
        db_session,
        url="https://boards.example.com/score/1",
        company="ScoreCo",
        title="Firmware Intern",
        location="Remote",
    )
    weights = db_session.execute(
        select(ScoringWeights).where(ScoringWeights.is_active.is_(True))
    ).scalar_one()

    score = JobScore(
        job_listing_id=listing.id,
        scoring_weights_id=weights.id,
        total=Decimal("82.5"),
        domain_score=Decimal("40"),
        compensation_score=Decimal("20"),
        freshness_score=Decimal("10"),
        location_score=Decimal("10"),
        portal_score=Decimal("2.5"),
    )
    db_session.add(score)
    db_session.flush()
    assert score.id > 0

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            JobScore(
                job_listing_id=listing.id,
                scoring_weights_id=weights.id,
                total=Decimal("101"),
                domain_score=Decimal("40"),
                compensation_score=Decimal("20"),
                freshness_score=Decimal("10"),
                location_score=Decimal("10"),
                portal_score=Decimal("2.5"),
            )
        )
        db_session.flush()
    savepoint.rollback()


def _make_package_and_listing(session: Session, *, suffix: str) -> ApplicationPackage:
    listing = make_job_listing(
        session,
        url=f"https://boards.example.com/apps/{suffix}",
        company="ApplyCo",
        title=f"Role {suffix}",
        location="Bengaluru",
    )
    package = ApplicationPackage(job_listing_id=listing.id, status="ready")
    session.add(package)
    session.flush()
    return package


def test_application_dry_run_and_submitted_guards(db_session: Session) -> None:
    package = _make_package_and_listing(db_session, suffix="dry")
    listing_id = package.job_listing_id

    # Valid dry-run receipt.
    db_session.add(
        Application(
            job_listing_id=listing_id,
            package_id=package.id,
            mode="off",
            dry_run=True,
            status="dry_run_submitted",
            receipt_id="DRY-RUN-abc123",
        )
    )
    db_session.flush()

    # dry_run_submitted without DRY-RUN- prefix receipt -> rejected.
    package2 = _make_package_and_listing(db_session, suffix="badreceipt")
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            Application(
                job_listing_id=package2.job_listing_id,
                package_id=package2.id,
                dry_run=True,
                status="dry_run_submitted",
                receipt_id="REAL-abc123",
            )
        )
        db_session.flush()
    savepoint.rollback()

    # Real submitted status cannot be dry_run=true.
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            Application(
                job_listing_id=package2.job_listing_id,
                package_id=package2.id,
                dry_run=True,
                status="submitted",
                receipt_id="REAL-abc123",
            )
        )
        db_session.flush()
    savepoint.rollback()

    # Real submission must have dry_run=false.
    db_session.add(
        Application(
            job_listing_id=package2.job_listing_id,
            package_id=package2.id,
            mode="live",
            dry_run=False,
            status="submitted",
            receipt_id="REAL-abc123",
        )
    )
    db_session.flush()

    # Invalid mode is rejected.
    package3 = _make_package_and_listing(db_session, suffix="badmode")
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            Application(
                job_listing_id=package3.job_listing_id,
                package_id=package3.id,
                mode="yolo",
                dry_run=True,
                status="awaiting_approval",
            )
        )
        db_session.flush()
    savepoint.rollback()


def test_email_needs_review_consistency(db_session: Session) -> None:
    event = EmailEvent(
        gmail_message_id="msg-1",
        received_at=datetime.now(UTC),
        from_address="recruiter@example.com",
        subject="Interview invitation",
        classification="needs_review",
        needs_review=True,
    )
    db_session.add(event)
    db_session.flush()
    assert event.id > 0

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            EmailEvent(
                gmail_message_id="msg-2",
                received_at=datetime.now(UTC),
                from_address="recruiter@example.com",
                subject="Maybe interview",
                classification="needs_review",
                needs_review=False,
            )
        )
        db_session.flush()
    savepoint.rollback()

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            EmailEvent(
                gmail_message_id="msg-3",
                received_at=datetime.now(UTC),
                from_address="recruiter@example.com",
                subject="Confidence too high",
                classification="offer",
                confidence=Decimal("1.5"),
            )
        )
        db_session.flush()
    savepoint.rollback()


def test_llm_usage_total_tokens_is_generated(db_session: Session) -> None:
    row = LlmUsage(
        tier="cheap",
        model="cheap-test-model",
        purpose="jd_parse",
        prompt_tokens=120,
        completion_tokens=30,
        cost_usd=Decimal("0.000123"),
    )
    db_session.add(row)
    db_session.flush()
    db_session.refresh(row)
    assert row.total_tokens == 150

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            LlmUsage(
                tier="ultra",
                model="m",
                purpose="p",
                prompt_tokens=1,
                completion_tokens=1,
            )
        )
        db_session.flush()
    savepoint.rollback()


def test_audit_log_actor_type_check(db_session: Session) -> None:
    db_session.add(
        AuditLog(
            actor_type="user",
            action="safety_mode_changed",
            entity_type="settings",
            summary="auto_submit_mode off -> probation",
            before_state={"auto_submit_mode": "off"},
            after_state={"auto_submit_mode": "probation"},
        )
    )
    db_session.flush()

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            AuditLog(
                actor_type="robot",
                action="x",
                entity_type="y",
                summary="z",
            )
        )
        db_session.flush()
    savepoint.rollback()


def test_task_queue_check_constraints(db_session: Session) -> None:
    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(TaskQueue(agent_name="unknown_agent", task_type="x"))
        db_session.flush()
    savepoint.rollback()

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(
            TaskQueue(agent_name="ranker", task_type="x", status="leased", leased_by="w1")
        )
        db_session.flush()
    savepoint.rollback()

    savepoint = db_session.begin_nested()
    with pytest.raises(IntegrityError):
        db_session.add(TaskQueue(agent_name="ranker", task_type="x", max_attempts=0))
        db_session.flush()
    savepoint.rollback()


def test_portal_enabled_defaults_false(db_session: Session) -> None:
    portal = Portal(
        name="Default Disabled Portal",
        slug="default-disabled",
        category="gated",
        base_url="https://example.com",
        adapter_name="default_disabled",
    )
    db_session.add(portal)
    db_session.flush()
    db_session.refresh(portal)
    assert portal.enabled is False
    assert portal.category == "gated"
