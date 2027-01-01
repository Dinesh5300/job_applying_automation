"""Integration tests for Fact Bank and base resume services (live Postgres)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from job_db.models import AuditLog, BaseResume, VerifiedFact
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.policy.engine import PolicyEngine
from app.policy.facts import BulletClaim, FactReasonCode
from app.policy.types import ActorType, FactKind, FactStatus
from app.services.base_resumes import (
    BaseResumeError,
    BaseResumeNotFoundError,
    BaseResumeService,
)
from app.services.fact_bank import (
    FactBankError,
    FactBankService,
    FactInput,
    FactNotFoundError,
    FactPermissionError,
    fact_is_current,
)

pytestmark = pytest.mark.integration


def _fact_input(**overrides: object) -> FactInput:
    values: dict[str, object] = {
        "kind": FactKind.PROVEN_SKILL,
        "name": "ROS 2",
        "statement": "Built ROS 2 navigation nodes.",
        "evidence_quote": "Developed ROS 2 Nav2 navigation stack, 3,000 lines.",
        "source_ref": "github.com/Dinesh5300/robot-nav",
    }
    values.update(overrides)
    return FactInput(**values)  # type: ignore[arg-type]


def test_fact_input_validation_errors() -> None:
    with pytest.raises(FactBankError):
        _fact_input(name="   ")
    with pytest.raises(FactBankError):
        _fact_input(evidence_quote="")
    with pytest.raises(FactBankError):
        _fact_input(source_ref=" ")
    with pytest.raises(FactBankError):
        _fact_input(code="   ")
    with pytest.raises(FactBankError):
        _fact_input(valid_from=datetime(2027, 2, 1).date(), valid_until=datetime(2027, 1, 1).date())
    with pytest.raises(ValueError):
        _fact_input(kind="not_a_kind")


def test_fact_bank_verification_workflow_and_audit_trail(db_session: Session) -> None:
    service = FactBankService(db_session)
    fact = service.create(_fact_input(), actor_type=ActorType.SYSTEM)
    assert fact.id is not None
    assert fact.status == FactStatus.UNVERIFIED.value
    assert fact.kind == FactKind.PROVEN_SKILL.value

    # Unverified facts are never usable and fail the gate with a precise reason.
    assert list(service.usable_facts()) == []
    evidence_map = service.evidence_map()
    assert str(fact.id) in evidence_map
    assert evidence_map[str(fact.id)].status is FactStatus.UNVERIFIED
    gate = PolicyEngine().evaluate_bullet(
        BulletClaim("Built ROS 2 navigation nodes.", (str(fact.id),)),
        evidence_map,
        entailment_passed=True,
    )
    assert gate.allowed is False
    assert FactReasonCode.FACT_NOT_VERIFIED in gate.reasons

    # Systems/agents cannot self-verify or self-reject facts.
    with pytest.raises(FactPermissionError):
        service.verify(fact.id, actor_type=ActorType.SYSTEM)
    with pytest.raises(FactPermissionError):
        service.reject(fact.id, actor_type=ActorType.AGENT)
    with pytest.raises(FactPermissionError):
        service.create(_fact_input(), actor_type=ActorType.SYSTEM, status=FactStatus.VERIFIED)

    # The user can verify; only then is the fact usable.
    verified = service.verify(fact.id, actor_type=ActorType.USER)
    assert verified.status == FactStatus.VERIFIED.value
    assert [row.id for row in service.usable_facts()] == [fact.id]
    gate_after = PolicyEngine().evaluate_bullet(
        BulletClaim("Built ROS 2 navigation nodes.", (str(fact.id),)),
        service.evidence_map(),
        entailment_passed=True,
    )
    assert gate_after.allowed is True

    # Rejecting removes it from usable facts again.
    rejected = service.reject(fact.id, actor_type=ActorType.USER)
    assert rejected.status == FactStatus.REJECTED.value
    assert list(service.usable_facts()) == []

    with pytest.raises(FactNotFoundError):
        service.verify(999_999, actor_type=ActorType.USER)

    actions = [
        entry.action for entry in db_session.scalars(select(AuditLog).order_by(AuditLog.id)).all()
    ]
    assert "fact.created" in actions
    assert "fact.verified" in actions
    assert "fact.rejected" in actions


def test_usable_facts_exclude_roadmap_unverified_expired_and_future(db_session: Session) -> None:
    service = FactBankService(db_session)
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    good = service.create(
        _fact_input(name="Good", statement="Good fact."),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    roadmap = service.create(
        _fact_input(kind=FactKind.ROADMAP_SKILL, name="Rust", statement="Learn Rust."),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    unverified = service.create(
        _fact_input(name="Python", statement="Python scripting."),
        actor_type=ActorType.USER,
    )
    expired = service.create(
        _fact_input(name="Old", statement="Expired fact.", valid_until=yesterday),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    future = service.create(
        _fact_input(name="Future", statement="Future fact.", valid_from=tomorrow),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    windowed = service.create(
        _fact_input(
            name="Windowed",
            statement="Current windowed fact.",
            valid_from=yesterday,
            valid_until=tomorrow,
        ),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )

    usable_ids = {row.id for row in service.usable_facts()}
    assert usable_ids == {good.id, windowed.id}
    assert roadmap.id not in usable_ids
    assert unverified.id not in usable_ids
    assert expired.id not in usable_ids
    assert future.id not in usable_ids

    evidence_map = service.evidence_map()
    # Non-verified/roadmap rows stay in the map for precise gate reasons; out-of-window do not.
    assert str(roadmap.id) in evidence_map
    assert str(unverified.id) in evidence_map
    assert str(expired.id) not in evidence_map
    assert str(future.id) not in evidence_map

    roadmap_gate = PolicyEngine().evaluate_bullet(
        BulletClaim("Used Rust on embedded firmware.", (str(roadmap.id),)),
        evidence_map,
        entailment_passed=True,
    )
    assert FactReasonCode.ROADMAP_FACT_AS_PROVEN in roadmap_gate.reasons

    assert fact_is_current(expired, on_date=today) is False
    assert fact_is_current(windowed, on_date=today) is True
    assert fact_is_current(good, on_date=today) is True

    verified_rows = service.list_facts(status=FactStatus.VERIFIED)
    assert {row.id for row in verified_rows} >= {good.id, roadmap.id, expired.id, future.id}
    roadmap_rows = service.list_facts(kind=FactKind.ROADMAP_SKILL)
    assert [row.id for row in roadmap_rows] == [roadmap.id]


def test_historical_period_facts_remain_usable_after_end_date(db_session: Session) -> None:
    service = FactBankService(db_session)
    today = datetime.now(UTC).date()
    yesterday = today - timedelta(days=1)
    tomorrow = today + timedelta(days=1)

    completed_experience = service.create(
        _fact_input(
            kind=FactKind.EXPERIENCE,
            code="F901",
            name="Director",
            statement="Completed role.",
            valid_from=yesterday - timedelta(days=30),
            valid_until=yesterday,
        ),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    completed_project = service.create(
        _fact_input(
            kind=FactKind.PROJECT,
            code="F902",
            name="Project",
            statement="Completed project.",
            valid_until=yesterday,
        ),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    completed_education = service.create(
        _fact_input(
            kind=FactKind.EDUCATION,
            code="F903",
            name="Degree",
            statement="Completed degree.",
            valid_until=yesterday,
        ),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    completed_certification = service.create(
        _fact_input(
            kind=FactKind.CERTIFICATION,
            code="F904",
            name="Certification",
            statement="Completed certification.",
            valid_until=yesterday,
        ),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    expired_skill = service.create(
        _fact_input(
            code="F905",
            name="Expired skill",
            statement="Expired skill fact.",
            valid_until=yesterday,
        ),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )
    future_historical = service.create(
        _fact_input(
            kind=FactKind.EXPERIENCE,
            code="F906",
            name="Future role",
            statement="Future role.",
            valid_from=tomorrow,
        ),
        actor_type=ActorType.USER,
        status=FactStatus.VERIFIED,
    )

    assert fact_is_current(completed_experience, on_date=today) is True
    assert fact_is_current(completed_project, on_date=today) is True
    assert fact_is_current(completed_education, on_date=today) is True
    assert fact_is_current(completed_certification, on_date=today) is True
    assert fact_is_current(expired_skill, on_date=today) is False
    assert fact_is_current(future_historical, on_date=today) is False

    usable_ids = {row.id for row in service.usable_facts()}
    assert {
        completed_experience.id,
        completed_project.id,
        completed_education.id,
        completed_certification.id,
    } <= usable_ids
    assert expired_skill.id not in usable_ids
    assert future_historical.id not in usable_ids

    evidence_map = service.evidence_map()
    assert str(completed_experience.id) in evidence_map
    assert str(expired_skill.id) not in evidence_map
    assert str(future_historical.id) not in evidence_map

    # Stable seed codes are unique and queryable.
    assert service.get_by_code("F901") is not None
    assert service.get_by_code("F901").id == completed_experience.id  # type: ignore[union-attr]
    assert [row.code for row in service.list_facts(code="F902")] == ["F902"]
    with pytest.raises(FactBankError, match="already exists"):
        service.create(_fact_input(code="F901", name="Duplicate", statement="Duplicate."))


def test_base_resume_registration_checksum_versioning_and_audit(
    db_session: Session, tmp_path: Path
) -> None:
    base_file = tmp_path / "base_resume.pdf"
    content = b"%PDF-1.4\nbase resume fixture\n"
    base_file.write_bytes(content)
    expected_sha = hashlib.sha256(content).hexdigest()

    service = BaseResumeService(db_session)
    first = service.register(name="Base", file_path=base_file, version=1, is_active=True)
    assert first.sha256 == expected_sha
    assert first.is_active is True
    assert Path(first.file_path) == base_file.resolve()

    second = service.register(name="Base", file_path=base_file, version=2, is_active=True)
    db_session.flush()
    db_session.refresh(first)
    assert first.is_active is False
    assert second.is_active is True
    assert service.get_active() is not None
    assert service.get_active().id == second.id  # type: ignore[union-attr]
    assert len(service.list()) == 2

    with pytest.raises(BaseResumeError):
        service.register(name="Base", file_path=base_file, version=1)
    with pytest.raises(BaseResumeError):
        service.register(name="Base", file_path=base_file, version=0)
    with pytest.raises(BaseResumeError):
        service.register(name=" ", file_path=base_file, version=3)
    with pytest.raises(BaseResumeError):
        service.register(name="Missing", file_path=tmp_path / "missing.pdf", version=1)
    with pytest.raises(BaseResumeNotFoundError):
        service.get(999_999)

    audit_actions = [
        entry.action for entry in db_session.scalars(select(AuditLog).order_by(AuditLog.id)).all()
    ]
    assert audit_actions.count("base_resume.registered") == 2
    stored = db_session.scalars(select(BaseResume).order_by(BaseResume.id)).all()
    assert [row.version for row in stored] == [1, 2]
    assert db_session.scalars(select(VerifiedFact)).all() == []


def test_base_resume_content_registration_storage_and_resync(
    db_session: Session, tmp_path: Path
) -> None:
    from app.services.storage import LocalStorage

    storage_a = LocalStorage(tmp_path / "storage_a")
    storage_b = LocalStorage(tmp_path / "storage_b")
    service = BaseResumeService(db_session)
    content = b"%PDF-1.4\nmanaged base resume fixture\n"
    expected_sha = hashlib.sha256(content).hexdigest()
    row = service.register_content(
        name="01_robotics_autonomy_ros2_roadmap",
        content=content,
        storage_key="base_resumes/01/v1/01.pdf",
        storage=storage_a,
        version=1,
        is_active=True,
        domain_tier="#1 Robotics",
        job_type="both",
        target_roles=["Robotics Software Intern"],
        fact_codes=["F001", "F002"],
        roadmap_fact_codes=["F021"],
    )
    assert row.storage_backend == "local"
    assert row.storage_key == "base_resumes/01/v1/01.pdf"
    assert row.file_path == str(storage_a.root / "base_resumes" / "01" / "v1" / "01.pdf")
    assert row.sha256 == expected_sha
    assert row.domain_tier == "#1 Robotics"
    assert row.job_type == "both"
    assert row.target_roles == ["Robotics Software Intern"]
    assert row.fact_codes == ["F001", "F002"]
    assert row.roadmap_fact_codes == ["F021"]
    assert storage_a.get("base_resumes/01/v1/01.pdf") == content

    with pytest.raises(BaseResumeError):
        service.register_content(
            name="empty",
            content=b"",
            storage_key="base_resumes/empty.pdf",
            storage=storage_a,
        )
    with pytest.raises(BaseResumeError):
        service.register_content(
            name="traversal",
            content=content,
            storage_key="../escape.pdf",
            storage=storage_a,
        )
    with pytest.raises(BaseResumeError):
        service.register_content(
            name="01_robotics_autonomy_ros2_roadmap",
            content=content,
            storage_key="base_resumes/duplicate.pdf",
            storage=storage_a,
            version=1,
        )
    with pytest.raises(BaseResumeError):
        service.register_content(
            name="bad_job_type",
            content=content,
            storage_key="base_resumes/bad.pdf",
            storage=storage_a,
            job_type="contract",
        )

    resynced = service.resync_storage(
        row.id,
        content=content,
        storage_key="base_resumes/01/v1/01.pdf",
        storage=storage_b,
    )
    assert resynced.file_path == str(storage_b.root / "base_resumes" / "01" / "v1" / "01.pdf")
    assert storage_b.get("base_resumes/01/v1/01.pdf") == content
    assert resynced.sha256 == expected_sha
    actions = [
        entry.action for entry in db_session.scalars(select(AuditLog).order_by(AuditLog.id)).all()
    ]
    assert actions.count("base_resume.registered") == 1
    assert actions.count("base_resume.resynced") == 1
