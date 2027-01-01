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
