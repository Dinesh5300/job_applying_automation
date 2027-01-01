"""Import the Fact Bank seed bundle and register the 10 base-resume PDFs.

Seed files live outside git (``data/seed`` by default) and contain:
  - candidate_profile.json        resolved candidate profile
  - job_preferences.json          resolved scoring/eligibility preferences
  - verified_facts_seed.json      F001..F056 facts (created unverified, then
                                  verified as the human user when the seed says
                                  verification_status=verified)
  - base_resumes_manifest.json    variant metadata + proven/roadmap fact mapping
  - resumes/<variant>.md          10 markdown reference resumes

Every fact is first created with status ``unverified``. Facts marked
``verification_status: "verified"`` in the seed are then marked verified by
actor ``user`` (the human approval captured by the seed owner); each transition
is written to ``audit_log``. Roadmap facts stay ``kind=roadmap_skill`` and are
never offered as proven material. The markdown resumes are rendered to
ATS-checked one-page PDFs and stored through the configured object storage
backend (local filesystem or S3-compatible/Supabase Storage).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session

from app.config import Settings
from app.policy.types import ActorType, FactKind, FactStatus
from app.services.base_resumes import (
    VALID_JOB_TYPES,
    BaseResumeService,
)
from app.services.fact_bank import FactBankService, FactInput
from app.services.reference_resumes import (
    ReferenceResumeError,
    parse_reference_resume,
    render_reference_resume,
)
from app.services.storage import (
    ObjectStorage,
    StorageError,
    StorageNotConfiguredError,
    build_storage,
    normalize_storage_key,
)

_FACT_CODE_RE = re.compile(r"^F\d{3}$")
_PLACEHOLDERS = ("confirm_before_enable", "confirm depth", "confirm upstream")


class SeedImportError(ValueError):
    """Raised when the seed bundle is malformed or cannot be imported."""


@dataclass(frozen=True)
class SeedBundle:
    seed_dir: Path
    candidate_profile: dict[str, Any]
    job_preferences: dict[str, Any]
    facts: tuple[dict[str, Any], ...]
    manifest: dict[str, Any]
    resumes_markdown: dict[str, str]


@dataclass(frozen=True)
class SeedImportReport:
    seed_dir: str
    storage_backend: str
    storage_configured: bool
    candidate_profile_valid: bool
    job_preferences_valid: bool
    facts_total: int
    facts_created: int
    facts_verified: int
    facts_skipped: int
    facts_rejected_skipped: tuple[str, ...]
    base_resumes_total: int
    base_resumes_registered: int
    base_resumes_skipped: int
    base_resumes_resynced: int
    default_base_resume_id: str
    pdfs: tuple[dict[str, object], ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "seed_dir": self.seed_dir,
            "storage_backend": self.storage_backend,
            "storage_configured": self.storage_configured,
            "candidate_profile_valid": self.candidate_profile_valid,
            "job_preferences_valid": self.job_preferences_valid,
            "facts_total": self.facts_total,
            "facts_created": self.facts_created,
            "facts_verified": self.facts_verified,
            "facts_skipped": self.facts_skipped,
            "facts_rejected_skipped": list(self.facts_rejected_skipped),
            "base_resumes_total": self.base_resumes_total,
            "base_resumes_registered": self.base_resumes_registered,
            "base_resumes_skipped": self.base_resumes_skipped,
            "base_resumes_resynced": self.base_resumes_resynced,
            "default_base_resume_id": self.default_base_resume_id,
            "pdfs": [dict(item) for item in self.pdfs],
        }


def parse_partial_date(value: object) -> date | None:
    """Parse ``YYYY``, ``YYYY-MM``, or ``YYYY-MM-DD`` into a full date."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise SeedImportError(f"date value must be a string or null, got {type(value).__name__}")
    cleaned = value.strip()
    if not cleaned:
        return None
    if re.fullmatch(r"\d{4}", cleaned):
        try:
            return date(int(cleaned), 1, 1)
        except ValueError as exc:
            raise SeedImportError(f"invalid date: {value!r}") from exc
    if re.fullmatch(r"\d{4}-\d{2}", cleaned):
        year, month = cleaned.split("-")
        try:
            return date(int(year), int(month), 1)
        except ValueError as exc:
            raise SeedImportError(f"invalid date: {value!r}") from exc
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
        try:
            return date.fromisoformat(cleaned)
        except ValueError as exc:
            raise SeedImportError(f"invalid date: {value!r}") from exc
    raise SeedImportError(f"unsupported date format: {value!r}")


