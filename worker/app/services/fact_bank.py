"""Fact Bank service: evidence-backed candidate facts with human verification.

Only ``verified`` facts with a non-empty evidence quote and source may be used
in generated packages. Roadmap/in-progress facts are stored separately and are
never offered as proven material. Only a human (actor ``user``) may mark a fact
verified or rejected; every state change writes an ``audit_log`` entry.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime

from job_db.models import VerifiedFact
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.policy.facts import FactEvidence
from app.policy.types import ActorType, FactKind, FactStatus
from app.services.audit import record_audit


class FactBankError(ValueError):
    """Base error for fact bank operations."""


class FactNotFoundError(FactBankError):
    """Raised when a requested fact id does not exist."""


class FactPermissionError(FactBankError):
    """Raised when a non-user actor attempts a human-only fact action."""


@dataclass(frozen=True)
class FactInput:
    kind: FactKind | str
    name: str
    statement: str
    evidence_quote: str
    source_ref: str
    code: str | None = None
    valid_from: date | None = None
    valid_until: date | None = None

    def __post_init__(self) -> None:
        kind = FactKind(self.kind)
        object.__setattr__(self, "kind", kind)
        for field_name in ("name", "statement", "evidence_quote", "source_ref"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise FactBankError(f"{field_name} is required and cannot be blank")
            object.__setattr__(self, field_name, value.strip())
        if self.code is not None:
            if not isinstance(self.code, str) or not self.code.strip():
                raise FactBankError("code must be non-blank when provided")
            object.__setattr__(self, "code", self.code.strip())
        if (
            self.valid_from is not None
            and self.valid_until is not None
            and self.valid_until < self.valid_from
        ):
            raise FactBankError("valid_until must be on or after valid_from")


# Completed roles/projects/degrees/certifications remain true after their end
# date: valid_from/valid_until describe the historical period. Skill claims keep
# expiry semantics (an expired skill fact fails closed).
_PERIOD_BASED_FACT_KINDS: frozenset[str] = frozenset(
    {
        FactKind.PROJECT.value,
        FactKind.EXPERIENCE.value,
        FactKind.EDUCATION.value,
        FactKind.CERTIFICATION.value,
    }
)


def fact_is_current(row: VerifiedFact, *, on_date: date | None = None) -> bool:
    """True when the fact is usable on ``on_date``.

    A future ``valid_from`` always excludes. A past ``valid_until`` excludes
    ``proven_skill``/``roadmap_skill`` rows but not historical experience,
    project, education, or certification facts.
    """
    today = on_date or datetime.now(UTC).date()
    if row.valid_from is not None and row.valid_from > today:
        return False
    if row.valid_until is not None and row.valid_until < today:
        return row.kind in _PERIOD_BASED_FACT_KINDS
    return True


def row_to_fact_evidence(row: VerifiedFact) -> FactEvidence:
    return FactEvidence(
        fact_id=str(row.id),
        kind=FactKind(row.kind),
        status=FactStatus(row.status),
        evidence_quote=row.evidence_quote,
        source_ref=row.source_ref,
        name=row.name,
        statement=row.statement,
    )


class FactBankService:
    """Service wrapper around the ``verified_facts`` table."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def create(
        self,
        fact: FactInput,
        *,
        actor_type: ActorType | str = ActorType.SYSTEM,
        status: FactStatus | str = FactStatus.UNVERIFIED,
    ) -> VerifiedFact:
        actor = ActorType(actor_type)
        desired = FactStatus(status)
        if desired is FactStatus.VERIFIED and actor is not ActorType.USER:
            raise FactPermissionError("only the user can create a verified fact")
        if desired is FactStatus.REJECTED and actor is not ActorType.USER:
            raise FactPermissionError("only the user can reject a fact")

        if fact.code is not None and self.get_by_code(fact.code) is not None:
            raise FactBankError(f"fact code {fact.code} already exists")

        row = VerifiedFact(
            code=fact.code,
            kind=FactKind(fact.kind).value,
            name=fact.name,
            statement=fact.statement,
            evidence_quote=fact.evidence_quote,
            source_ref=fact.source_ref,
            status=desired.value,
            valid_from=fact.valid_from,
            valid_until=fact.valid_until,
        )
        self.session.add(row)
        self.session.flush()
        record_audit(
            self.session,
            actor_type=actor,
            action="fact.created",
            entity_type="verified_fact",
            entity_id=row.id,
            summary=f"Created {row.kind} fact '{row.name}' as {row.status}",
            after_state={"status": row.status, "kind": row.kind, "code": row.code},
        )
        return row

    def _get_or_raise(self, fact_id: int) -> VerifiedFact:
        row = self.session.get(VerifiedFact, fact_id)
        if row is None:
            raise FactNotFoundError(f"fact {fact_id} not found")
        return row

    def get_by_code(self, code: str) -> VerifiedFact | None:
        cleaned = code.strip()
        if not cleaned:
            return None
        return self.session.scalars(
            select(VerifiedFact).where(VerifiedFact.code == cleaned)
        ).first()

    def verify(self, fact_id: int, *, actor_type: ActorType | str = ActorType.USER) -> VerifiedFact:
        actor = ActorType(actor_type)
        if actor is not ActorType.USER:
            raise FactPermissionError("only the user can mark a fact verified")
        row = self._get_or_raise(fact_id)
        if row.status == FactStatus.VERIFIED.value:
            return row
        before = row.status
        row.status = FactStatus.VERIFIED.value
        self.session.flush()
        record_audit(
            self.session,
            actor_type=actor,
            action="fact.verified",
            entity_type="verified_fact",
            entity_id=row.id,
            summary=f"Fact '{row.name}' marked verified",
            before_state={"status": before},
            after_state={"status": row.status},
        )
        return row

    def reject(self, fact_id: int, *, actor_type: ActorType | str = ActorType.USER) -> VerifiedFact:
        actor = ActorType(actor_type)
        if actor is not ActorType.USER:
            raise FactPermissionError("only the user can reject a fact")
        row = self._get_or_raise(fact_id)
        if row.status == FactStatus.REJECTED.value:
            return row
        before = row.status
        row.status = FactStatus.REJECTED.value
        self.session.flush()
        record_audit(
            self.session,
            actor_type=actor,
            action="fact.rejected",
            entity_type="verified_fact",
            entity_id=row.id,
            summary=f"Fact '{row.name}' rejected",
            before_state={"status": before},
            after_state={"status": row.status},
        )
        return row

    def get(self, fact_id: int) -> VerifiedFact:
        return self._get_or_raise(fact_id)

    def list_facts(
        self,
        *,
        status: FactStatus | str | None = None,
        kind: FactKind | str | None = None,
        code: str | None = None,
    ) -> Sequence[VerifiedFact]:
        stmt = select(VerifiedFact).order_by(VerifiedFact.id)
        if status is not None:
            stmt = stmt.where(VerifiedFact.status == FactStatus(status).value)
        if kind is not None:
            stmt = stmt.where(VerifiedFact.kind == FactKind(kind).value)
        if code is not None:
            stmt = stmt.where(VerifiedFact.code == code.strip())
        return list(self.session.scalars(stmt).all())

    def usable_facts(self, *, on_date: date | None = None) -> list[VerifiedFact]:
        """Verified, non-roadmap, in-window facts that may back generated bullets."""
        rows = self.session.scalars(
            select(VerifiedFact)
            .where(
                VerifiedFact.status == FactStatus.VERIFIED.value,
                VerifiedFact.kind != FactKind.ROADMAP_SKILL.value,
            )
            .order_by(VerifiedFact.id)
        ).all()
        return [
            row
            for row in rows
            if row.evidence_quote.strip()
            and row.source_ref.strip()
            and fact_is_current(row, on_date=on_date)
        ]

    def evidence_map(self) -> dict[str, FactEvidence]:
        """All in-window facts keyed by id, including unverified/rejected/roadmap.

        The evidence map includes non-verified rows so the fact gate can report
        precise refusal reasons (unknown vs unverified vs roadmap) instead of
        silently treating them as unknown. Out-of-window facts are excluded so
        expired facts fail closed.
        """
        rows = self.session.scalars(select(VerifiedFact).order_by(VerifiedFact.id)).all()
        return {str(row.id): row_to_fact_evidence(row) for row in rows if fact_is_current(row)}
