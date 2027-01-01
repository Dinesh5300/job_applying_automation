"""Phase 2 API: Fact Bank, base resumes, package generation, LLM usage status."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse, Response
from job_db.models import ApplicationPackage, BaseResume, VerifiedFact
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import get_session
from app.config import Settings
from app.llm.router import LlmRouter
from app.llm.types import (
    LlmBudgetExceededError,
    LlmError,
    LlmNotConfiguredError,
)
from app.policy.engine import PolicyEngine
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
)
from app.services.package_generator import (
    AutomationPausedError,
    BaseResumeReferenceError,
    JobListingNotFoundError,
    NoUsableFactsError,
    PackageGenerator,
)
from app.services.storage import (
    StorageError,
    StorageNotConfiguredError,
    StorageObjectNotFoundError,
    build_storage,
)

router = APIRouter(prefix="/api/v1")

SessionDep = Annotated[Session, Depends(get_session)]

PACKAGE_STATUSES: frozenset[str] = frozenset(
    {"draft", "revision_pending", "qa_failed", "ready", "staged", "dead_letter", "archived"}
)


class FactCreateRequest(BaseModel):
    kind: FactKind
    name: str = Field(min_length=1, max_length=200)
    statement: str = Field(min_length=1, max_length=2000)
    evidence_quote: str = Field(min_length=1, max_length=4000)
    source_ref: str = Field(min_length=1, max_length=1000)
    code: str | None = Field(default=None, max_length=20)
    valid_from: date | None = None
    valid_until: date | None = None


class BaseResumeCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    file_path: str = Field(min_length=1, max_length=1000)
    version: int = Field(default=1, ge=1)
    is_active: bool = False
    domain_tier: str | None = Field(default=None, max_length=200)
    job_type: str | None = Field(default=None, max_length=40)
    target_roles: list[str] = Field(default_factory=list)
    fact_codes: list[str] = Field(default_factory=list)
    roadmap_fact_codes: list[str] = Field(default_factory=list)


class PackageGenerateRequest(BaseModel):
    job_listing_id: int = Field(ge=1)
    required_keywords: list[str] = Field(default_factory=list)
    job_score_id: int | None = Field(default=None, ge=1)
    base_resume_id: int | None = Field(default=None, ge=1)


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _fact_dict(row: VerifiedFact) -> dict[str, Any]:
    return {
        "id": row.id,
        "code": row.code,
        "kind": row.kind,
        "name": row.name,
        "statement": row.statement,
        "evidence_quote": row.evidence_quote,
        "source_ref": row.source_ref,
        "status": row.status,
        "valid_from": row.valid_from.isoformat() if row.valid_from else None,
        "valid_until": row.valid_until.isoformat() if row.valid_until else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _base_resume_dict(row: BaseResume) -> dict[str, Any]:
    return {
        "id": row.id,
        "name": row.name,
        "version": row.version,
        "file_path": row.file_path,
        "sha256": row.sha256,
        "is_active": row.is_active,
        "domain_tier": row.domain_tier,
        "job_type": row.job_type,
        "target_roles": list(row.target_roles or []),
        "fact_codes": list(row.fact_codes or []),
        "roadmap_fact_codes": list(row.roadmap_fact_codes or []),
        "storage_backend": row.storage_backend,
        "storage_key": row.storage_key,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _package_dict(row: ApplicationPackage) -> dict[str, Any]:
    return {
        "id": row.id,
        "job_listing_id": row.job_listing_id,
        "job_score_id": row.job_score_id,
        "base_resume_id": row.base_resume_id,
        "status": row.status,
        "revision_count": row.revision_count,
        "resume_pdf_path": row.resume_pdf_path,
        "resume_sha256": row.resume_sha256,
        "cover_letter": row.cover_letter,
        "qa_report": row.qa_report,
        "keyword_report": row.keyword_report,
        "bullet_citations": row.bullet_citations,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/facts")
def list_facts(
    session: SessionDep,
    status_filter: Annotated[FactStatus | None, Query(alias="status")] = None,
    kind: FactKind | None = None,
    code: str | None = None,
) -> dict[str, object]:
    service = FactBankService(session)
    rows = service.list_facts(status=status_filter, kind=kind, code=code)
    usable = service.usable_facts()
    counts = {
        "total": len(rows),
        "verified": sum(1 for row in rows if row.status == FactStatus.VERIFIED.value),
        "roadmap": sum(1 for row in rows if row.kind == FactKind.ROADMAP_SKILL.value),
    }
    return {
        "facts": [_fact_dict(row) for row in rows],
        "usable_fact_ids": [str(row.id) for row in usable],
        "counts": counts,
    }


@router.post("/facts", status_code=status.HTTP_201_CREATED)
def create_fact(
    payload: FactCreateRequest,
    session: SessionDep,
) -> dict[str, Any]:
    service = FactBankService(session)
    try:
        row = service.create(
            FactInput(
                kind=payload.kind,
                name=payload.name,
                statement=payload.statement,
                evidence_quote=payload.evidence_quote,
                source_ref=payload.source_ref,
                code=payload.code,
                valid_from=payload.valid_from,
                valid_until=payload.valid_until,
            ),
            actor_type=ActorType.USER,
            status=FactStatus.UNVERIFIED,
        )
    except FactBankError as exc:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from None
    session.commit()
    return _fact_dict(row)


@router.post("/facts/{fact_id}/verify")
def verify_fact(
    fact_id: int,
    session: SessionDep,
) -> dict[str, Any]:
    service = FactBankService(session)
    try:
        row = service.verify(fact_id, actor_type=ActorType.USER)
    except FactNotFoundError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except FactPermissionError as exc:
        session.rollback()
        raise HTTPException(status_code=403, detail=str(exc)) from None
    session.commit()
    return _fact_dict(row)


@router.post("/facts/{fact_id}/reject")
def reject_fact(
    fact_id: int,
    session: SessionDep,
) -> dict[str, Any]:
    service = FactBankService(session)
    try:
        row = service.reject(fact_id, actor_type=ActorType.USER)
    except FactNotFoundError as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except FactPermissionError as exc:
        session.rollback()
        raise HTTPException(status_code=403, detail=str(exc)) from None
    session.commit()
    return _fact_dict(row)


@router.get("/base-resumes")
def list_base_resumes(session: SessionDep) -> dict[str, object]:
    rows = BaseResumeService(session).list()
    return {"base_resumes": [_base_resume_dict(row) for row in rows]}


@router.post("/base-resumes", status_code=status.HTTP_201_CREATED)
def register_base_resume(
    payload: BaseResumeCreateRequest,
    session: SessionDep,
) -> dict[str, Any]:
    service = BaseResumeService(session)
    try:
        row = service.register(
            name=payload.name,
            file_path=payload.file_path,
            version=payload.version,
            is_active=payload.is_active,
            actor_type=ActorType.USER,
            domain_tier=payload.domain_tier,
            job_type=payload.job_type,
            target_roles=payload.target_roles,
            fact_codes=payload.fact_codes,
            roadmap_fact_codes=payload.roadmap_fact_codes,
        )
    except BaseResumeError as exc:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(exc)) from None
    session.commit()
    return _base_resume_dict(row)


@router.get("/base-resumes/{base_resume_id}/download")
def download_base_resume(
    base_resume_id: int,
    request: Request,
    session: SessionDep,
) -> Response:
    service = BaseResumeService(session)
    try:
        row = service.get(base_resume_id)
    except BaseResumeNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if not row.storage_key:
        raise HTTPException(
            status_code=404,
            detail="base resume is not stored in managed object storage",
        )
    settings = _settings(request)
    try:
        storage = build_storage(settings)
        content = storage.get(row.storage_key)
    except StorageNotConfiguredError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except StorageObjectNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except StorageError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from None
    safe_name = "".join(
        char if char.isalnum() or char in ("-", "_", ".") else "_" for char in row.name
    )
    if not safe_name.lower().endswith(".pdf"):
        safe_name = f"{safe_name}_v{row.version}.pdf"
    return Response(
        content=content,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@router.post("/packages/generate")
def generate_package(
    payload: PackageGenerateRequest,
    request: Request,
    session: SessionDep,
) -> dict[str, Any]:
    settings = _settings(request)
    provider = getattr(request.app.state, "llm_provider", None)
    generator = PackageGenerator(session, settings, provider=provider)
    try:
        outcome = generator.generate(
            payload.job_listing_id,
            required_keywords=payload.required_keywords,
            job_score_id=payload.job_score_id,
            base_resume_id=payload.base_resume_id,
        )
    except LlmNotConfiguredError as exc:
        session.rollback()
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except LlmBudgetExceededError as exc:
        session.commit()
        raise HTTPException(
            status_code=429,
            detail=f"LLM budget hard stop: {exc.decision.reason}",
        ) from None
    except AutomationPausedError as exc:
        session.commit()
        raise HTTPException(status_code=423, detail=str(exc)) from None
    except (JobListingNotFoundError, BaseResumeReferenceError) as exc:
        session.rollback()
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except NoUsableFactsError as exc:
        session.rollback()
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except LlmError as exc:
        # Persist qa_failed package state + audit row before surfacing the failure.
        session.commit()
        raise HTTPException(
            status_code=502,
            detail=f"LLM generation failed: {type(exc).__name__}",
        ) from None
    session.commit()
    return _package_dict(outcome.package)


@router.get("/packages")
def list_packages(
    session: SessionDep,
    job_listing_id: Annotated[int | None, Query(ge=1)] = None,
    status_filter: Annotated[str | None, Query(alias="status")] = None,
) -> dict[str, object]:
    if status_filter is not None and status_filter not in PACKAGE_STATUSES:
        raise HTTPException(status_code=400, detail=f"unknown status: {status_filter}")
    stmt = select(ApplicationPackage).order_by(ApplicationPackage.id.desc())
    if job_listing_id is not None:
        stmt = stmt.where(ApplicationPackage.job_listing_id == job_listing_id)
    if status_filter is not None:
        stmt = stmt.where(ApplicationPackage.status == status_filter)
    rows = list(session.scalars(stmt).all())
    return {"packages": [_package_dict(row) for row in rows]}


@router.get("/packages/{package_id}")
def get_package(
    package_id: int,
    session: SessionDep,
) -> dict[str, Any]:
    row = session.get(ApplicationPackage, package_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"package {package_id} not found")
    return _package_dict(row)


@router.get("/packages/{package_id}/resume")
def download_resume(
    package_id: int,
    request: Request,
    session: SessionDep,
) -> FileResponse:
    row = session.get(ApplicationPackage, package_id)
    if row is None or row.status != "ready" or not row.resume_pdf_path:
        raise HTTPException(status_code=404, detail="resume PDF is not ready")
    settings = _settings(request)
    root = settings.package_output_dir.resolve()
    try:
        candidate = Path(row.resume_pdf_path).resolve()
        candidate.relative_to(root)
    except (OSError, ValueError):
        raise HTTPException(status_code=404, detail="resume PDF is not available") from None
    if not candidate.is_file():
        raise HTTPException(status_code=404, detail="resume PDF is not available")
    return FileResponse(
        candidate,
        media_type="application/pdf",
        filename=f"resume_job_{row.job_listing_id}.pdf",
    )


@router.get("/llm/status")
def llm_status(
    request: Request,
    session: SessionDep,
) -> dict[str, object]:
    settings = _settings(request)
    provider = getattr(request.app.state, "llm_provider", None)
    router_instance = LlmRouter(session, settings, provider=provider)
    spent = router_instance.today_spend_usd()
    decision = PolicyEngine(settings.to_safety_config()).evaluate_llm_budget(spent)
    status_payload = settings.llm_public_status()
    status_payload.update(
        {
            "today_spend_usd": str(spent),
            "daily_cap_usd": str(settings.daily_llm_cost_cap_usd),
            "budget_level": decision.level.value,
            "llm_call_allowed": decision.llm_call_allowed,
            "alert_required": decision.alert_required,
        }
    )
    return status_payload
