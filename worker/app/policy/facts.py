"""Fact gate and keyword policy (zero-hallucination evidence rules).

Phase 1 implements the executable core:
  - every bullet must cite at least one known, verified fact with evidence + source;
  - roadmap/in-progress facts never appear as proven bullets;
  - every number in a bullet must appear in the cited fact's evidence;
  - an independent entailment check must have passed;
  - keyword report splits matched / missing / cannot-claim and caps keyword density.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum

from app.policy.types import FactKind, FactStatus

DEFAULT_KEYWORD_DENSITY_CAP_PCT = 5.0
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)*")
_WORD_RE = re.compile(r"\b[\w+#./-]+\b", re.UNICODE)


class FactReasonCode(StrEnum):
    NO_FACT_CITED = "no_fact_cited"
    UNKNOWN_FACT = "unknown_fact"
    FACT_NOT_VERIFIED = "fact_not_verified"
    EVIDENCE_MISSING = "evidence_missing"
    ROADMAP_FACT_AS_PROVEN = "roadmap_fact_as_proven"
    NUMBER_NOT_IN_EVIDENCE = "number_not_in_evidence"
    ENTAILMENT_FAILED = "entailment_failed"


@dataclass(frozen=True)
class FactEvidence:
    fact_id: str
    kind: FactKind
    status: FactStatus
    evidence_quote: str
    source_ref: str
    name: str = ""
    statement: str = ""

    def __post_init__(self) -> None:
        if not str(self.fact_id).strip():
            raise ValueError("fact_id is required")
        object.__setattr__(self, "fact_id", str(self.fact_id))
        object.__setattr__(self, "kind", FactKind(self.kind))
        object.__setattr__(self, "status", FactStatus(self.status))


@dataclass(frozen=True)
class BulletClaim:
    text: str
    cited_fact_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "cited_fact_ids", tuple(str(f) for f in self.cited_fact_ids))


@dataclass(frozen=True)
class FactGateDecision:
    allowed: bool
    reasons: tuple[FactReasonCode, ...]
    numbers_in_bullet: tuple[str, ...] = ()
    numbers_missing: tuple[str, ...] = ()


@dataclass(frozen=True)
class KeywordReport:
    matched: tuple[str, ...]
    missing: tuple[str, ...]
    cannot_claim: tuple[str, ...]
    density_pct: float
    density_cap_pct: float
    stuffing_detected: bool
    allowed: bool


def normalize_number(raw: str) -> str:
    """Canonical numeric string: '3,000', '3000.00', '3000' -> '3000'."""
    cleaned = raw.replace(",", "")
    try:
        value = Decimal(cleaned).normalize()
    except InvalidOperation:
        return raw
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def extract_numbers(text: str) -> tuple[str, ...]:
    """Extract normalized numeric tokens in order of appearance."""
    seen: list[str] = []
    for match in _NUMBER_RE.finditer(text):
        normalized = normalize_number(match.group(0))
        if normalized not in seen:
            seen.append(normalized)
    return tuple(seen)


def _fact_evidence_text(fact: FactEvidence) -> str:
    return " ".join(part for part in (fact.name, fact.statement, fact.evidence_quote) if part)


def evaluate_bullet_grounding(
    bullet: BulletClaim,
    facts_by_id: Mapping[str, FactEvidence],
    *,
    entailment_passed: bool,
) -> FactGateDecision:
    """Gate a single resume/cover-letter bullet against cited verified facts."""
    reasons: list[FactReasonCode] = []
    if not bullet.text.strip():
        reasons.append(FactReasonCode.EVIDENCE_MISSING)
    if not bullet.cited_fact_ids:
        reasons.append(FactReasonCode.NO_FACT_CITED)

    cited_facts: list[FactEvidence] = []
    for fact_id in bullet.cited_fact_ids:
        fact = facts_by_id.get(fact_id)
        if fact is None:
            reasons.append(FactReasonCode.UNKNOWN_FACT)
            continue
        cited_facts.append(fact)
        if fact.status is not FactStatus.VERIFIED:
            reasons.append(FactReasonCode.FACT_NOT_VERIFIED)
        if not fact.evidence_quote.strip() or not fact.source_ref.strip():
            reasons.append(FactReasonCode.EVIDENCE_MISSING)
        if fact.kind is FactKind.ROADMAP_SKILL:
            reasons.append(FactReasonCode.ROADMAP_FACT_AS_PROVEN)

    numbers_in_bullet = extract_numbers(bullet.text)
    evidence_numbers: set[str] = set()
    for fact in cited_facts:
        evidence_numbers.update(extract_numbers(_fact_evidence_text(fact)))
    numbers_missing = tuple(n for n in numbers_in_bullet if n not in evidence_numbers)
    if numbers_missing:
        reasons.append(FactReasonCode.NUMBER_NOT_IN_EVIDENCE)

    if not entailment_passed:
        reasons.append(FactReasonCode.ENTAILMENT_FAILED)

    unique_reasons = tuple(dict.fromkeys(reasons))
    return FactGateDecision(
        allowed=not unique_reasons,
        reasons=unique_reasons,
        numbers_in_bullet=numbers_in_bullet,
        numbers_missing=numbers_missing,
    )


def _contains_phrase(haystack: str, needle: str) -> bool:
    needle_norm = " ".join(needle.casefold().split())
    if not needle_norm:
        return False
    hay_norm = " ".join(haystack.casefold().split())
    return needle_norm in hay_norm


def _fact_backs_keyword(fact: FactEvidence, keyword: str) -> bool:
    if fact.status is not FactStatus.VERIFIED:
        return False
    if fact.kind is FactKind.ROADMAP_SKILL:
        return False
    if not fact.evidence_quote.strip() or not fact.source_ref.strip():
        return False
    return _contains_phrase(_fact_evidence_text(fact), keyword)


def evaluate_keywords(
    required_keywords: Sequence[str],
    generated_text: str,
    facts: Sequence[FactEvidence],
    *,
    max_density_pct: float = DEFAULT_KEYWORD_DENSITY_CAP_PCT,
) -> KeywordReport:
    """Classify keywords as matched / missing / cannot-claim and detect stuffing."""
    if max_density_pct <= 0:
        raise ValueError("max_density_pct must be > 0")

    keywords: list[str] = []
    seen: set[str] = set()
    for raw in required_keywords:
        keyword = " ".join(raw.split())
        key = keyword.casefold()
        if keyword and key not in seen:
            seen.add(key)
            keywords.append(keyword)

    matched: list[str] = []
    missing: list[str] = []
    cannot_claim: list[str] = []
    occurrence_count = 0
    text_casefolded = " ".join(generated_text.casefold().split())

    for keyword in keywords:
        backed = any(_fact_backs_keyword(fact, keyword) for fact in facts)
        present = _contains_phrase(generated_text, keyword)
        if present:
            occurrence_count += text_casefolded.count(" ".join(keyword.casefold().split()))
        if not backed:
            cannot_claim.append(keyword)
        elif present:
            matched.append(keyword)
        else:
            missing.append(keyword)

    word_count = len(_WORD_RE.findall(generated_text))
    density = 0.0 if word_count == 0 else round(occurrence_count / word_count * 100.0, 2)
    stuffing_detected = density > max_density_pct
    allowed = not cannot_claim and not stuffing_detected
    return KeywordReport(
        matched=tuple(matched),
        missing=tuple(missing),
        cannot_claim=tuple(cannot_claim),
        density_pct=density,
        density_cap_pct=max_density_pct,
        stuffing_detected=stuffing_detected,
        allowed=allowed,
    )
