"""Unit tests for package draft validation gates (no DB, no network)."""

from __future__ import annotations

from app.policy.engine import PolicyEngine
from app.policy.facts import FactEvidence, FactKind, FactStatus
from app.services.tailor_models import DraftBullet, DraftCoverLetter, PackageDraft
from app.services.tailor_validation import ValidationContext, validate_draft
from tests.factories import fact_evidence
from tests.phase2_helpers import StubLlmClient

COMPANY = "Acme Robotics"
ROLE = "Robotics Software Intern"
CONTACTS = (
    "Dinesh Athiyannan",
    "dinesh143code@gmail.com",
    "https://github.com/Dinesh5300",
)


def _facts() -> tuple[dict[str, FactEvidence], list[FactEvidence]]:
    ros = fact_evidence(
        fact_id="1",
        kind=FactKind.PROVEN_SKILL,
        status=FactStatus.VERIFIED,
        evidence_quote=(
            "Developed ROS 2 Nav2 navigation stack for an autonomous robot, 3,000 lines of C++."
        ),
        source_ref="github.com/Dinesh5300/robot-nav",
        name="ROS 2",
        statement="Built ROS 2 navigation nodes for a differential-drive robot.",
    )
    roadmap = fact_evidence(
        fact_id="2",
        kind=FactKind.ROADMAP_SKILL,
        status=FactStatus.VERIFIED,
        evidence_quote="Planned to learn Rust for embedded firmware in progress.",
        source_ref="roadmap/notes.md",
        name="Rust",
        statement="Planning to learn Rust.",
    )
    unverified = fact_evidence(
        fact_id="3",
        kind=FactKind.PROVEN_SKILL,
        status=FactStatus.UNVERIFIED,
        evidence_quote="Wrote Python scripts for data parsing.",
        source_ref="local/notes.txt",
        name="Python",
        statement="Wrote Python scripts.",
    )
    by_id = {"1": ros, "2": roadmap, "3": unverified}
    return by_id, [ros]


def _context(**overrides: object) -> ValidationContext:
    values: dict[str, object] = {
        "company": COMPANY,
        "role_title": ROLE,
        "required_keywords": (),
        "candidate_contact_values": CONTACTS,
    }
    values.update(overrides)
    return ValidationContext(**values)  # type: ignore[arg-type]


def _valid_cover() -> str:
    return (
        f"I am excited to apply for the {ROLE} role at {COMPANY}. "
        "I built the ROS 2 Nav2 navigation stack for an autonomous robot using "
        "3,000 lines of C++."
    )


def _valid_bullet() -> DraftBullet:
    return DraftBullet(
        "Built the ROS 2 Nav2 navigation stack for an autonomous robot using 3,000 lines of C++.",
        ("1",),
    )


def _draft(
    *,
    bullet: DraftBullet | None = None,
    cover_text: str | None = None,
    cover_fact_ids: tuple[str, ...] = ("1",),
) -> PackageDraft:
    return PackageDraft(
        bullets=(bullet or _valid_bullet(),),
        cover_letter=DraftCoverLetter(cover_text or _valid_cover(), cover_fact_ids),
    )


def _validate(
    draft: PackageDraft,
    *,
    context: ValidationContext | None = None,
    verdicts: object = None,
) -> tuple[object, list[str]]:
    by_id, usable = _facts()
    validation = validate_draft(
        draft,
        facts_by_id=by_id,
        usable_facts=usable,
        context=context or _context(),
        policy=PolicyEngine(),
        llm=StubLlmClient(verdicts_spec=verdicts),
    )
    codes = [issue.code for issue in validation.issues]
    return validation, codes


def test_valid_draft_passes_all_checks() -> None:
    validation, codes = _validate(_draft())
    assert codes == []
    assert validation.passed is True
    assert validation.qa_report["checks"]["bullets_grounded"] is True
    assert validation.qa_report["checks"]["cover_letter_grounded"] is True
    assert validation.qa_report["checks"]["entailment_audit_completed"] is True
    assert validation.qa_report["checks"]["keyword_stuffing"] is False
    assert len(validation.bullet_citations) == 1
    assert validation.bullet_citations[0]["allowed"] is True
    assert validation.cover_letter_citation is not None
    assert validation.cover_letter_citation["contact_grounding"]["allowed"] is True


def test_roadmap_fact_as_proven_is_rejected_with_specific_reason() -> None:
    bullet = DraftBullet("Used Rust for embedded firmware.", ("2",))
    validation, codes = _validate(_draft(bullet=bullet))
    assert validation.passed is False
    assert "roadmap_fact_as_proven" in codes
    assert "roadmap_fact_as_proven" in validation.bullet_citations[0]["reasons"]


def test_unverified_and_unknown_and_uncited_facts_are_rejected() -> None:
    _, unverified_codes = _validate(_draft(bullet=DraftBullet("Built Python tools.", ("3",))))
    assert "fact_not_verified" in unverified_codes

    _, unknown_codes = _validate(_draft(bullet=DraftBullet("Built robot tools.", ("999",))))
    assert "unknown_fact" in unknown_codes

    _, uncited_codes = _validate(_draft(bullet=DraftBullet("Built robot tools.", ())))
    assert "no_fact_cited" in uncited_codes


