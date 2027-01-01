"""Package generator: evidence-grounded tailored resume + cover letter.

Flow per job listing:
  1. load verified, non-roadmap, in-window facts (Fact Bank);
  2. strong-tier LLM draft -> fact gate + numeric check + independent
     second-pass entailment audit + keyword policy + readability + contact
     grounding -> ATS resume PDF check;
  3. on failure: exactly one targeted auto-revision;
  4. still failing: dead-letter row + package ``dead_letter`` (manual review);
  5. pass: package ``ready``, resume PDF stored + hashed, job ``package_ready``.

Dead-lettered and rejected packages are never marked ready or submitted.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from job_db.models import (
    ApplicationPackage,
    BaseResume,
    DeadLetterJob,
    JobListing,
    VerifiedFact,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.llm.router import LlmRouter
from app.llm.types import LlmBudgetExceededError, LlmError, LlmProvider, LlmRequest, LlmTier
from app.policy.engine import PolicyEngine
from app.policy.facts import DEFAULT_KEYWORD_DENSITY_CAP_PCT
from app.policy.types import ActorType, FactKind
from app.services.audit import record_audit
from app.services.fact_bank import (
    FactBankService,
    row_to_fact_evidence,
)
from app.services.resume_pdf import (
    AtsPdfReport,
    ResumeDocument,
    inspect_resume_pdf,
    render_resume_pdf,
)
from app.services.tailor_models import DraftFormatError, PackageDraft, parse_package_draft
from app.services.tailor_prompts import (
    DRAFT_RESPONSE_SCHEMA,
    DRAFT_SYSTEM_PROMPT,
    PromptFact,
    build_draft_prompt,
    build_revision_prompt,
)
from app.services.tailor_validation import (
    DraftValidation,
    ValidationContext,
    ValidationIssue,
    keyword_report_dict,
    validate_draft,
)

MAX_GENERATION_ATTEMPTS = 2  # initial draft + exactly one targeted auto-revision
MAX_REQUIRED_KEYWORDS = 50


class PackageGenerationError(Exception):
    """Base error for package generation preconditions."""


class JobListingNotFoundError(PackageGenerationError):
    """Raised when the job listing does not exist."""


class NoUsableFactsError(PackageGenerationError):
    """Raised when no verified, usable fact exists to ground a package."""


class AutomationPausedError(PackageGenerationError):
    """Raised when the global AUTOMATION_PAUSED kill switch is on."""


class BaseResumeReferenceError(PackageGenerationError):
    """Raised when a requested base resume id does not exist."""


@dataclass(frozen=True)
class PackageGenerationOutcome:
    package: ApplicationPackage
    attempts: int
    ready: bool


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_keywords(raw: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise PackageGenerationError("required_keywords entries must be strings")
        keyword = " ".join(item.split())
        if not keyword:
            continue
        key = keyword.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(keyword)
        if len(normalized) >= MAX_REQUIRED_KEYWORDS:
            break
    return tuple(normalized)


def _job_keywords(job: JobListing, explicit: Sequence[str]) -> tuple[str, ...]:
    if explicit:
        return _normalize_keywords(explicit)
    details = job.details if isinstance(job.details, dict) else {}
    stored = details.get("required_keywords", [])
    if not isinstance(stored, list):
        return ()
    return _normalize_keywords([str(item) for item in stored if isinstance(item, str)])


def _ats_issue_detail(report: AtsPdfReport) -> str:
    problems: list[str] = []
    if report.page_count != 1:
        problems.append(f"page_count={report.page_count} (must be 1)")
    if not report.text_extractable:
        problems.append("text is not extractable")
    if not report.fonts_embedded:
        problems.append("fonts are not all embedded")
    if not report.single_column:
        problems.append("layout is not single-column")
    if not report.headings_clean:
        problems.append("missing headings: " + ", ".join(report.missing_headings))
    if report.missing_text_fragments:
        problems.append("missing resume text: " + ", ".join(report.missing_text_fragments[:3]))
    return "; ".join(problems) or "ATS PDF checks failed"


def _build_resume_document(
    *,
    settings: Settings,
    bullet_texts: Sequence[str],
    usable_rows: Sequence[VerifiedFact],
) -> ResumeDocument:
    contact_line = " | ".join(settings.candidate_contact_values[1:])
    education_lines = tuple(
        (row.statement or row.name).strip()
        for row in usable_rows
        if row.kind == FactKind.EDUCATION.value and (row.statement or row.name).strip()
    )
    skill_names = [
        row.name.strip()
        for row in usable_rows
        if row.kind == FactKind.PROVEN_SKILL.value and row.name.strip()
    ]
    skill_lines = (", ".join(dict.fromkeys(skill_names)),) if skill_names else ()
    return ResumeDocument(
        candidate_name=settings.candidate_name,
        contact_line=contact_line,
        bullets=tuple(bullet_texts),
        education_lines=education_lines,
        skill_lines=skill_lines,
    )


def _compose_qa_report(
    *,
    validation: DraftValidation | None,
    issues: Sequence[ValidationIssue],
    attempts: int,
    revision_count: int,
    issue_history: Sequence[dict[str, object]],
    ats: AtsPdfReport | None,
    passed: bool,
    extra_checks: dict[str, object] | None = None,
) -> dict[str, object]:
    if validation is not None:
        report: dict[str, object] = dict(validation.qa_report)
        raw_checks = report.get("checks")
        checks: dict[str, object] = dict(raw_checks) if isinstance(raw_checks, dict) else {}
    else:
        report = {
            "checks": {},
            "keyword_report": {},
            "readability": {},
            "cover_letter": None,
            "bullet_count": 0,
        }
        checks = {}
    checks["ats_pdf"] = bool(ats is not None and ats.allowed)
    if extra_checks:
        checks.update(extra_checks)
    report["checks"] = checks
    report["issues"] = [issue.as_dict() for issue in issues]
    report["passed"] = bool(passed and not issues)
    report["attempts"] = attempts
    report["revision_count"] = revision_count
    report["issue_history"] = [dict(entry) for entry in issue_history]
    report["ats"] = ats.as_dict() if ats is not None else None
    return report


class PackageGenerator:
    """Generate, validate, and persist one tailored application package."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        *,
        router: LlmRouter | None = None,
        provider: LlmProvider | None = None,
        policy: PolicyEngine | None = None,
        now: Callable[[], datetime] | None = None,
        max_density_pct: float = DEFAULT_KEYWORD_DENSITY_CAP_PCT,
    ) -> None:
        self.session = session
        self.settings = settings
        self.policy = policy or PolicyEngine(settings.to_safety_config())
        self._now = now or (lambda: datetime.now(UTC))
        self.router = router or LlmRouter(
            session, settings, provider=provider, policy=self.policy, now=self._now
        )
        self.fact_bank = FactBankService(session)
        self.max_density_pct = max_density_pct

    def _precheck_budget(self) -> None:
        moment = self._now()
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("generator clock must return a timezone-aware UTC datetime")
        decision = self.policy.evaluate_llm_budget(self.router.today_spend_usd(moment))
        if not decision.llm_call_allowed:
            raise LlmBudgetExceededError(decision)

    def _resolve_base_resume_id(self, base_resume_id: int | None) -> int | None:
        if base_resume_id is not None:
            row = self.session.get(BaseResume, base_resume_id)
            if row is None:
                raise BaseResumeReferenceError(f"base resume {base_resume_id} not found")
            return row.id
        active = self.session.scalars(
            select(BaseResume)
            .where(BaseResume.is_active.is_(True))
            .order_by(BaseResume.id.desc())
            .limit(1)
        ).first()
        return active.id if active is not None else None

    def generate(
        self,
        job_listing_id: int,
        *,
        required_keywords: Sequence[str] = (),
        job_score_id: int | None = None,
        base_resume_id: int | None = None,
    ) -> PackageGenerationOutcome:
        if self.settings.automation_paused:
            record_audit(
                self.session,
                actor_type=ActorType.SYSTEM,
                action="automation.paused_refusal",
                entity_type="job_listing",
                entity_id=job_listing_id,
                summary="Package generation refused because AUTOMATION_PAUSED is true",
            )
            raise AutomationPausedError("automation is paused (AUTOMATION_PAUSED=true)")

        job = self.session.get(JobListing, job_listing_id)
        if job is None:
            raise JobListingNotFoundError(f"job listing {job_listing_id} not found")

        usable_rows = self.fact_bank.usable_facts(on_date=self._now().date())
        if not usable_rows:
            raise NoUsableFactsError(
                "no verified, evidence-backed facts are available to ground a package"
            )
        usable_evidence = [row_to_fact_evidence(row) for row in usable_rows]
        facts_by_id = self.fact_bank.evidence_map()
        prompt_facts = [
            PromptFact(
                fact_id=str(row.id),
                kind=row.kind,
                name=row.name,
                statement=row.statement,
                evidence_quote=row.evidence_quote,
                source_ref=row.source_ref,
            )
            for row in usable_rows
        ]

        self.router.ensure_configured()
        self._precheck_budget()

        linked_base_resume_id = self._resolve_base_resume_id(base_resume_id)
        keywords = _job_keywords(job, required_keywords)
        context = ValidationContext(
            company=job.company,
            role_title=job.role_title,
            required_keywords=keywords,
            candidate_contact_values=self.settings.candidate_contact_values,
            max_density_pct=self.max_density_pct,
        )

        package = ApplicationPackage(
            job_listing_id=job.id,
            job_score_id=job_score_id,
            base_resume_id=linked_base_resume_id,
            status="draft",
        )
        self.session.add(package)
        self.session.flush()
        job.status = "tailoring"
        record_audit(
            self.session,
            actor_type=ActorType.AGENT,
            action="package.draft_created",
            entity_type="application_package",
            entity_id=package.id,
            summary=f"Started package generation for {job.company} - {job.role_title}",
            after_state={"status": package.status, "job_listing_id": job.id},
        )

        previous_output = ""
        feedback: list[str] = []
        issue_history: list[dict[str, object]] = []
        last_validation: DraftValidation | None = None
        last_draft: PackageDraft | None = None
        last_issues: tuple[ValidationIssue, ...] = ()
        last_ats: AtsPdfReport | None = None
        pdf_path: Path | None = None
        passed = False
        attempts_run = 0

        try:
            for attempt in range(1, MAX_GENERATION_ATTEMPTS + 1):
                attempts_run = attempt
                if attempt > 1:
                    package.revision_count = attempt - 1
                    package.status = "revision_pending"
                purpose = "tailor_draft" if attempt == 1 else "tailor_revision"
                if attempt == 1:
                    prompt = build_draft_prompt(
                        company=job.company,
                        role_title=job.role_title,
                        jd_text=job.jd_text or "",
                        required_keywords=keywords,
                        facts=prompt_facts,
                    )
                else:
                    prompt = build_revision_prompt(
                        company=job.company,
                        role_title=job.role_title,
                        jd_text=job.jd_text or "",
                        required_keywords=keywords,
                        facts=prompt_facts,
                        previous_output=previous_output,
                        issues=feedback,
                    )

                draft: PackageDraft | None = None
                validation: DraftValidation | None = None
                ats: AtsPdfReport | None = None
                attempt_pdf_path: Path | None = None
                try:
                    response = self.router.generate(
                        LlmRequest(
                            tier=LlmTier.STRONG,
                            purpose=purpose,
                            system=DRAFT_SYSTEM_PROMPT,
                            prompt=prompt,
                            response_schema=DRAFT_RESPONSE_SCHEMA,
                            temperature=0.0,
                            max_output_tokens=4096,
                        )
                    )
                    previous_output = response.text
                    draft = parse_package_draft(response.text)
                except DraftFormatError as exc:
                    issues: list[ValidationIssue] = [
                        ValidationIssue("draft", "draft_format_invalid", str(exc))
                    ]
                else:
                    validation = validate_draft(
                        draft,
                        facts_by_id=facts_by_id,
                        usable_facts=usable_evidence,
                        context=context,
                        policy=self.policy,
                        llm=self.router,
                    )
                    issues = list(validation.issues)
                    if not issues:
                        document = _build_resume_document(
                            settings=self.settings,
                            bullet_texts=[bullet.text for bullet in draft.bullets],
                            usable_rows=usable_rows,
                        )
                        attempt_pdf_path = (
                            self.settings.package_output_dir / f"resume_package_{package.id}.pdf"
                        )
                        render_resume_pdf(document, attempt_pdf_path)
                        ats = inspect_resume_pdf(
                            attempt_pdf_path,
                            expected_headings=document.expected_headings(),
                            expected_text_fragments=tuple(bullet.text for bullet in draft.bullets),
                        )
                        if not ats.allowed:
                            issues.append(
                                ValidationIssue("ats", "ats_check_failed", _ats_issue_detail(ats))
                            )
                            attempt_pdf_path.unlink(missing_ok=True)
                            attempt_pdf_path = None

                last_validation = validation
                last_draft = draft
                last_ats = ats
                last_issues = tuple(issues)
                issue_history.append(
                    {
                        "attempt": attempt,
                        "issues": [issue.as_dict() for issue in issues],
                        "ats": ats.as_dict() if ats is not None else None,
                    }
                )

                if not issues:
                    pdf_path = attempt_pdf_path
                    passed = True
                    break

                if attempt == 1:
                    package.revision_count = 1
                    package.status = "revision_pending"
                    package.qa_report = _compose_qa_report(
                        validation=validation,
                        issues=issues,
                        attempts=attempt,
                        revision_count=package.revision_count,
                        issue_history=issue_history,
                        ats=ats,
                        passed=False,
                    )
                    record_audit(
                        self.session,
                        actor_type=ActorType.AGENT,
                        action="package.revision_requested",
                        entity_type="application_package",
                        entity_id=package.id,
                        summary=(
                            f"Package failed QA on attempt 1; requesting one auto-revision "
                            f"({len(issues)} issue(s))"
                        ),
                        after_state={"status": package.status, "attempt": attempt},
                        details={"issues": [issue.as_dict() for issue in issues]},
                    )
                    feedback = [issue.as_feedback_line() for issue in issues]
                    self.session.flush()
        except LlmBudgetExceededError as exc:
            self._mark_llm_failure(
                package, job, code="llm_budget_exceeded", detail=exc.decision.reason
            )
            raise
        except LlmError as exc:
            self._mark_llm_failure(package, job, code="llm_error", detail=type(exc).__name__)
            raise

        if (
            passed
            and pdf_path is not None
            and last_draft is not None
            and last_validation is not None
        ):
            package.status = "ready"
            package.resume_pdf_path = str(pdf_path)
            package.resume_sha256 = _sha256_file(pdf_path)
            package.cover_letter = last_draft.cover_letter.text
            package.bullet_citations = [dict(item) for item in last_validation.bullet_citations]
            package.keyword_report = keyword_report_dict(last_validation.keyword_report)
            package.qa_report = _compose_qa_report(
                validation=last_validation,
                issues=(),
                attempts=attempts_run,
                revision_count=package.revision_count,
                issue_history=issue_history,
                ats=last_ats,
                passed=True,
            )
            job.status = "package_ready"
            self.session.flush()
            record_audit(
                self.session,
                actor_type=ActorType.AGENT,
                action="package.ready",
                entity_type="application_package",
                entity_id=package.id,
                summary=(
                    f"Package ready for {job.company} - {job.role_title} "
                    f"after {attempts_run} attempt(s)"
                ),
                before_state={"status": "draft"},
                after_state={
                    "status": package.status,
                    "revision_count": package.revision_count,
                    "resume_sha256": package.resume_sha256,
                },
            )
            return PackageGenerationOutcome(package=package, attempts=attempts_run, ready=True)

        # Exhausted the initial draft + one auto-revision -> dead-letter for manual review.
        package.status = "dead_letter"
        package.resume_pdf_path = None
        package.resume_sha256 = None
        package.cover_letter = last_draft.cover_letter.text if last_draft is not None else None
        package.bullet_citations = (
            [dict(item) for item in last_validation.bullet_citations]
            if last_validation is not None
            else []
        )
        package.keyword_report = (
            keyword_report_dict(last_validation.keyword_report)
            if last_validation is not None
            else {}
        )
        package.qa_report = _compose_qa_report(
            validation=last_validation,
            issues=last_issues,
            attempts=attempts_run,
            revision_count=package.revision_count,
            issue_history=issue_history,
            ats=last_ats,
            passed=False,
        )
        error_summary = "; ".join(issue.as_feedback_line() for issue in last_issues)[:2000]
        dead_letter = DeadLetterJob(
            agent_name="tailor",
            payload={
                "package_id": package.id,
                "job_listing_id": job.id,
                "issues": [issue.as_dict() for issue in last_issues],
            },
            error=error_summary or "package QA failed after auto-revision",
            attempts=attempts_run,
            status="open",
        )
        self.session.add(dead_letter)
        self.session.flush()
        record_audit(
            self.session,
            actor_type=ActorType.AGENT,
            action="package.dead_lettered",
            entity_type="application_package",
            entity_id=package.id,
            summary=(f"Package dead-lettered for manual review after {attempts_run} attempts"),
            before_state={"status": "revision_pending"},
            after_state={
                "status": package.status,
                "dead_letter_id": dead_letter.id,
                "revision_count": package.revision_count,
            },
            details={"issues": [issue.as_dict() for issue in last_issues]},
        )
        return PackageGenerationOutcome(package=package, attempts=attempts_run, ready=False)

    def _mark_llm_failure(
        self,
        package: ApplicationPackage,
        job: JobListing,
        *,
        code: str,
        detail: str,
    ) -> None:
        package.status = "qa_failed"
        existing = dict(package.qa_report) if isinstance(package.qa_report, dict) else {}
        existing.update(
            {
                "passed": False,
                "checks": {"llm_error": True},
                "issues": [
                    {
                        "target": "llm",
                        "code": code,
                        "detail": detail,
                    }
                ],
                "attempts": max(1, package.revision_count + 1),
            }
        )
        package.qa_report = existing
        self.session.flush()
        record_audit(
            self.session,
            actor_type=ActorType.AGENT,
            action="package.qa_failed",
            entity_type="application_package",
            entity_id=package.id,
            summary=f"Package generation stopped by {code} for job listing {job.id}",
            after_state={"status": package.status, "code": code},
        )


def package_serializable(package: ApplicationPackage) -> dict[str, Any]:
    """Plain dict representation safe for API responses/tests."""
    return {
        "id": package.id,
        "job_listing_id": package.job_listing_id,
        "job_score_id": package.job_score_id,
        "base_resume_id": package.base_resume_id,
        "status": package.status,
        "revision_count": package.revision_count,
        "resume_pdf_path": package.resume_pdf_path,
        "resume_sha256": package.resume_sha256,
        "cover_letter": package.cover_letter,
        "qa_report": package.qa_report,
        "keyword_report": package.keyword_report,
        "bullet_citations": package.bullet_citations,
    }
