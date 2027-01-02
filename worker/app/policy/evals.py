"""Pure evaluator for seeded eval_cases (scoring / jd_parse / dedup).

Changing scoring weights requires user approval and passing eval_cases. This
module keeps the evaluation deterministic and independent from the database so
it can run in unit tests and migration verification. Never raises on malformed
cases: returns a failed result with readable errors.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from app.policy.dedup import DedupCandidate, evaluate_dedup
from app.policy.scoring import (
    CompensationInput,
    ScoringInput,
    ScoringWeights,
    evaluate_scoring,
)
from app.services.job_normalizer import (
    parse_iso_or_date,
    parse_pay,
    parse_role_type,
)

SUPPORTED_EVAL_KINDS = frozenset({"scoring", "jd_parse", "dedup"})


@dataclass(frozen=True)
class EvalResult:
    name: str
    kind: str
    passed: bool
    errors: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "passed": self.passed,
            "errors": list(self.errors),
        }


def _optional_decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _as_bool(value: Any) -> bool:
    return bool(value)


def _compensation_from_mapping(raw: Mapping[str, Any], *, role_type: str) -> CompensationInput:
    confidence_raw = raw.get("pay_confidence")
    confidence = float(str(confidence_raw)) if confidence_raw is not None else None
    return CompensationInput(
        pay_type=str(raw.get("pay_type") or "undisclosed"),
        pay_min=_optional_decimal(raw.get("pay_min")),
        pay_max=_optional_decimal(raw.get("pay_max")),
        pay_currency=str(raw["pay_currency"]) if raw.get("pay_currency") is not None else None,
        pay_period=str(raw["pay_period"]) if raw.get("pay_period") is not None else None,
        pay_confidence=confidence,
        role_type=str(raw.get("role_type") or role_type),
    )


def _evaluate_scoring_case(
    input_data: Mapping[str, Any],
    expected: Mapping[str, Any],
    weights: ScoringWeights,
) -> list[str]:
    role_type = str(input_data.get("role_type") or "unknown")
    comp_raw = input_data.get("compensation")
    comp_mapping = comp_raw if isinstance(comp_raw, Mapping) else {}
    scoring_input = ScoringInput(
        title=str(input_data.get("title") or ""),
        company=str(input_data.get("company") or ""),
        location=str(input_data.get("location") or ""),
        remote=_as_bool(input_data.get("remote", False)),
        description=str(input_data.get("description") or ""),
        posted_at=parse_iso_or_date(input_data.get("posted_at")),
        first_seen_at=parse_iso_or_date(input_data.get("first_seen_at")),
        posted_at_uncertain=_as_bool(input_data.get("posted_at_uncertain", False)),
        role_type=role_type,
        compensation=_compensation_from_mapping(comp_mapping, role_type=role_type),
        portal_capability=str(input_data.get("portal_capability") or "gated"),
        is_company_direct=_as_bool(input_data.get("is_company_direct", False)),
        has_captcha=_as_bool(input_data.get("has_captcha", False)),
        now=parse_iso_or_date(input_data.get("now")),
    )
    decision = evaluate_scoring(scoring_input, weights, now=scoring_input.now)
    errors: list[str] = []
    field_map: dict[str, Any] = {
        "total": decision.total,
        "domain": decision.domain,
        "compensation": decision.compensation,
        "freshness": decision.freshness,
        "location": decision.location,
        "portal": decision.portal,
        "hard_rejected": decision.hard_rejected,
        "domain_tier": decision.domain_tier,
        "tailor_eligible": decision.tailor_eligible,
        "alert_required": decision.alert_required,
        "auto_submit_eligible": decision.auto_submit_eligible,
    }
    for key, expected_value in expected.items():
        if key not in field_map:
            errors.append(f"unknown expected scoring field: {key}")
            continue
        actual = field_map[key]
        if key in {"total", "domain", "compensation", "freshness", "location", "portal"}:
            exp_decimal = _optional_decimal(expected_value)
            if exp_decimal is None or Decimal(actual) != exp_decimal:
                errors.append(f"{key}: expected {expected_value}, got {actual}")
        elif actual != expected_value:
            errors.append(f"{key}: expected {expected_value!r}, got {actual!r}")
    return errors


def _evaluate_jd_parse_case(
    input_data: Mapping[str, Any], expected: Mapping[str, Any]
) -> list[str]:
    raw_text = input_data.get("raw_text")
    structured = input_data.get("structured")
    parsed = parse_pay(
        str(raw_text) if raw_text is not None else None,
        structured=structured if isinstance(structured, Mapping) else None,
    )
    field_map: dict[str, Any] = {
        "pay_min": parsed.pay_min,
        "pay_max": parsed.pay_max,
        "pay_currency": parsed.pay_currency,
        "pay_period": parsed.pay_period,
        "pay_type": parsed.pay_type,
    }
    if "role_type" in expected:
        field_map["role_type"] = parse_role_type(
            str(input_data.get("role_type_text") or raw_text or ""),
            hint=str(input_data["hint"]) if input_data.get("hint") else None,
        )
    errors: list[str] = []
    for key, expected_value in expected.items():
        if key not in field_map:
            errors.append(f"unknown expected jd_parse field: {key}")
            continue
        actual = field_map[key]
        if key in {"pay_min", "pay_max"}:
            exp_decimal = _optional_decimal(expected_value)
            mismatch = (actual is None) != (exp_decimal is None) or (
                actual is not None and exp_decimal is not None and Decimal(actual) != exp_decimal
            )
            if mismatch:
                errors.append(f"{key}: expected {expected_value}, got {actual}")
        elif actual != expected_value:
            errors.append(f"{key}: expected {expected_value!r}, got {actual!r}")
    return errors


def _parse_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    parsed = parse_iso_or_date(value)
    return parsed.date() if parsed is not None else None


def _dedup_candidate(data: Mapping[str, Any]) -> DedupCandidate:
    return DedupCandidate(
        canonical_url=str(data.get("canonical_url") or ""),
        company=str(data.get("company") or ""),
        role_title=str(data.get("role_title") or ""),
        location=str(data.get("location") or ""),
        posted_at=_parse_date(data.get("posted_at")),
    )


def _evaluate_dedup_case(input_data: Mapping[str, Any], expected: Mapping[str, Any]) -> list[str]:
    candidate_raw = input_data.get("candidate")
    if not isinstance(candidate_raw, Mapping):
        return ["dedup case missing candidate object"]
    existing_raw = input_data.get("existing")
    if not isinstance(existing_raw, Sequence) or isinstance(existing_raw, (str, bytes)):
        return ["dedup case existing must be a list"]
    candidate = _dedup_candidate(candidate_raw)
    existing = [_dedup_candidate(item) for item in existing_raw if isinstance(item, Mapping)]
    decision = evaluate_dedup(candidate, existing)
    errors: list[str] = []
    field_map: dict[str, Any] = {
        "outcome": decision.outcome.value,
        "blocking": decision.blocking,
        "reasons": [reason.value for reason in decision.reasons],
    }
    for key, expected_value in expected.items():
        if key not in field_map:
            errors.append(f"unknown expected dedup field: {key}")
            continue
        actual = field_map[key]
        if key == "reasons":
            if sorted(actual) != sorted(expected_value):
                errors.append(f"{key}: expected {expected_value!r}, got {actual!r}")
        elif actual != expected_value:
            errors.append(f"{key}: expected {expected_value!r}, got {actual!r}")
    return errors


def evaluate_eval_case(
    *,
    name: str,
    kind: str,
    input_data: Mapping[str, Any],
    expected: Mapping[str, Any],
    weights: ScoringWeights | None = None,
) -> EvalResult:
    try:
        if kind == "scoring":
            errors = _evaluate_scoring_case(
                input_data, expected, weights or ScoringWeights.default()
            )
        elif kind == "jd_parse":
            errors = _evaluate_jd_parse_case(input_data, expected)
        elif kind == "dedup":
            errors = _evaluate_dedup_case(input_data, expected)
        else:
            errors = [f"unsupported eval kind: {kind}"]
    except Exception as exc:  # noqa: BLE001 - eval failures are reported, not raised
        errors = [f"evaluator error: {type(exc).__name__}: {exc}"]
    return EvalResult(name=name, kind=kind, passed=not errors, errors=tuple(errors))


__all__ = [
    "SUPPORTED_EVAL_KINDS",
    "EvalResult",
    "evaluate_eval_case",
]