def _load_json(path: Path) -> object:
    if not path.is_file():
        raise SeedImportError(f"seed file not found: {path}")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SeedImportError(f"invalid JSON in {path.name}: {exc.msg}") from exc


def _find_placeholder(value: object, path: str = "") -> str | None:
    if isinstance(value, str):
        lowered = value.lower()
        for placeholder in _PLACEHOLDERS:
            if placeholder in lowered:
                return f"{path or '<root>'}: {placeholder!r}"
        return None
    if isinstance(value, dict):
        for key, item in value.items():
            found = _find_placeholder(item, f"{path}.{key}" if path else str(key))
            if found:
                return found
        return None
    if isinstance(value, list):
        for index, item in enumerate(value):
            found = _find_placeholder(item, f"{path}[{index}]")
            if found:
                return found
    return None


def _require_dict(value: object, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SeedImportError(f"{label} must be a JSON object")
    return value


def _validate_candidate_profile(profile: Mapping[str, Any]) -> None:
    placeholder = _find_placeholder(dict(profile))
    if placeholder:
        raise SeedImportError(f"candidate profile still contains a placeholder ({placeholder})")
    for key in ("full_name", "display_name", "email", "current_location", "earliest_start_date"):
        value = profile.get(key)
        if not isinstance(value, str) or not value.strip():
            raise SeedImportError(f"candidate profile field {key!r} is required")
    if "@" not in str(profile["email"]):
        raise SeedImportError("candidate profile email is invalid")
    if profile.get("earliest_start_date") == "":
        raise SeedImportError("earliest_start_date must be resolved before import")
    if not isinstance(profile.get("include_phone_on_pdf"), bool):
        raise SeedImportError("candidate profile include_phone_on_pdf must be a boolean")


def _validate_job_preferences(prefs: Mapping[str, Any]) -> None:
    placeholder = _find_placeholder(dict(prefs))
    if placeholder:
        raise SeedImportError(f"job preferences still contain a placeholder ({placeholder})")
    stipend = prefs.get("minimum_stipend_inr_per_month")
    if isinstance(stipend, bool) or not isinstance(stipend, int) or stipend < 0:
        raise SeedImportError("minimum_stipend_inr_per_month must be a non-negative integer")
    ctc = prefs.get("minimum_ctc_lpa")
    if isinstance(ctc, bool) or not isinstance(ctc, (int, float)) or ctc < 0:
        raise SeedImportError("minimum_ctc_lpa must be a non-negative number")
    policy = prefs.get("unpaid_internship_policy")
    if not isinstance(policy, str) or not policy.strip():
        raise SeedImportError("unpaid_internship_policy is required")
    excluded = prefs.get("excluded_companies")
    if not isinstance(excluded, list) or any(
        not isinstance(company, str) or not company.strip() for company in excluded
    ):
        raise SeedImportError("excluded_companies must be a list of non-blank strings")
    targets = prefs.get("target_job_types")
    if not isinstance(targets, list) or not targets:
        raise SeedImportError("target_job_types must be a non-empty list")


def _validate_facts(raw: object) -> tuple[dict[str, Any], ...]:
    if not isinstance(raw, list) or not raw:
        raise SeedImportError("verified_facts_seed.json must be a non-empty JSON array")
    facts: list[dict[str, Any]] = []
    seen: set[str] = set()
    valid_kinds = {kind.value for kind in FactKind}
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise SeedImportError(f"fact at index {index} must be an object")
        placeholder = _find_placeholder(item, f"facts[{index}]")
        if placeholder:
            raise SeedImportError(f"fact still contains a placeholder ({placeholder})")
        code = item.get("fact_id")
        if not isinstance(code, str) or not _FACT_CODE_RE.fullmatch(code):
            raise SeedImportError(f"fact at index {index} has invalid fact_id: {code!r}")
        if code in seen:
            raise SeedImportError(f"duplicate fact_id in seed: {code}")
        seen.add(code)
        kind = item.get("kind")
        if kind not in valid_kinds:
            raise SeedImportError(f"{code} has invalid kind: {kind!r}")
        for field in ("name", "statement", "evidence_quote", "source_ref"):
            value = item.get(field)
            if not isinstance(value, str) or not value.strip():
                raise SeedImportError(f"{code} is missing required field {field!r}")
        verification_status = item.get("verification_status", "unverified")
        if verification_status not in ("unverified", "verified"):
            raise SeedImportError(
                f"{code} has unsupported verification_status: {verification_status!r}"
            )
        valid_from = parse_partial_date(item.get("valid_from"))
        valid_until = parse_partial_date(item.get("valid_until"))
        if valid_from is not None and valid_until is not None and valid_until < valid_from:
            raise SeedImportError(f"{code} has valid_until before valid_from")
        facts.append(dict(item))
    return tuple(facts)


def _expand_fact_refs(value: object, label: str) -> list[str]:
    if not isinstance(value, list) or any(
        not isinstance(code, str) or not _FACT_CODE_RE.fullmatch(code) for code in value
    ):
        raise SeedImportError(f"{label} must be a list of fact codes like F001")
    return list(dict.fromkeys(value))


def _validate_manifest(
    manifest_raw: object,
    facts_by_code: Mapping[str, Mapping[str, Any]],
    seed_dir: Path,
) -> tuple[dict[str, Any], dict[str, str]]:
    manifest = _require_dict(manifest_raw, "base_resumes_manifest.json")
    placeholder = _find_placeholder(manifest)
    if placeholder:
        raise SeedImportError(f"base resume manifest contains a placeholder ({placeholder})")
    variants_raw = manifest.get("variants")
    if not isinstance(variants_raw, list) or not variants_raw:
        raise SeedImportError("base_resumes_manifest.json must contain a non-empty variants list")
    default_id = manifest.get("default_base_resume_id")
    if not isinstance(default_id, str) or not default_id.strip():
        raise SeedImportError("base_resumes_manifest.json requires default_base_resume_id")

    seen_ids: set[str] = set()
    default_ids: list[str] = []
    resumes_markdown: dict[str, str] = {}
    for index, raw_variant in enumerate(variants_raw):
        variant = _require_dict(raw_variant, f"variants[{index}]")
        variant_id = variant.get("id")
        if not isinstance(variant_id, str) or not variant_id.strip():
            raise SeedImportError(f"variants[{index}] requires a non-blank id")
        if variant_id in seen_ids:
            raise SeedImportError(f"duplicate base resume variant id: {variant_id}")
        seen_ids.add(variant_id)
        source_md = variant.get("source_md")
        if not isinstance(source_md, str) or not source_md.strip():
            raise SeedImportError(f"{variant_id} requires source_md")
        try:
            md_key = normalize_storage_key(source_md)
            pdf_key = normalize_storage_key(str(variant.get("pdf_file", "")))
        except StorageError as exc:
            raise SeedImportError(f"{variant_id} has an invalid file reference: {exc}") from exc
        if not md_key.endswith(".md") or not pdf_key.endswith(".pdf"):
            raise SeedImportError(f"{variant_id} source_md must be .md and pdf_file must be .pdf")
        md_path = (seed_dir / md_key).resolve()
        try:
            md_path.relative_to(seed_dir.resolve())
        except ValueError:
            raise SeedImportError(f"{variant_id} source_md escapes the seed directory") from None
        if not md_path.is_file():
            raise SeedImportError(f"{variant_id} markdown resume not found: {md_path}")
        resumes_markdown[variant_id] = md_path.read_text(encoding="utf-8")

        job_type = variant.get("job_type")
        if job_type not in VALID_JOB_TYPES:
            raise SeedImportError(f"{variant_id} job_type must be one of {sorted(VALID_JOB_TYPES)}")
        domain_tier = variant.get("domain_tier")
        if not isinstance(domain_tier, str) or not domain_tier.strip():
            raise SeedImportError(f"{variant_id} requires domain_tier")
        roles = variant.get("target_roles")
        if not isinstance(roles, list) or any(
            not isinstance(role, str) or not role.strip() for role in roles
        ):
            raise SeedImportError(f"{variant_id} target_roles must be a list of strings")
        fact_codes = _expand_fact_refs(variant.get("fact_codes"), f"{variant_id} fact_codes")
        roadmap_codes = _expand_fact_refs(
            variant.get("roadmap_fact_codes"), f"{variant_id} roadmap_fact_codes"
        )
        for code in fact_codes + roadmap_codes:
            if code not in facts_by_code:
                raise SeedImportError(f"{variant_id} references unknown fact {code}")
        for code in fact_codes:
            if facts_by_code[code]["kind"] == FactKind.ROADMAP_SKILL.value:
                raise SeedImportError(f"{variant_id} lists roadmap fact {code} as a proven fact")
        for code in roadmap_codes:
            if facts_by_code[code]["kind"] != FactKind.ROADMAP_SKILL.value:
                raise SeedImportError(
                    f"{variant_id} lists non-roadmap fact {code} as a roadmap fact"
                )
        if not isinstance(variant.get("is_default"), bool):
            raise SeedImportError(f"{variant_id} is_default must be a boolean")
        if variant["is_default"]:
            default_ids.append(variant_id)
    if len(default_ids) != 1:
        raise SeedImportError("base resume manifest must mark exactly one variant is_default")
    if default_ids[0] != default_id:
        raise SeedImportError("default_base_resume_id does not match the variant marked is_default")
    return manifest, resumes_markdown


def load_seed_bundle(seed_dir: Path | str) -> SeedBundle:
    """Load and validate all seed files without touching the database."""
    root = Path(seed_dir).expanduser().resolve()
    if not root.is_dir():
        raise SeedImportError(f"seed directory not found: {root}")
    profile = _require_dict(_load_json(root / "candidate_profile.json"), "candidate_profile.json")
    _validate_candidate_profile(profile)
    prefs = _require_dict(_load_json(root / "job_preferences.json"), "job_preferences.json")
    _validate_job_preferences(prefs)
    facts = _validate_facts(_load_json(root / "verified_facts_seed.json"))
    facts_by_code = {str(item["fact_id"]): item for item in facts}
    manifest, resumes_markdown = _validate_manifest(
        _load_json(root / "base_resumes_manifest.json"), facts_by_code, root
    )
    for variant_id, markdown in resumes_markdown.items():
        try:
            parse_reference_resume(markdown)
        except ReferenceResumeError as exc:
            raise SeedImportError(f"{variant_id}: {exc}") from exc
    return SeedBundle(
        seed_dir=root,
        candidate_profile=profile,
        job_preferences=prefs,
        facts=facts,
        manifest=manifest,
        resumes_markdown=resumes_markdown,
    )


def _fact_input_from_seed(item: Mapping[str, Any]) -> FactInput:
    return FactInput(
        kind=FactKind(str(item["kind"])),
        code=str(item["fact_id"]),
        name=str(item["name"]),
        statement=str(item["statement"]),
        evidence_quote=str(item["evidence_quote"]),
        source_ref=str(item["source_ref"]),
        valid_from=parse_partial_date(item.get("valid_from")),
        valid_until=parse_partial_date(item.get("valid_until")),
    )


def _resolve_storage(settings: Settings) -> ObjectStorage:
    try:
        return build_storage(settings)
    except StorageNotConfiguredError as exc:
        raise SeedImportError(f"object storage is not configured: {exc}") from exc


def _storage_key_for(variant_id: str, version: int, pdf_file: str) -> str:
    return normalize_storage_key(f"base_resumes/{variant_id}/v{version}/{pdf_file}")


def import_seed_bundle(
    session: Session,
    settings: Settings,
    seed_dir: Path | str,
    *,
    resync_storage: bool = False,
) -> SeedImportReport:
    """Import facts + base resumes from ``seed_dir`` into the current session.

    The caller owns the transaction (commit/rollback). With ``resync_storage``
    existing base-resume rows are re-rendered and moved to the configured
    object storage backend instead of being skipped.
    """
    bundle = load_seed_bundle(seed_dir)
    storage = _resolve_storage(settings)

    facts_service = FactBankService(session)
    facts_created = 0
    facts_verified = 0
    facts_skipped = 0
    rejected_skipped: list[str] = []
    for item in bundle.facts:
        code = str(item["fact_id"])
        existing_fact = facts_service.get_by_code(code)
        if existing_fact is None:
            fact_row = facts_service.create(
                _fact_input_from_seed(item),
                actor_type=ActorType.SYSTEM,
                status=FactStatus.UNVERIFIED,
            )
            facts_created += 1
        else:
            fact_row = existing_fact
            facts_skipped += 1
        should_verify = item.get("verification_status", "unverified") == "verified"
        if not should_verify:
            continue
        if fact_row.status == FactStatus.REJECTED.value:
            rejected_skipped.append(code)
            continue
        if fact_row.status != FactStatus.VERIFIED.value:
            facts_service.verify(fact_row.id, actor_type=ActorType.USER)
            facts_verified += 1

    variants = bundle.manifest["variants"]
    assert isinstance(variants, list)
    resumes_service = BaseResumeService(session)
    registered = 0
    skipped = 0
    resynced = 0
    pdf_reports: list[dict[str, object]] = []
    for raw_variant in variants:
        variant = dict(raw_variant)
        variant_id = str(variant["id"])
        version = 1
        pdf_file = str(variant["pdf_file"])
        storage_key = _storage_key_for(variant_id, version, pdf_file)
        markdown = bundle.resumes_markdown[variant_id]
        try:
            resume = parse_reference_resume(markdown)
            rendered = render_reference_resume(resume)
        except ReferenceResumeError as exc:
            raise SeedImportError(f"{variant_id}: {exc}") from exc
        pdf_bytes = rendered.pdf_bytes
        existing_base = resumes_service.get_by_name_version(variant_id, version)
        if existing_base is not None and not resync_storage:
            skipped += 1
            base_row = existing_base
        elif existing_base is not None and resync_storage:
            try:
                base_row = resumes_service.resync_storage(
                    existing_base.id,
                    content=pdf_bytes,
                    storage_key=storage_key,
                    storage=storage,
                    actor_type=ActorType.USER,
                )
            except StorageError as exc:
                raise SeedImportError(f"{variant_id}: storage upload failed: {exc}") from exc
            resynced += 1
        else:
            try:
                base_row = resumes_service.register_content(
                    name=variant_id,
                    content=pdf_bytes,
                    storage_key=storage_key,
                    storage=storage,
                    version=version,
                    is_active=bool(variant["is_default"]),
                    actor_type=ActorType.USER,
                    domain_tier=str(variant["domain_tier"]),
                    job_type=str(variant["job_type"]),
                    target_roles=list(variant["target_roles"]),
                    fact_codes=list(variant["fact_codes"]),
                    roadmap_fact_codes=list(variant["roadmap_fact_codes"]),
                )
            except StorageError as exc:
                raise SeedImportError(f"{variant_id}: storage upload failed: {exc}") from exc
            registered += 1
        pdf_reports.append(
            {
                "base_resume_id": base_row.id,
                "name": base_row.name,
                "version": base_row.version,
                "is_active": base_row.is_active,
                "domain_tier": base_row.domain_tier,
                "job_type": base_row.job_type,
                "storage_backend": base_row.storage_backend,
                "storage_key": base_row.storage_key,
                "file_path": base_row.file_path,
                "sha256": base_row.sha256,
                "bytes": len(pdf_bytes),
                "pages": rendered.report.page_count,
                "scale": rendered.scale,
                "ats_allowed": rendered.report.allowed,
                "fonts_embedded": rendered.report.fonts_embedded,
                "single_column": rendered.report.single_column,
                "headings_clean": rendered.report.headings_clean,
                "fact_count": len(base_row.fact_codes),
                "roadmap_fact_count": len(base_row.roadmap_fact_codes),
            }
        )

    return SeedImportReport(
        seed_dir=str(bundle.seed_dir),
        storage_backend=settings.object_storage_backend,
        storage_configured=settings.object_storage_configured,
        candidate_profile_valid=True,
        job_preferences_valid=True,
        facts_total=len(bundle.facts),
        facts_created=facts_created,
        facts_verified=facts_verified,
        facts_skipped=facts_skipped,
        facts_rejected_skipped=tuple(rejected_skipped),
        base_resumes_total=len(variants),
        base_resumes_registered=registered,
        base_resumes_skipped=skipped,
        base_resumes_resynced=resynced,
        default_base_resume_id=str(bundle.manifest["default_base_resume_id"]),
        pdfs=tuple(pdf_reports),
    )
