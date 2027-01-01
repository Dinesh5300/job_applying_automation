"""Audit log helper (append-only trail for fact, package, and safety actions)."""

from __future__ import annotations

from typing import Any

from job_db.models import AuditLog
from sqlalchemy.orm import Session

from app.policy.redaction import redact_pii
from app.policy.types import ActorType


def record_audit(
    session: Session,
    *,
    actor_type: ActorType | str = ActorType.SYSTEM,
    action: str,
    entity_type: str,
    entity_id: str | int | None,
    summary: str,
    actor_id: str | None = None,
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
    details: dict[str, Any] | None = None,
) -> AuditLog:
    actor = ActorType(actor_type)
    if not action.strip():
        raise ValueError("audit action is required")
    if not entity_type.strip():
        raise ValueError("audit entity_type is required")
    entry = AuditLog(
        actor_type=actor.value,
        actor_id=actor_id,
        action=action.strip(),
        entity_type=entity_type.strip(),
        entity_id=None if entity_id is None else str(entity_id),
        summary=redact_pii(summary),
        before_state=before_state,
        after_state=after_state,
        details=details or {},
    )
    session.add(entry)
    session.flush()
    return entry
