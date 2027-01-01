"""Base resume metadata service (versioned file metadata + SHA-256 checksum)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from pathlib import Path

from job_db.models import BaseResume
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.policy.types import ActorType
from app.services.audit import record_audit


class BaseResumeError(ValueError):
    """Base error for base resume operations."""


class BaseResumeNotFoundError(BaseResumeError):
    """Raised when a requested base resume does not exist."""


def compute_file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


class BaseResumeService:
    """Metadata registry for candidate base resumes."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def register(
        self,
        *,
        name: str,
        file_path: str | Path,
        version: int = 1,
        is_active: bool = False,
        actor_type: ActorType | str = ActorType.USER,
    ) -> BaseResume:
        clean_name = name.strip()
        if not clean_name:
            raise BaseResumeError("name is required")
        if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
            raise BaseResumeError("version must be an integer > 0")
        if not isinstance(is_active, bool):
            raise BaseResumeError("is_active must be a bool")
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise BaseResumeError(f"base resume file not found: {path}")
        existing = self.session.scalars(
            select(BaseResume).where(BaseResume.name == clean_name, BaseResume.version == version)
        ).first()
        if existing is not None:
            raise BaseResumeError(f"base resume '{clean_name}' version {version} already exists")
        resolved_path = str(path.resolve())
        sha256 = compute_file_sha256(path)

        if is_active:
            self.session.execute(
                update(BaseResume).where(BaseResume.is_active.is_(True)).values(is_active=False)
            )
        row = BaseResume(
            name=clean_name,
            version=version,
            file_path=resolved_path,
            sha256=sha256,
            is_active=is_active,
        )
        self.session.add(row)
        self.session.flush()
        record_audit(
            self.session,
            actor_type=ActorType(actor_type),
            action="base_resume.registered",
            entity_type="base_resume",
            entity_id=row.id,
            summary=f"Registered base resume '{clean_name}' v{version} (active={is_active})",
            after_state={"name": clean_name, "version": version, "is_active": is_active},
        )
        return row

    def get(self, base_resume_id: int) -> BaseResume:
        row = self.session.get(BaseResume, base_resume_id)
        if row is None:
            raise BaseResumeNotFoundError(f"base resume {base_resume_id} not found")
        return row

    def list(self) -> Sequence[BaseResume]:
        return list(self.session.scalars(select(BaseResume).order_by(BaseResume.id)).all())

    def get_active(self) -> BaseResume | None:
        return self.session.scalars(
            select(BaseResume)
            .where(BaseResume.is_active.is_(True))
            .order_by(BaseResume.id.desc())
            .limit(1)
        ).first()
