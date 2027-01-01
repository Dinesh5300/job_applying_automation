"""Base resume metadata service (versioned metadata, mapping, checksum, storage)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from job_db.models import BaseResume
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.policy.types import ActorType
from app.services.audit import record_audit
from app.services.storage import ObjectStorage, StorageError, normalize_storage_key

VALID_JOB_TYPES: frozenset[str] = frozenset({"internship", "new_grad", "both"})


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


def _clean_name(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BaseResumeError(f"{field_name} is required")
    return value.strip()


def _clean_optional(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise BaseResumeError(f"{field_name} must be a string when provided")
    cleaned = value.strip()
    return cleaned or None


def _clean_string_list(values: Sequence[str], field_name: str) -> list[str]:
    if isinstance(values, (str, bytes)):
        raise BaseResumeError(f"{field_name} must be a sequence of strings")
    cleaned: list[str] = []
    for item in values:
        if not isinstance(item, str) or not item.strip():
            raise BaseResumeError(f"{field_name} entries must be non-blank strings")
        cleaned.append(item.strip())
    return list(dict.fromkeys(cleaned))


@dataclass(frozen=True)
class _CleanResumeMeta:
    name: str
    version: int
    is_active: bool
    job_type: str | None
    target_roles: list[str]
    fact_codes: list[str]
    roadmap_fact_codes: list[str]


def _validate_common(
    *,
    name: str,
    version: int,
    is_active: bool,
    job_type: str | None,
    target_roles: Sequence[str],
    fact_codes: Sequence[str],
    roadmap_fact_codes: Sequence[str],
) -> _CleanResumeMeta:
    clean_name = _clean_name(name, "name")
    if isinstance(version, bool) or not isinstance(version, int) or version <= 0:
        raise BaseResumeError("version must be an integer > 0")
    if not isinstance(is_active, bool):
        raise BaseResumeError("is_active must be a bool")
    clean_job_type = _clean_optional(job_type, "job_type")
    if clean_job_type is not None and clean_job_type not in VALID_JOB_TYPES:
        raise BaseResumeError(f"job_type must be one of {sorted(VALID_JOB_TYPES)}")
    return _CleanResumeMeta(
        name=clean_name,
        version=version,
        is_active=is_active,
        job_type=clean_job_type,
        target_roles=_clean_string_list(target_roles, "target_roles"),
        fact_codes=_clean_string_list(fact_codes, "fact_codes"),
        roadmap_fact_codes=_clean_string_list(roadmap_fact_codes, "roadmap_fact_codes"),
    )


class BaseResumeService:
    """Metadata registry for candidate base resumes."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def _ensure_unique(self, name: str, version: int) -> None:
        existing = self.session.scalars(
            select(BaseResume).where(BaseResume.name == name, BaseResume.version == version)
        ).first()
        if existing is not None:
            raise BaseResumeError(f"base resume '{name}' version {version} already exists")

    def _deactivate_others(self) -> None:
        self.session.execute(
            update(BaseResume).where(BaseResume.is_active.is_(True)).values(is_active=False)
        )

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

    def get_by_name_version(self, name: str, version: int) -> BaseResume | None:
        return self.session.scalars(
            select(BaseResume).where(BaseResume.name == name, BaseResume.version == version)
        ).first()

    def resync_storage(
        self,
        base_resume_id: int,
        *,
        content: bytes,
        storage_key: str,
        storage: ObjectStorage,
        actor_type: ActorType | str = ActorType.USER,
    ) -> BaseResume:
        """Move a registered resume's stored PDF to the active storage backend."""
        if not isinstance(content, (bytes, bytearray)) or not content:
            raise BaseResumeError("resume content must be non-empty bytes")
        try:
            key = normalize_storage_key(storage_key)
        except StorageError as exc:
            raise BaseResumeError(str(exc)) from exc
        row = self.get(base_resume_id)
        stored = storage.put(key, bytes(content), content_type="application/pdf")
        if stored.key != key or stored.backend != storage.backend:
            raise BaseResumeError("storage backend returned an unexpected object location")
        previous_backend = row.storage_backend
        previous_key = row.storage_key
        previous_sha = row.sha256
        row.file_path = stored.uri
        row.sha256 = stored.sha256
        row.storage_backend = stored.backend
        row.storage_key = stored.key
        self.session.flush()
        record_audit(
            self.session,
            actor_type=ActorType(actor_type),
            action="base_resume.resynced",
            entity_type="base_resume",
            entity_id=row.id,
            summary=(
                f"Resynced base resume '{row.name}' v{row.version} to {row.storage_backend} storage"
            ),
            before_state={
                "storage_backend": previous_backend,
                "storage_key": previous_key,
                "sha256": previous_sha,
            },
            after_state={
                "storage_backend": row.storage_backend,
                "storage_key": row.storage_key,
                "sha256": row.sha256,
            },
        )
        return row

    def register(
        self,
        *,
        name: str,
        file_path: str | Path,
        version: int = 1,
        is_active: bool = False,
        actor_type: ActorType | str = ActorType.USER,
        domain_tier: str | None = None,
        job_type: str | None = None,
        target_roles: Sequence[str] = (),
        fact_codes: Sequence[str] = (),
        roadmap_fact_codes: Sequence[str] = (),
    ) -> BaseResume:
        """Register a local base resume file (kept for API/back-compat use)."""
        clean = _validate_common(
            name=name,
            version=version,
            is_active=is_active,
            job_type=job_type,
            target_roles=target_roles,
            fact_codes=fact_codes,
            roadmap_fact_codes=roadmap_fact_codes,
        )
        path = Path(file_path).expanduser()
        if not path.is_file():
            raise BaseResumeError(f"base resume file not found: {path}")
        self._ensure_unique(clean.name, clean.version)
        resolved_path = str(path.resolve())
        sha256 = compute_file_sha256(path)

        if clean.is_active:
            self._deactivate_others()
        row = BaseResume(
            name=clean.name,
            version=clean.version,
            file_path=resolved_path,
            sha256=sha256,
            is_active=clean.is_active,
            domain_tier=_clean_optional(domain_tier, "domain_tier"),
            job_type=clean.job_type,
            target_roles=clean.target_roles,
            fact_codes=clean.fact_codes,
            roadmap_fact_codes=clean.roadmap_fact_codes,
            storage_backend="local",
            storage_key=None,
        )
        self.session.add(row)
        self.session.flush()
        record_audit(
            self.session,
            actor_type=ActorType(actor_type),
            action="base_resume.registered",
            entity_type="base_resume",
            entity_id=row.id,
            summary=(f"Registered base resume '{row.name}' v{row.version} (active={is_active})"),
            after_state={
                "name": row.name,
                "version": row.version,
                "is_active": row.is_active,
                "storage_backend": row.storage_backend,
                "domain_tier": row.domain_tier,
            },
        )
        return row

    def register_content(
        self,
        *,
        name: str,
        content: bytes,
        storage_key: str,
        storage: ObjectStorage,
        version: int = 1,
        is_active: bool = False,
        actor_type: ActorType | str = ActorType.USER,
        domain_tier: str | None = None,
        job_type: str | None = None,
        target_roles: Sequence[str] = (),
        fact_codes: Sequence[str] = (),
        roadmap_fact_codes: Sequence[str] = (),
    ) -> BaseResume:
        """Upload resume bytes to the configured storage backend and register metadata."""
        clean = _validate_common(
            name=name,
            version=version,
            is_active=is_active,
            job_type=job_type,
            target_roles=target_roles,
            fact_codes=fact_codes,
            roadmap_fact_codes=roadmap_fact_codes,
        )
        if not isinstance(content, (bytes, bytearray)) or not content:
            raise BaseResumeError("resume content must be non-empty bytes")
        try:
            key = normalize_storage_key(storage_key)
        except StorageError as exc:
            raise BaseResumeError(str(exc)) from exc
        self._ensure_unique(clean.name, clean.version)
        stored = storage.put(key, bytes(content), content_type="application/pdf")
        if stored.key != key or stored.backend != storage.backend:
            raise BaseResumeError("storage backend returned an unexpected object location")

        if clean.is_active:
            self._deactivate_others()
        row = BaseResume(
            name=clean.name,
            version=clean.version,
            file_path=stored.uri,
            sha256=stored.sha256,
            is_active=clean.is_active,
            domain_tier=_clean_optional(domain_tier, "domain_tier"),
            job_type=clean.job_type,
            target_roles=clean.target_roles,
            fact_codes=clean.fact_codes,
            roadmap_fact_codes=clean.roadmap_fact_codes,
            storage_backend=stored.backend,
            storage_key=stored.key,
        )
        self.session.add(row)
        self.session.flush()
        record_audit(
            self.session,
            actor_type=ActorType(actor_type),
            action="base_resume.registered",
            entity_type="base_resume",
            entity_id=row.id,
            summary=(
                f"Registered base resume '{row.name}' v{row.version} "
                f"in {row.storage_backend} storage (active={is_active})"
            ),
            after_state={
                "name": row.name,
                "version": row.version,
                "is_active": row.is_active,
                "storage_backend": row.storage_backend,
                "storage_key": row.storage_key,
                "domain_tier": row.domain_tier,
                "fact_codes": row.fact_codes,
            },
        )
        return row
