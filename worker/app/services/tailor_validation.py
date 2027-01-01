"""Package validation: fact gate, numeric check, independent entailment,
keyword policy, readability, cover-letter grounding, and contact grounding."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol

from app.llm.types import LlmRequest, LlmResponse, LlmTier
from app.policy.engine import PolicyEngine
from app.policy.facts import (
    DEFAULT_KEYWORD_DENSITY_CAP_PCT,
    DEFAULT_MAX_BULLET_WORDS,
    DEFAULT_MIN_FLESCH_READING_EASE,
    BulletClaim,
    FactEvidence,
    FactReasonCode,
    KeywordReport,
    ReadabilityReport,
)
from app.services.tailor_models import PackageDraft
from app.services.tailor_prompts import (
    ENTAILMENT_RESPONSE_SCHEMA,
    ENTAILMENT_SYSTEM_PROMPT,
    EntailmentItem,
    build_entailment_prompt,
)

logger = logging.getLogger("app.services.tailor_validation")

_WHITESPACE_RE = re.compile(r"\s+")


class LlmClient(Protocol):
    def generate(self, request: LlmRequest) -> LlmResponse: ...


@dataclass(frozen=True)
class ValidationContext:
    company: str
    role_title: str
    required_keywords: tuple[str, ...]
    candidate_contact_values: tuple[str, ...]
    max_density_pct: float = DEFAULT_KEYWORD_DENSITY_CAP_PCT
    min_flesch: float = DEFAULT_MIN_FLESCH_READING_EASE
    max_words_per_bullet: int = DEFAULT_MAX_BULLET_WORDS


@dataclass(frozen=True)
class ValidationIssue:
    target: str
    code: str
    detail: str

    def as_dict(self) -> dict[str, str]:
        return {"target": self.target, "code": self.code, "detail": self.detail}

    def as_feedback_line(self) -> str:
        return f"{self.target}: {self.code} ({self.detail})"


@dataclass(frozen=True)
class DraftValidation:
    passed: bool
    issues: tuple[ValidationIssue, ...]
    bullet_citations: tuple[dict[str, object], ...]
    cover_letter_citation: dict[str, object] | None
    keyword_report: KeywordReport
    readability_report: ReadabilityReport
    qa_report: dict[str, object]


def keyword_report_dict(report: KeywordReport) -> dict[str, object]:
    return {
        "matched": list(report.matched),
        "missing": list(report.missing),
        "cannot_claim": list(report.cannot_claim),
        "density_pct": report.density_pct,
        "density_cap_pct": report.density_cap_pct,
        "stuffing_detected": report.stuffing_detected,
        "allowed": report.allowed,
    }


def readability_report_dict(report: ReadabilityReport) -> dict[str, object]:
    return {
        "word_count": report.word_count,
        "sentence_count": report.sentence_count,
        "avg_sentence_length": report.avg_sentence_length,
        "flesch_reading_ease": report.flesch_reading_ease,
        "overlong_bullets": list(report.overlong_bullets),
        "max_words_per_bullet": report.max_words_per_bullet,
        "min_flesch": report.min_flesch,
        "allowed": report.allowed,
    }


def _normalize_phrase(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.casefold()).strip()


def _phrase_present(haystack: str, needle: str) -> bool:
    norm_needle = _normalize_phrase(needle)
    return bool(norm_needle) and norm_needle in _normalize_phrase(haystack)


def _parse_verdicts(raw_text: str) -> dict[str, tuple[bool, str]]:
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise ValueError("entailment response is not JSON") from None
        try:
            data = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            raise ValueError("entailment response is not JSON") from None
    if not isinstance(data, dict) or not isinstance(data.get("verdicts"), list):
        raise ValueError("entailment response must contain a 'verdicts' list")
    verdicts: dict[str, tuple[bool, str]] = {}
    for item in data["verdicts"]:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        entailed = item.get("entailed")
        reason = item.get("reason", "")
        if not isinstance(item_id, str) or not isinstance(entailed, bool):
            continue
        verdicts[item_id] = (entailed, str(reason) if reason is not None else "")
    return verdicts


def _evidence_for_fact(
    fact_ids: Sequence[str], facts_by_id: Mapping[str, FactEvidence]
) -> tuple[dict[str, str], ...]:
    evidence: list[dict[str, str]] = []
    for fact_id in fact_ids:
        fact = facts_by_id.get(fact_id)
        if fact is None or not fact.evidence_quote.strip():
            continue
        evidence.append(
            {
                "kind": fact.kind.value,
                "source_ref": fact.source_ref,
                "evidence_quote": fact.evidence_quote,
            }
        )
    return tuple(evidence)


def run_entailment_audit(
    *,
    llm: LlmClient,
    facts_by_id: Mapping[str, FactEvidence],
    items: Sequence[tuple[str, str, tuple[str, ...]]],
) -> dict[str, tuple[bool, str]]:
    """Independent second-pass entailment check (separate strong-tier call)."""
    audit_items: list[EntailmentItem] = []
    for item_id, text, fact_ids in items:
        if not text.strip():
            continue
        audit_items.append(
            EntailmentItem(
                item_id=item_id,
                text=text,
                cited_fact_ids=fact_ids,
                evidence=_evidence_for_fact(fact_ids, facts_by_id),
            )
        )
    if not audit_items:
        return {}
    request = LlmRequest(
        tier=LlmTier.STRONG,
        purpose="entailment_audit",
        system=ENTAILMENT_SYSTEM_PROMPT,
        prompt=build_entailment_prompt(audit_items),
        response_schema=ENTAILMENT_RESPONSE_SCHEMA,
        temperature=0.0,
        max_output_tokens=2048,
    )
    response = llm.generate(request)
    try:
        return _parse_verdicts(response.text)
    except ValueError as exc:
        logger.warning("entailment audit response was invalid: %s", exc)
        return {}


def validate_draft(
    draft: PackageDraft,
    *,
    facts_by_id: Mapping[str, FactEvidence],
    usable_facts: Sequence[FactEvidence],
    context: ValidationContext,
    policy: PolicyEngine,
    llm: LlmClient,
) -> DraftValidation:
    issues: list[ValidationIssue] = []

    audit_targets: list[tuple[str, str, tuple[str, ...]]] = []
    for index, bullet in enumerate(draft.bullets):
        audit_targets.append((f"bullet-{index}", bullet.text, bullet.fact_ids))
    audit_targets.append(("cover_letter", draft.cover_letter.text, draft.cover_letter.fact_ids))
    verdicts = run_entailment_audit(llm=llm, facts_by_id=facts_by_id, items=audit_targets)

    if not draft.bullets:
        issues.append(
            ValidationIssue("bullets", "no_bullets", "at least one resume bullet is required")
        )

    bullet_citations: list[dict[str, object]] = []
    all_bullets_grounded = True
    for index, bullet in enumerate(draft.bullets):
        target = f"bullet-{index}"
        entailed, entail_reason = verdicts.get(target, (False, "missing entailment verdict"))
        claim = BulletClaim(text=bullet.text, cited_fact_ids=bullet.fact_ids)
        decision = policy.evaluate_bullet(claim, facts_by_id, entailment_passed=entailed)
        citation: dict[str, object] = {
            "target": target,
            "text": bullet.text,
            "fact_ids": list(bullet.fact_ids),
            "allowed": decision.allowed,
            "reasons": [reason.value for reason in decision.reasons],
            "numbers_in_bullet": list(decision.numbers_in_bullet),
            "numbers_missing": list(decision.numbers_missing),
            "entailed": entailed,
            "entailment_reason": entail_reason,
        }
        bullet_citations.append(citation)
        if not decision.allowed:
            all_bullets_grounded = False
            for reason in decision.reasons:
                detail = reason.value
                if reason is FactReasonCode.NUMBER_NOT_IN_EVIDENCE and decision.numbers_missing:
                    detail = f"{reason.value}: {', '.join(decision.numbers_missing)}"
                elif reason is FactReasonCode.ENTAILMENT_FAILED and entail_reason:
                    detail = f"{reason.value}: {entail_reason}"
                issues.append(ValidationIssue(target, reason.value, detail))

    # Cover letter grounding + company/role/contact checks.
    cover_text = draft.cover_letter.text.strip()
    cover_citation: dict[str, object] | None = None
    cover_grounded = False
    contact_allowed = False
    company_present = False
    role_present = False
    if not cover_text:
        issues.append(
            ValidationIssue("cover_letter", "missing_cover_letter", "cover letter text is empty")
        )
    else:
        entailed, entail_reason = verdicts.get(
            "cover_letter", (False, "missing entailment verdict")
        )
        cover_claim = BulletClaim(
            text=draft.cover_letter.text, cited_fact_ids=draft.cover_letter.fact_ids
        )
        cover_decision = policy.evaluate_bullet(
            cover_claim, facts_by_id, entailment_passed=entailed
        )
        cover_grounded = cover_decision.allowed
        for reason in cover_decision.reasons:
            detail = reason.value
            if reason is FactReasonCode.NUMBER_NOT_IN_EVIDENCE and cover_decision.numbers_missing:
                detail = f"{reason.value}: {', '.join(cover_decision.numbers_missing)}"
            elif reason is FactReasonCode.ENTAILMENT_FAILED and entail_reason:
                detail = f"{reason.value}: {entail_reason}"
            issues.append(ValidationIssue("cover_letter", reason.value, detail))

        company_present = not context.company.strip() or _phrase_present(
            cover_text, context.company
        )
        if not company_present:
            issues.append(
                ValidationIssue(
                    "cover_letter",
                    "company_missing",
                    "cover letter must name the company from the posting",
                )
            )
        role_present = not context.role_title.strip() or _phrase_present(
            cover_text, context.role_title
        )
        if not role_present:
            issues.append(
                ValidationIssue(
                    "cover_letter",
                    "role_title_missing",
                    "cover letter must name the exact role title from the posting",
                )
            )

        allowed_contacts = list(context.candidate_contact_values)
        for fact in usable_facts:
            allowed_contacts.extend(
                [fact.name, fact.statement, fact.evidence_quote, fact.source_ref]
            )
        contact_decision = policy.evaluate_contact_grounding(cover_text, allowed_contacts)
        contact_allowed = contact_decision.allowed
        if not contact_decision.allowed:
            unexpected = (
                list(contact_decision.unexpected_emails)
                + list(contact_decision.unexpected_phones)
                + list(contact_decision.unexpected_urls)
            )
            issues.append(
                ValidationIssue(
                    "cover_letter",
                    "invented_contact",
                    "unexpected contact details: " + ", ".join(unexpected),
                )
            )
        cover_citation = {
            "target": "cover_letter",
            "text": draft.cover_letter.text,
            "fact_ids": list(draft.cover_letter.fact_ids),
            "allowed": cover_decision.allowed,
            "reasons": [reason.value for reason in cover_decision.reasons],
            "numbers_in_bullet": list(cover_decision.numbers_in_bullet),
            "numbers_missing": list(cover_decision.numbers_missing),
            "entailed": entailed,
            "entailment_reason": entail_reason,
            "company_present": company_present,
            "role_title_present": role_present,
            "contact_grounding": {
                "allowed": contact_decision.allowed,
                "unexpected_emails": list(contact_decision.unexpected_emails),
                "unexpected_phones": list(contact_decision.unexpected_phones),
                "unexpected_urls": list(contact_decision.unexpected_urls),
            },
        }

    # Keyword policy: matched/missing/cannot-claim; stuffing and unbacked claims block.
    generated_text = "\n".join(
        [bullet.text for bullet in draft.bullets]
        + ([draft.cover_letter.text] if cover_text else [])
    )
    keyword_report = policy.evaluate_keywords(
        list(context.required_keywords),
        generated_text,
        usable_facts,
        max_density_pct=context.max_density_pct,
    )
    if keyword_report.stuffing_detected:
        issues.append(
            ValidationIssue(
                "keywords",
                "keyword_stuffing",
                f"keyword density {keyword_report.density_pct}% exceeds cap "
                f"{keyword_report.density_cap_pct}%",
            )
        )
    present_unbacked = [
        keyword
        for keyword in keyword_report.cannot_claim
        if _phrase_present(generated_text, keyword)
    ]
    if present_unbacked:
        issues.append(
            ValidationIssue(
                "keywords",
                "unbacked_keyword_claimed",
                "generated text claims keywords not backed by any fact: "
                + ", ".join(present_unbacked),
            )
        )

    # Readability check on resume bullets.
    readability = policy.evaluate_readability(
        [bullet.text for bullet in draft.bullets],
        min_flesch=context.min_flesch,
        max_words_per_bullet=context.max_words_per_bullet,
    )
    if draft.bullets and not readability.allowed:
        if readability.flesch_reading_ease < readability.min_flesch:
            issues.append(
                ValidationIssue(
                    "readability",
                    "readability_low",
                    f"Flesch reading ease {readability.flesch_reading_ease} is below "
                    f"{readability.min_flesch}",
                )
            )
        if readability.overlong_bullets:
            issues.append(
                ValidationIssue(
                    "readability",
                    "bullet_too_long",
                    "bullets exceed word cap: "
                    + ", ".join(str(index) for index in readability.overlong_bullets),
                )
            )

    passed = not issues
    issue_dicts = [issue.as_dict() for issue in issues]
    keyword_data = keyword_report_dict(keyword_report)
    readability_data = readability_report_dict(readability)
    qa_report: dict[str, object] = {
        "passed": passed,
        "checks": {
            "bullets_grounded": all_bullets_grounded and bool(draft.bullets),
            "cover_letter_grounded": cover_grounded,
            "company_present": company_present,
            "role_title_present": role_present,
            "contact_grounding_allowed": contact_allowed,
            "keyword_stuffing": keyword_report.stuffing_detected,
            "unbacked_keywords_claimed": present_unbacked,
            "readability_allowed": readability.allowed,
            "entailment_audit_completed": bool(verdicts),
        },
        "issues": issue_dicts,
        "keyword_report": keyword_data,
        "readability": readability_data,
        "cover_letter": cover_citation,
        "bullet_count": len(draft.bullets),
        "ats": None,
    }
    return DraftValidation(
        passed=passed,
        issues=tuple(issues),
        bullet_citations=tuple(bullet_citations),
        cover_letter_citation=cover_citation,
        keyword_report=keyword_report,
        readability_report=readability,
        qa_report=qa_report,
    )