def test_numeric_mismatch_is_rejected() -> None:
    bullet = DraftBullet("Built the ROS 2 Nav2 navigation stack with 9,000 lines of C++.", ("1",))
    validation, codes = _validate(_draft(bullet=bullet))
    assert validation.passed is False
    assert "number_not_in_evidence" in codes
    citation = validation.bullet_citations[0]
    assert "9000" in citation["numbers_missing"]
    assert any("9000" in issue.detail for issue in validation.issues)


def test_entailment_false_or_missing_fails_closed() -> None:
    validation_false, codes_false = _validate(
        _draft(), verdicts={"bullet-0": False, "cover_letter": True}
    )
    assert validation_false.passed is False
    assert "entailment_failed" in codes_false
    assert validation_false.bullet_citations[0]["entailed"] is False

    # Missing bullet verdict defaults to failed; only cover_letter supplied.
    validation_missing, codes_missing = _validate(
        _draft(),
        verdicts=(
            '{"verdicts": [{"id": "cover_letter", "entailed": true, "reason": "supported"}]}'
        ),
    )
    assert validation_missing.passed is False
    assert "entailment_failed" in codes_missing
    assert validation_missing.bullet_citations[0]["entailed"] is False
    assert validation_missing.bullet_citations[0]["entailment_reason"] == (
        "missing entailment verdict"
    )


def test_company_and_role_must_match_posting() -> None:
    cover = (
        "I am excited to apply for this role. I built the ROS 2 Nav2 navigation stack "
        "for an autonomous robot using 3,000 lines of C++."
    )
    validation, codes = _validate(_draft(cover_text=cover))
    assert validation.passed is False
    assert "company_missing" in codes
    assert "role_title_missing" in codes
    assert validation.qa_report["checks"]["company_present"] is False
    assert validation.qa_report["checks"]["role_title_present"] is False


def test_invented_contact_details_are_rejected() -> None:
    cover = _valid_cover() + " Reach me at fake.person@example.com or https://evil.example/apply."
    validation, codes = _validate(_draft(cover_text=cover))
    assert validation.passed is False
    assert "invented_contact" in codes
    assert validation.cover_letter_citation is not None
    assert validation.cover_letter_citation["contact_grounding"]["allowed"] is False


def test_cover_letter_requires_cited_fact() -> None:
    validation, codes = _validate(_draft(cover_fact_ids=()))
    assert validation.passed is False
    assert "no_fact_cited" in [reason for reason in validation.cover_letter_citation["reasons"]]
    assert any(issue.target == "cover_letter" for issue in validation.issues)


def test_keyword_report_splits_matched_missing_and_cannot_claim() -> None:
    context = _context(required_keywords=("ROS 2", "Kubernetes"))
    validation, codes = _validate(_draft(), context=context)
    # Unbacked "Kubernetes" is absent from generated text -> reported, not failed.
    assert codes == []
    report = validation.keyword_report
    assert list(report.matched) == ["ROS 2"]
    assert list(report.missing) == []
    assert list(report.cannot_claim) == ["Kubernetes"]
    assert validation.qa_report["keyword_report"]["matched"] == ["ROS 2"]
    assert validation.qa_report["keyword_report"]["cannot_claim"] == ["Kubernetes"]


def test_unbacked_keyword_claimed_in_text_is_rejected() -> None:
    bullet = DraftBullet(
        "Built the ROS 2 Nav2 navigation stack for an autonomous robot using 3,000 lines "
        "of C++ and Kubernetes.",
        ("1",),
    )
    validation, codes = _validate(
        _draft(bullet=bullet),
        context=_context(required_keywords=("ROS 2", "Kubernetes")),
    )
    assert validation.passed is False
    assert "unbacked_keyword_claimed" in codes
    issue = next(issue for issue in validation.issues if issue.code == "unbacked_keyword_claimed")
    assert "Kubernetes" in issue.detail


def test_keyword_stuffing_is_rejected() -> None:
    bullet = DraftBullet(" ".join(["ROS 2"] * 12) + " robots.", ("1",))
    validation, codes = _validate(
        _draft(bullet=bullet),
        context=_context(required_keywords=("ROS 2",), max_density_pct=1.0),
    )
    assert validation.passed is False
    assert "keyword_stuffing" in codes
    assert validation.keyword_report.stuffing_detected is True


def test_overlong_bullet_is_rejected_by_readability() -> None:
    bullet = DraftBullet("Built " + "very " * 41 + "ROS 2 robots.", ("1",))
    validation, codes = _validate(_draft(bullet=bullet))
    assert validation.passed is False
    assert "bullet_too_long" in codes
    assert validation.readability_report.overlong_bullets == (0,)


def test_missing_bullets_cover_letter_and_malformed_entailment_response() -> None:
    by_id, usable = _facts()
    empty_draft = PackageDraft(
        bullets=(),
        cover_letter=DraftCoverLetter("", ()),
    )
    validation = validate_draft(
        empty_draft,
        facts_by_id=by_id,
        usable_facts=usable,
        context=_context(),
        policy=PolicyEngine(),
        llm=StubLlmClient(verdicts_spec=None),
    )
    codes = [issue.code for issue in validation.issues]
    assert "no_bullets" in codes
    assert "missing_cover_letter" in codes
    assert validation.passed is False

    malformed = validate_draft(
        _draft(),
        facts_by_id=by_id,
        usable_facts=usable,
        context=_context(),
        policy=PolicyEngine(),
        llm=StubLlmClient(verdicts_spec="not valid json"),
    )
    assert malformed.passed is False
    assert "entailment_failed" in [issue.code for issue in malformed.issues]
    assert malformed.qa_report["checks"]["entailment_audit_completed"] is False
