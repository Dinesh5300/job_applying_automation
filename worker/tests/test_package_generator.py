"""Integration tests for the Phase 2 package generator (live Postgres, fake LLM)."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from job_db.models import (
    ApplicationPackage,
    AuditLog,
    DeadLetterJob,
    LlmUsage,
    VerifiedFact,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.llm.types import (
    LlmBudgetExceededError,
    LlmNotConfiguredError,
    LlmProviderError,
)
from app.services.base_resumes import BaseResumeService
from app.services.package_generator import (
    AutomationPausedError,
    NoUsableFactsError,
    PackageGenerator,
)
from tests.factories import make_job_listing, verified_fact
from tests.phase2_helpers import (
    FakeProvider,
    build_draft_payload,
    seed_facts,
    valid_cover_text,
    valid_draft_payload,
)

pytestmark = pytest.mark.integration

SECRET_KEY = "AIzaFAKE_SECRET_KEY_FOR_TESTS_123456"
OVERFLOW_BULLET = "Built robot code and tested the motor drive."


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "package_storage_dir": str(tmp_path),
        "gemini_api_key": SECRET_KEY,
    }
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _make_job(session: Session) -> object:
    job = make_job_listing(
        session,
        url="https://boards.greenhouse.io/acme/jobs/1",
        company="Acme Robotics",
        title="Robotics Software Intern",
        location="Bengaluru",
    )
    job.jd_text = "We need a robotics intern with ROS 2 and embedded C experience."
    session.flush()
    return job


def _audit_actions(session: Session) -> list[str]:
    return [entry.action for entry in session.scalars(select(AuditLog).order_by(AuditLog.id)).all()]


def test_generate_package_success_grounded_pdf_and_usage_logs(
    db_session: Session, tmp_path: Path
) -> None:
    facts = seed_facts(db_session)
    job = _make_job(db_session)
    base_file = tmp_path / "base_resume.pdf"
    base_file.write_bytes(b"%PDF-1.4\nbase\n")
    base = BaseResumeService(db_session).register(
        name="Base", file_path=base_file, version=1, is_active=True
    )
    provider = FakeProvider(draft_responses=[valid_draft_payload(facts)])
    settings = _settings(tmp_path)

    outcome = PackageGenerator(db_session, settings, provider=provider).generate(
        job.id,  # type: ignore[attr-defined]
        required_keywords=["ROS 2", "FreeRTOS", "Kubernetes"],
    )
    package = outcome.package

    assert outcome.ready is True
    assert outcome.attempts == 1
    assert package.status == "ready"
    assert package.revision_count == 0
    assert package.base_resume_id == base.id
    assert package.cover_letter is not None
    assert "Acme Robotics" in package.cover_letter
    assert "Robotics Software Intern" in package.cover_letter

    pdf_path = Path(str(package.resume_pdf_path))
    assert pdf_path.is_file()
    assert pdf_path.parent == settings.package_output_dir
    assert pdf_path.read_bytes().startswith(b"%PDF")
    assert package.resume_sha256 == hashlib.sha256(pdf_path.read_bytes()).hexdigest()

    assert len(package.bullet_citations) == 2
    assert all(item["allowed"] is True for item in package.bullet_citations)
    assert all(item["fact_ids"] for item in package.bullet_citations)
    assert all(item["entailed"] is True for item in package.bullet_citations)

    assert package.qa_report["passed"] is True
    checks = package.qa_report["checks"]
    assert checks["bullets_grounded"] is True
    assert checks["cover_letter_grounded"] is True
    assert checks["company_present"] is True
    assert checks["role_title_present"] is True
    assert checks["contact_grounding_allowed"] is True
    assert checks["readability_allowed"] is True
    assert checks["keyword_stuffing"] is False
    assert checks["unbacked_keywords_claimed"] == []
    assert checks["ats_pdf"] is True
    assert package.qa_report["attempts"] == 1
    assert package.qa_report["revision_count"] == 0
    assert len(package.qa_report["issue_history"]) == 1

    keyword_report = package.keyword_report
    assert keyword_report["matched"] == ["ROS 2"]
    assert keyword_report["missing"] == ["FreeRTOS"]
    assert keyword_report["cannot_claim"] == ["Kubernetes"]
    assert keyword_report["allowed"] is False  # reported, not claimed

    assert job.status == "package_ready"  # type: ignore[attr-defined]

    # Every model call goes through the router, strong tier, and logs llm_usage.
    usages = list(db_session.scalars(select(LlmUsage).order_by(LlmUsage.id)).all())
    assert [row.purpose for row in usages] == ["tailor_draft", "entailment_audit"]
    assert all(row.tier == "strong" and row.model == "gemini-2.5-pro" for row in usages)
    assert all(row.cost_usd > 0 for row in usages)

    # Prompt contains only usable verified facts; roadmap/unverified facts and secrets excluded.
    draft_prompt = provider.calls[0].prompt
    assert "Developed ROS 2 Nav2 navigation stack" in draft_prompt
    assert "Fact/roadmap" not in draft_prompt
    assert "Planned to learn Rust" not in draft_prompt
    assert "Unverified Python scripting" not in draft_prompt
    assert SECRET_KEY not in draft_prompt
    assert SECRET_KEY not in provider.calls[0].system
    assert provider.calls[0].response_schema is not None
    assert "bullets" in provider.calls[0].response_schema["properties"]
    assert SECRET_KEY not in (package.cover_letter or "")

    actions = _audit_actions(db_session)
    assert "package.draft_created" in actions
    assert "package.ready" in actions

    # Safe defaults untouched by package generation.
    safety = settings.to_safety_config()
    assert safety.dry_run is True
    assert safety.auto_submit_mode.value == "off"
    assert safety.voice_enabled is False
    assert safety.automation_paused is False


def test_generate_package_revision_fixes_numeric_mismatch(
    db_session: Session, tmp_path: Path
) -> None:
    facts = seed_facts(db_session)
    job = _make_job(db_session)
    ros_id = str(facts["ros"].id)
    fw_id = str(facts["fw"].id)
    bad_draft = build_draft_payload(
        [
            (
                "Built the ROS 2 Nav2 navigation stack for an autonomous robot using "
                "9,000 lines of C++.",
                [ros_id],
            )
        ],
        valid_cover_text(),
        [ros_id, fw_id],
    )
    good_draft = valid_draft_payload(facts)
    provider = FakeProvider(draft_responses=[bad_draft, good_draft])
    outcome = PackageGenerator(db_session, _settings(tmp_path), provider=provider).generate(job.id)  # type: ignore[attr-defined]

    assert outcome.ready is True
    assert outcome.attempts == 2
    assert outcome.package.status == "ready"
    assert outcome.package.revision_count == 1
    assert len(provider.calls) == 4
    revision_prompt = provider.calls[2].prompt
    assert "number_not_in_evidence" in revision_prompt
    assert "9000" in revision_prompt
    assert "previous output" in revision_prompt.lower()

    qa_report = outcome.package.qa_report
    assert qa_report["passed"] is True
    assert qa_report["attempts"] == 2
    assert len(qa_report["issue_history"]) == 2
    first_issues = qa_report["issue_history"][0]["issues"]
    assert any(issue["code"] == "number_not_in_evidence" for issue in first_issues)
    assert qa_report["issue_history"][1]["issues"] == []

    usages = list(db_session.scalars(select(LlmUsage).order_by(LlmUsage.id)).all())
    assert [row.purpose for row in usages] == [
        "tailor_draft",
        "entailment_audit",
        "tailor_revision",
        "entailment_audit",
    ]
    actions = _audit_actions(db_session)
    assert "package.revision_requested" in actions
    assert "package.ready" in actions
    assert job.status == "package_ready"  # type: ignore[attr-defined]


def test_generate_package_revision_fixes_entailment_failure(
    db_session: Session, tmp_path: Path
) -> None:
    facts = seed_facts(db_session)
    job = _make_job(db_session)
    good_draft = valid_draft_payload(facts)
    provider = FakeProvider(
        draft_responses=[good_draft, good_draft],
        entailment_responses=[{"bullet-0": False, "cover_letter": True}, None],
    )
    outcome = PackageGenerator(db_session, _settings(tmp_path), provider=provider).generate(job.id)  # type: ignore[attr-defined]
    assert outcome.ready is True
    assert outcome.package.revision_count == 1
    first_issues = outcome.package.qa_report["issue_history"][0]["issues"]
    assert any(issue["code"] == "entailment_failed" for issue in first_issues)
    assert "entailment_failed" in provider.calls[2].prompt
    assert outcome.package.bullet_citations[0]["entailed"] is True


def test_generate_package_revision_fixes_malformed_json(
    db_session: Session, tmp_path: Path
) -> None:
    facts = seed_facts(db_session)
    job = _make_job(db_session)
    provider = FakeProvider(draft_responses=["{not valid json", valid_draft_payload(facts)])
    outcome = PackageGenerator(db_session, _settings(tmp_path), provider=provider).generate(job.id)  # type: ignore[attr-defined]
    assert outcome.ready is True
    assert outcome.attempts == 2
    assert outcome.package.revision_count == 1
    first_issues = outcome.package.qa_report["issue_history"][0]["issues"]
    assert first_issues[0]["code"] == "draft_format_invalid"
    assert "draft_format_invalid" in provider.calls[1].prompt
    usages = list(db_session.scalars(select(LlmUsage).order_by(LlmUsage.id)).all())
    assert [row.purpose for row in usages] == [
        "tailor_draft",
        "tailor_revision",
        "entailment_audit",
    ]


def test_generate_package_dead_letters_after_one_failed_revision(
    db_session: Session, tmp_path: Path
) -> None:
    facts = seed_facts(db_session)
    job = _make_job(db_session)
    ros_id = str(facts["ros"].id)
    fw_id = str(facts["fw"].id)
    bad_draft = build_draft_payload(
        [("Used Rust for embedded firmware.", [str(facts["roadmap"].id)])],
        valid_cover_text(),
        [ros_id, fw_id],
    )
    provider = FakeProvider(draft_responses=[bad_draft, bad_draft])
    outcome = PackageGenerator(db_session, _settings(tmp_path), provider=provider).generate(job.id)  # type: ignore[attr-defined]
    package = outcome.package

    assert outcome.ready is False
    assert outcome.attempts == 2
    assert package.status == "dead_letter"
    assert package.revision_count == 1
    assert package.resume_pdf_path is None
    assert package.resume_sha256 is None
    assert package.qa_report["passed"] is False
    assert len(package.qa_report["issue_history"]) == 2
    for entry in package.qa_report["issue_history"]:
        assert any(issue["code"] == "roadmap_fact_as_proven" for issue in entry["issues"])
    assert package.bullet_citations[0]["allowed"] is False
    assert "roadmap_fact_as_proven" in package.bullet_citations[0]["reasons"]
    assert list(tmp_path.glob("*.pdf")) == []
    assert job.status == "tailoring"  # type: ignore[attr-defined]

    dead_letters = list(db_session.scalars(select(DeadLetterJob)).all())
    assert len(dead_letters) == 1
    dead = dead_letters[0]
    assert dead.agent_name == "tailor"
    assert dead.status == "open"
    assert dead.attempts == 2
    assert dead.payload["package_id"] == package.id
    assert dead.payload["job_listing_id"] == job.id  # type: ignore[attr-defined]
    assert "roadmap_fact_as_proven" in dead.error
    assert "package.dead_lettered" in _audit_actions(db_session)


def test_generate_package_dead_letters_when_pdf_ats_check_fails(
    db_session: Session, tmp_path: Path
) -> None:
    facts = seed_facts(db_session)
    job = _make_job(db_session)
    ros_id = str(facts["ros"].id)
    fw_id = str(facts["fw"].id)
    overflowing = build_draft_payload(
        [(OVERFLOW_BULLET, [ros_id]) for _ in range(90)],
        valid_cover_text(),
        [ros_id, fw_id],
    )
    provider = FakeProvider(draft_responses=[overflowing, overflowing])
    outcome = PackageGenerator(db_session, _settings(tmp_path), provider=provider).generate(job.id)  # type: ignore[attr-defined]
    package = outcome.package

    assert outcome.ready is False
    assert package.status == "dead_letter"
    assert package.resume_pdf_path is None
    assert package.qa_report["ats"]["page_count"] > 1
    for entry in package.qa_report["issue_history"]:
        assert any(issue["code"] == "ats_check_failed" for issue in entry["issues"])
    assert "ats_check_failed" in provider.calls[2].prompt
    assert list(tmp_path.glob("*.pdf")) == []
    assert len(list(db_session.scalars(select(DeadLetterJob)).all())) == 1
    assert len(list(db_session.scalars(select(LlmUsage)).all())) == 4


def test_automation_paused_refuses_generation_and_audits(
    db_session: Session, tmp_path: Path
) -> None:
    provider = FakeProvider(draft_responses=[])
    generator = PackageGenerator(
        db_session, _settings(tmp_path, automation_paused=True), provider=provider
    )
    with pytest.raises(AutomationPausedError):
        generator.generate(12345)
    assert provider.calls == []
    assert list(db_session.scalars(select(ApplicationPackage)).all()) == []
    assert "automation.paused_refusal" in _audit_actions(db_session)


def test_no_usable_facts_and_missing_job_raise_without_llm_calls(
    db_session: Session, tmp_path: Path
) -> None:
    job = _make_job(db_session)
    provider = FakeProvider(draft_responses=[])
    generator = PackageGenerator(db_session, _settings(tmp_path), provider=provider)

    with pytest.raises(NoUsableFactsError):
        generator.generate(job.id)  # type: ignore[attr-defined]
    assert provider.calls == []
    assert list(db_session.scalars(select(ApplicationPackage)).all()) == []

    # Only roadmap/unverified facts exist -> still no usable facts.
    db_session.add_all(
        [
            verified_fact(
                kind="roadmap_skill",
                name="Rust",
                statement="Planning to learn Rust.",
                evidence_quote="Planned to learn Rust.",
                source_ref="roadmap/notes.md",
                status="verified",
            ),
            verified_fact(
                name="Python",
                statement="Python scripting.",
                evidence_quote="Wrote Python scripts.",
                source_ref="notes.txt",
                status="unverified",
            ),
        ]
    )
    db_session.flush()
    with pytest.raises(NoUsableFactsError):
        generator.generate(job.id)  # type: ignore[attr-defined]
    assert provider.calls == []

    seed_facts(db_session)
    from app.services.package_generator import JobListingNotFoundError

    with pytest.raises(JobListingNotFoundError):
        generator.generate(999_999)


def test_unconfigured_llm_and_zero_budget_fail_before_package_creation(
    db_session: Session, tmp_path: Path
) -> None:
    seed_facts(db_session)
    job = _make_job(db_session)

    unconfigured = PackageGenerator(db_session, _settings(tmp_path, gemini_api_key=""))
    with pytest.raises(LlmNotConfiguredError):
        unconfigured.generate(job.id)  # type: ignore[attr-defined]

    provider = FakeProvider(draft_responses=[])
    zero_budget = PackageGenerator(
        db_session,
        _settings(tmp_path, daily_llm_cost_cap_usd="0"),
        provider=provider,
    )
    with pytest.raises(LlmBudgetExceededError):
        zero_budget.generate(job.id)  # type: ignore[attr-defined]
    assert provider.calls == []
    assert list(db_session.scalars(select(ApplicationPackage)).all()) == []
    assert list(db_session.scalars(select(LlmUsage)).all()) == []


def test_budget_stop_mid_generation_marks_package_qa_failed(
    db_session: Session, tmp_path: Path
) -> None:
    facts = seed_facts(db_session)
    job = _make_job(db_session)
    provider = FakeProvider(draft_responses=[valid_draft_payload(facts)])
    generator = PackageGenerator(
        db_session,
        _settings(tmp_path, daily_llm_cost_cap_usd="0.001"),
        provider=provider,
    )
    with pytest.raises(LlmBudgetExceededError):
        generator.generate(job.id)  # type: ignore[attr-defined]

    packages = list(db_session.scalars(select(ApplicationPackage)).all())
    assert len(packages) == 1
    package = packages[0]
    assert package.status == "qa_failed"
    assert package.qa_report["passed"] is False
    assert package.qa_report["issues"][0]["code"] == "llm_budget_exceeded"
    usages = list(db_session.scalars(select(LlmUsage)).all())
    assert [row.purpose for row in usages] == ["tailor_draft"]
    assert "package.qa_failed" in _audit_actions(db_session)
    assert job.status != "package_ready"  # type: ignore[attr-defined]


def test_provider_error_marks_package_qa_failed_and_reraises(
    db_session: Session, tmp_path: Path
) -> None:
    seed_facts(db_session)
    job = _make_job(db_session)
    provider = FakeProvider(draft_responses=[LlmProviderError("Gemini API network error")])
    generator = PackageGenerator(db_session, _settings(tmp_path), provider=provider)
    with pytest.raises(LlmProviderError):
        generator.generate(job.id)  # type: ignore[attr-defined]

    package = db_session.scalars(select(ApplicationPackage)).one()
    assert package.status == "qa_failed"
    assert package.qa_report["passed"] is False
    assert package.qa_report["issues"][0]["code"] == "llm_error"
    assert list(db_session.scalars(select(LlmUsage)).all()) == []
    assert "package.qa_failed" in _audit_actions(db_session)
    assert db_session.scalars(select(VerifiedFact)).all()
