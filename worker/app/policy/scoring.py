"""Deterministic job scoring policy (executable truth for the Phase 3 ranker).

Score (0-100) is the weighted sum of five components, each scored 0-100:
  domain 40 + compensation 25 + freshness 15 + location/eligibility 15 + portal 5.

Weights are loaded from the active versioned ``scoring_weights`` row by the
ranker. This module stays pure (no DB/network/env access) so every rule is
unit-testable and reproducible.

Key rules:
  - Unrelated domains (sales, e-commerce web, generic non-engineering ops) are
    hard-rejected: total 0, no tailoring, no alert, no auto-submit eligibility.
  - Compensation uses raw + parsed pay only. Undisclosed pay gets a neutral
    baseline (never a guess). Monthly stipend and annual CTC thresholds are
    compared only after normalizing to a common annualized basis.
  - Freshness uses min(posted_at, first_seen_at); uncertain posted_at is
    flagged in the reasons.
  - auto_submit_eligible is a computed flag only: friendly ATS + no CAPTCHA +
    total >= 70. It never submits anything.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.policy.types import (
    AUTO_SUBMIT_MIN_SCORE,
    TAILOR_MIN_SCORE,
    TELEGRAM_ALERT_MIN_SCORE,
    PortalCapability,
)

WEIGHT_KEYS = ("domain", "compensation", "freshness", "location", "portal")
DEFAULT_WEIGHTS: dict[str, int] = {
    "domain": 40,
    "compensation": 25,
    "freshness": 15,
    "location": 15,
    "portal": 5,
}

DOMAIN_TIER_ROBOTICS = "robotics_autonomy_control"
DOMAIN_TIER_EMBEDDED = "embedded_firmware_linux"
DOMAIN_TIER_EDGE_AI = "edge_ai_cv_simulation"
DOMAIN_TIER_UNRELATED = "unrelated"

# Component scores (0-100) for each domain tier; weights turn them into points.
DOMAIN_TIER_COMPONENT: dict[str, Decimal] = {
    DOMAIN_TIER_ROBOTICS: Decimal("100"),
    DOMAIN_TIER_EMBEDDED: Decimal("80"),
    DOMAIN_TIER_EDGE_AI: Decimal("65"),
    DOMAIN_TIER_UNRELATED: Decimal("0"),
}
DOMAIN_TIER_PRIORITY = (DOMAIN_TIER_ROBOTICS, DOMAIN_TIER_EMBEDDED, DOMAIN_TIER_EDGE_AI)

# Candidate compensation floors (from data/seed/job_preferences.json).
MIN_STIPEND_INR_PER_MONTH = Decimal("10000")
MIN_CTC_INR_PER_YEAR = Decimal("600000")
UNDISCLOSED_COMPENSATION_COMPONENT = Decimal("50")

# Annualization conventions (used only to compare pay periods on one basis).
_PERIOD_ANNUAL_MULTIPLIER: dict[str, Decimal] = {
    "hour": Decimal("2080"),
    "day": Decimal("260"),
    "week": Decimal("52"),
    "month": Decimal("12"),
    "year": Decimal("1"),
}

_ZERO = Decimal("0")
_HUNDRED = Decimal("100")
_TWO = Decimal("2")

# Title-only hard rejects: non-engineering functions, generic non-engineering
# operations, and trades/manufacturing roles that are out of scope even when the
# company builds robots. Checked before any domain keyword matching, because a
# robotics company's JD boilerplate mentions "robots" in every posting.
_HARD_REJECT_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bsales\b",
        r"\bbusiness development\b",
        r"\bmarketing\b",
        r"\baccount executive\b",
        r"\btelecalling\b",
        r"\btelecaller\b",
        r"\bdata entry\b",
        r"\bhuman resources\b",
        r"\bhr\b",
        r"\brecruit(?:er|ment|ing)\b",
        r"\btalent acquisition\b",
        r"\be-?commerce\b",
        r"\bweb developer\b",
        r"\bfront[- ]?end\b",
        r"\bfull[- ]?stack\b",
        r"\bcustomer (?:support|success)\b",
        r"\boperations manager\b",
        r"\bbusiness operations\b",
        r"\bpeople operations\b",
        r"\bcontent writer\b",
        r"\baccountant\b",
        r"\bbookkeep(?:er|ing)\b",
        r"\badmin(?:istrative)? assistant\b",
        # Procurement / supply chain / warehouse / production / trades.
        r"\bprocurement\b",
        r"\bpurchasing\b",
        r"\bbuyer\b",
        r"\bsourcing\b",
        r"\bsourcer\b",
        r"\bsupply chain\b",
        r"\bsupply manager\b",
        r"\bwarehouse\b",
        r"\binventory\b",
        r"\blogistics\b",
        r"\bmaterial handler\b",
        r"\bmaterial coordinator\b",
        r"\bfacilit(?:y|ies)\b",
        r"\bproduction\b",
        r"\bmanufacturing\b",
        r"\btechnicians?\b",
        r"\boperators?\b",
        r"\bwelder\b",
        r"\bwelding\b",
        r"\bmachinist\b",
        r"\bcnc\b",
        r"\bfabricator\b",
        r"\bpaint blast\b",
        r"\bplasma\b",
        r"\bgrinding\b",
        r"\bfinishing\b",
        r"\bndt\b",
        r"\bnde\b",
        r"\binspector\b",
        r"\bcwi\b",
        r"\bquality\b",
        r"\bmaintenance\b",
        r"\bfield (?:service|install)\b",
        r"\bpilot\b",
        # Corporate / legal / finance / people / admin roles.
        r"\bcompliance\b",
        r"\blegal\b",
        r"\bcounsel\b",
        r"\battorney\b",
        r"\bparalegal\b",
        r"\bfinanc(?:e|ial)\b",
        r"\baccounting\b",
        r"\baccounts? payable\b",
        r"\baccounts? receivable\b",
        r"\bpayroll\b",
        r"\btax\b",
        r"\btreasury\b",
        r"\bauditor?\b",
        r"\bbilling\b",
        r"\bfinancial controller\b",
        r"\bbudget\b",
        r"\bpeople\b",
        r"\bstaffing\b",
        r"\buniversity relations\b",
        r"\bemployee relations\b",
        r"\blearning & development\b",
        # Marketing / communications / commercial / customer-facing.
        r"\bbrand\b",
        r"\bcommunications?\b",
        r"\bcontent\b",
        r"\bsocial media\b",
        r"\bwriter\b",
        r"\beditor\b",
        r"\bpublic relations\b",
        r"\bevents?\b",
        r"\bpartnerships?\b",
        r"\baccount-based\b",
        r"\baccount manager\b",
        r"\benterprise accounts?\b",
        r"\bgo-to-market\b",
        r"\bgtm\b",
        r"\bcommercial\b",
        r"\bsolutions engineer\b",
        # Generic operations / support / program & product management.
        r"\boperations\b",
        r"\boperational\b",
        r"\bsupport\b",
        r"\bprogram manager\b",
        r"\bproject manager\b",
        r"\bproject lead\b",
        r"\bprogram engineering manager\b",
        r"\btechnical program\b",
        r"\bchief of staff\b",
        r"\bproduct (?:manager|management|lead|owner)\b",
        # Design / UX / security / IT / coordination.
        r"\bdesigner\b",
        r"\bdesign manager\b",
        r"\bindustrial design\b",
        r"\bux\b",
        r"\buser experience\b",
        r"\bui\b",
        r"\bclay\b",
        r"\bmodeler\b",
        r"\bexterior\b",
        r"\binterior\b",
        r"\bstorytelling\b",
        r"\bsecurity\b",
        r"\bit\b",
        r"\binformation technology\b",
        r"\benterprise applications\b",
        r"\binfrastructure development manager\b",
        r"\bcoordinator\b",
        r"\bstaging\b",
        r"\benvironment(?:al)?\b",
        r"\bdata collection\b",
        r"\bprocess improvement\b",
        r"\bshift\b",
        r"\bsafety lead\b",
        r"\bsafety reporting\b",
        r"\behs\b",
        r"\bset team\b",
        r"\bdata creators?\b",
    )
)

# Seniority gate: the candidate targets internships first, then 2027 new-grad /
# junior roles. Internship titles are exempt (e.g. "Senior Year Intern").
_SENIORITY_PATTERNS: tuple[re.Pattern[str], ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"\bsenior\b",
        r"\bsr\.?\b",
        r"\bstaff\b",
        r"\bprincipal\b",
        r"\blead\b",
        r"\bmanager\b",
        r"\bdirector\b",
        r"\bsupervisor\b",
        r"\bhead of\b",
        r"\bvp\b",
        r"\bvice president\b",
        r"\bchief\b",
        r"\barchitect\b",
        r"\bdistinguished\b",
        r"\bfellow\b",
    )
)
_INTERNSHIP_TITLE_RE = re.compile(
    r"\b(?:intern|interns|internship|internships|co-?op|student worker)\b"
)

# Title patterns used to classify a listing directly. ``robot(?:ic|ics|s)?``
# matches robot / robotic / robotics / robots.
_TIER_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    DOMAIN_TIER_ROBOTICS: tuple(
        re.compile(pattern)
        for pattern in (
            r"\brobot(?:ic|ics|s)?\b",
            r"\bros2?\b",
            r"\bslam\b",
            r"\bnav2\b",
            r"\bautonomy\b",
            r"\bautonomous\b",
            r"\bkinematics\b",
            r"\bmanipulators?\b",
            r"\bmanipulation\b",
            r"\bmotion planning\b",
            r"\bmotion systems?\b",
            r"\bcontrol systems?\b",
            r"\bcontrols? engineer(?:ing)?\b",
            r"\bmechatronics?\b",
            r"\buav\b",
            r"\bdrone\b",
            r"\bguidance,? navigation\b",
            r"\bmobile robot\b",
            r"\bhumanoid\b",
            r"\bactuators?\b",
            r"\bactuation\b",
            r"\bstate estimation\b",
            r"\bsensor fusion\b",
            r"\blocalization\b",
            r"\bwhole[- ]body control\b",
        )
    ),
    DOMAIN_TIER_EMBEDDED: tuple(
        re.compile(pattern)
        for pattern in (
            r"\bembedded\b",
            r"\bfirmware\b",
            r"\bembedded linux\b",
            r"\bmicrocontrollers?\b",
            r"\bmcu\b",
            r"\besp32\b",
            r"\bstm32\b",
            r"\braspberry pi\b",
            r"\brtos\b",
            r"\bbare[- ]metal\b",
            r"\bcan bus\b",
            r"\bi2c\b",
            r"\bspi\b",
            r"\buart\b",
            r"\bpwm\b",
            r"\bdevice drivers?\b",
            r"\biot\b",
            r"\bhardware engineer(?:ing)?\b",
            r"\belectrical engineer(?:ing)?\b",
            r"\belectronics engineer(?:ing)?\b",
            r"\bpcb\b",
            r"\bpcba\b",
            r"\bfpga\b",
            r"\bverilog\b",
            r"\bvhdl\b",
            r"\barm cortex\b",
            r"\bmotor controls?\b",
            r"\bmotor drives?\b",
        )
    ),
    DOMAIN_TIER_EDGE_AI: tuple(
        re.compile(pattern)
        for pattern in (
            r"\bedge ai\b",
            r"\bcomputer vision\b",
            r"\bopencv\b",
            r"\btinyml\b",
            r"\btiny ml\b",
            r"\bdeep learning\b",
            r"\breinforcement learning\b",
            r"\bmachine learning\b",
            r"\bperception\b",
            r"\bdata scien(?:ce|tist)\b",
            r"\bsimulation\b",
            r"\bmatlab\b",
            r"\bsimulink\b",
            r"\bphysics[- ]informed\b",
            r"\bbms\b",
            r"\bbattery management\b",
            r"\bpower electronics\b",
            r"\bdigital twin\b",
        )
    ),
}

# Description fallback is stricter than title matching. Company boilerplate
# ("we build autonomous humanoid robots") must never classify a role by itself,
# so generic words (robot/robotics, autonomy, autonomous, humanoid) and generic
# tool mentions (MATLAB/Simulink/simulation) are excluded here. A role without
# a domain keyword in its title only qualifies when the title names a technical
# family AND the JD carries at least one concrete domain signal.
_STRONG_TIER_PATTERNS: dict[str, tuple[re.Pattern[str], ...]] = {
    DOMAIN_TIER_ROBOTICS: tuple(
        re.compile(pattern)
        for pattern in (
            r"\bros2?\b",
            r"\bslam\b",
            r"\bnav2\b",
            r"\bkinematics\b",
            r"\bmanipulators?\b",
            r"\bmanipulation\b",
            r"\bmotion planning\b",
            r"\bmotion systems?\b",
            r"\bcontrol (?:systems?|theory|algorithms?|engineering)\b",
            r"\bcontrols? engineer(?:ing)?\b",
            r"\bmechatronics?\b",
            r"\buav\b",
            r"\bdrone\b",
            r"\bguidance,? navigation\b",
            r"\bactuators?\b",
            r"\bactuation\b",
            r"\bstate estimation\b",
            r"\bsensor fusion\b",
            r"\blocalization\b",
            r"\bwhole[- ]body control\b",
        )
    ),
    DOMAIN_TIER_EMBEDDED: tuple(
        re.compile(pattern)
        for pattern in (
            r"\bembedded\b",
            r"\bfirmware\b",
            r"\bembedded linux\b",
            r"\bmicrocontrollers?\b",
            r"\bmcu\b",
            r"\besp32\b",
            r"\bstm32\b",
            r"\braspberry pi\b",
            r"\brtos\b",
            r"\bbare[- ]metal\b",
            r"\bcan bus\b",
            r"\bi2c\b",
            r"\bspi\b",
            r"\buart\b",
            r"\bpwm\b",
            r"\bdevice drivers?\b",
            r"\bpcb\b",
            r"\bpcba\b",
            r"\bfpga\b",
            r"\bverilog\b",
            r"\bvhdl\b",
            r"\barm cortex\b",
            r"\bmotor controls?\b",
            r"\bmotor drives?\b",
        )
    ),
    DOMAIN_TIER_EDGE_AI: tuple(
        re.compile(pattern)
        for pattern in (
            r"\bedge ai\b",
            r"\bcomputer vision\b",
            r"\bopencv\b",
            r"\btinyml\b",
            r"\btiny ml\b",
            r"\bdeep learning\b",
            r"\breinforcement learning\b",
            r"\bperception\b",
            r"\bphysics[- ]informed\b",
            r"\bbattery management\b",
            r"\bpower electronics\b",
            r"\bdigital twin\b",
            r"\b(?:3d|sensor|physics|robot) simulation\b",
        )
    ),
}
_FALLBACK_TITLE_FAMILY_RE = re.compile(
    r"\b(?:research(?:er)?|scientist|machine learning|ml|artificial intelligence|ai|"
    r"reinforcement learning|computer vision|perception|data scien(?:ce|tist)|"
    r"hardware|electrical|electronic|mechanical|mechatronic|controls?|automation|"
    r"embedded|firmware|middleware|integration|test|testing|validation|algorithm|"
    r"simulation|systems?|robotics?)\b"
)

_BENGALURU_RE = re.compile(r"\b(?:bengaluru|bangalore|blr)\b")
_INDIA_CITY_RE = re.compile(
    r"\b(?:india|pune|hyderabad|chennai|mumbai|delhi|gurgaon|gurugram|noida|ahmedabad|"
    r"kolkata|jaipur|coimbatore|kochi|trivandrum|thiruvananthapuram|indore|nagpur|"
    r"chandigarh|bhubaneswar|visakhapatnam|vizag)\b"
)
_REMOTE_RE = re.compile(r"\b(?:remote|work from home|wfh|anywhere in india|pan[- ]india)\b")
_PAID_RELOCATION_RE = re.compile(
    r"\b(?:paid relocation|relocation assistance|relocation support|relocation package|"
    r"visa sponsorship|sponsorship available)\b"
)
_NEW_GRAD_RE = re.compile(
    r"\b(?:new grad(?:uate)?|graduate|junior|entry[- ]level|fresher|early career|2027)\b"
)


class ScoringConfigError(ValueError):
    """Raised when scoring weights or inputs are invalid."""


@dataclass(frozen=True)
class ScoringWeights:
    domain: Decimal
    compensation: Decimal
    freshness: Decimal
    location: Decimal
    portal: Decimal

    @classmethod
    def default(cls) -> ScoringWeights:
        return cls(
            domain=Decimal(DEFAULT_WEIGHTS["domain"]),
            compensation=Decimal(DEFAULT_WEIGHTS["compensation"]),
            freshness=Decimal(DEFAULT_WEIGHTS["freshness"]),
            location=Decimal(DEFAULT_WEIGHTS["location"]),
            portal=Decimal(DEFAULT_WEIGHTS["portal"]),
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, object]) -> ScoringWeights:
        values: dict[str, Decimal] = {}
        for key in WEIGHT_KEYS:
            if key not in raw:
                raise ScoringConfigError(f"scoring weights missing key: {key}")
            try:
                value = Decimal(str(raw[key]))
            except (InvalidOperation, ValueError) as exc:
                raise ScoringConfigError(f"scoring weight {key} is not numeric") from exc
            if not value.is_finite() or value < 0:
                raise ScoringConfigError(f"scoring weight {key} must be >= 0")
            values[key] = value
        total = sum(values.values(), _ZERO)
        if total != Decimal("100"):
            raise ScoringConfigError(f"scoring weights must sum to 100 (got {total})")
        return cls(**values)

    def to_mapping(self) -> dict[str, float]:
        return {
            "domain": float(self.domain),
            "compensation": float(self.compensation),
            "freshness": float(self.freshness),
            "location": float(self.location),
            "portal": float(self.portal),
        }


@dataclass(frozen=True)
class CompensationInput:
    pay_type: str = "undisclosed"
    pay_min: Decimal | None = None
    pay_max: Decimal | None = None
    pay_currency: str | None = None
    pay_period: str | None = None
    pay_confidence: float | None = None
    role_type: str = "unknown"


@dataclass(frozen=True)
class ScoringInput:
    title: str
    company: str = ""
    location: str = ""
    remote: bool = False
    description: str = ""
    posted_at: datetime | None = None
    first_seen_at: datetime | None = None
    posted_at_uncertain: bool = False
    role_type: str = "unknown"
    compensation: CompensationInput = field(default_factory=CompensationInput)
    portal_capability: str = PortalCapability.GATED.value
    is_company_direct: bool = False
    has_captcha: bool = False
    now: datetime | None = None


@dataclass(frozen=True)
class ScoreDecision:
    total: Decimal
    domain: Decimal
    compensation: Decimal
    freshness: Decimal
    location: Decimal
    portal: Decimal
    hard_rejected: bool
    domain_tier: str
    tailor_eligible: bool
    alert_required: bool
    auto_submit_eligible: bool
    reasons: dict[str, Any]


def _round2(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _clamp(value: Decimal, low: Decimal = _ZERO, high: Decimal = _HUNDRED) -> Decimal:
    return max(low, min(high, value))


def _coerce_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _normalize_text(text: str) -> str:
    return " ".join(text.casefold().split())


def _matches(patterns: tuple[re.Pattern[str], ...], text: str) -> list[str]:
    hits: list[str] = []
    for pattern in patterns:
        if pattern.search(text):
            label = pattern.pattern.replace(r"\b", "").replace("\\", "")
            hits.append(label)
    return hits


def _match_count(patterns: tuple[re.Pattern[str], ...], text: str) -> int:
    return sum(1 for pattern in patterns if pattern.search(text))


def classify_domain(title: str, description: str = "") -> tuple[str, list[str], list[str]]:
    """Return (tier, title_hits, description_hits).

    Title hard-rejects win first. Next, domain keywords in the title decide the
    tier. Description fallback only applies to a title naming a technical family
    and requires a concrete (non-boilerplate) JD signal.
    """
    title_text = _normalize_text(title)
    desc_text = _normalize_text(description)[:6000]
    if any(pattern.search(title_text) for pattern in _HARD_REJECT_PATTERNS):
        return DOMAIN_TIER_UNRELATED, _matches(_HARD_REJECT_PATTERNS, title_text), []

    title_counts = {
        tier: _match_count(_TIER_PATTERNS[tier], title_text) for tier in DOMAIN_TIER_PRIORITY
    }
    if any(count > 0 for count in title_counts.values()):
        tier = max(
            DOMAIN_TIER_PRIORITY,
            key=lambda name: (title_counts[name], -DOMAIN_TIER_PRIORITY.index(name)),
        )
        return (
            tier,
            _matches(_TIER_PATTERNS[tier], title_text),
            _matches(_TIER_PATTERNS[tier], desc_text),
        )

    if not _FALLBACK_TITLE_FAMILY_RE.search(title_text):
        return DOMAIN_TIER_UNRELATED, [], []

    desc_counts = {
        tier: _match_count(_STRONG_TIER_PATTERNS[tier], desc_text) for tier in DOMAIN_TIER_PRIORITY
    }
    if any(count > 0 for count in desc_counts.values()):
        tier = max(
            DOMAIN_TIER_PRIORITY,
            key=lambda name: (desc_counts[name], -DOMAIN_TIER_PRIORITY.index(name)),
        )
        return tier, [], _matches(_STRONG_TIER_PATTERNS[tier], desc_text)
    return DOMAIN_TIER_UNRELATED, [], []


def _seniority_hits(title: str) -> list[str]:
    title_text = _normalize_text(title)
    if _INTERNSHIP_TITLE_RE.search(title_text):
        return []
    return _matches(_SENIORITY_PATTERNS, title_text)


def _compensation_component(comp: CompensationInput, role_type: str) -> tuple[Decimal, str]:
    pay_type = (comp.pay_type or "undisclosed").strip().lower()
    if pay_type == "undisclosed":
        return UNDISCLOSED_COMPENSATION_COMPONENT, "undisclosed_neutral"
    amounts = [value for value in (comp.pay_min, comp.pay_max) if value is not None]
    if not amounts:
        if pay_type in ("esop", "variable"):
            return Decimal("35"), f"{pay_type}_no_amount"
        return UNDISCLOSED_COMPENSATION_COMPONENT, "no_amount_neutral"
    if comp.pay_currency is None or not comp.pay_currency.strip():
        return UNDISCLOSED_COMPENSATION_COMPONENT, "currency_unknown_neutral"
    currency = comp.pay_currency.strip().upper()
    if currency != "INR":
        return UNDISCLOSED_COMPENSATION_COMPONENT, "non_inr_not_compared_neutral"
    period = (comp.pay_period or "").strip().lower()
    if period not in _PERIOD_ANNUAL_MULTIPLIER:
        return UNDISCLOSED_COMPENSATION_COMPONENT, "period_unknown_neutral"

    amount = (amounts[0] + amounts[1]) / Decimal("2") if len(amounts) == 2 else amounts[0]
    annual = amount * _PERIOD_ANNUAL_MULTIPLIER[period]
    if annual <= _ZERO:
        return _ZERO, "unpaid_or_zero"

    effective_role = (role_type or comp.role_type or "unknown").strip().lower()
    if effective_role == "internship":
        threshold = MIN_STIPEND_INR_PER_MONTH * Decimal("12")
        basis = "internship_stipend"
    elif effective_role == "full_time" or period == "year":
        threshold = MIN_CTC_INR_PER_YEAR
        basis = "full_time_ctc"
    else:
        threshold = MIN_STIPEND_INR_PER_MONTH * Decimal("12")
        basis = "internship_stipend_default"

    ratio = annual / threshold
    if ratio < Decimal("1"):
        raw_score = _clamp(Decimal("60") * ratio)
    else:
        raw_score = _clamp(Decimal("60") + Decimal("40") * min(Decimal("1"), ratio - Decimal("1")))
    if pay_type in ("esop", "variable"):
        raw_score = min(raw_score, Decimal("65"))
        basis = f"{basis}_{pay_type}"

    confidence = (
        Decimal("1")
        if comp.pay_confidence is None
        else _clamp(Decimal(str(comp.pay_confidence)), _ZERO, Decimal("1"))
    )
    blended = (
        UNDISCLOSED_COMPENSATION_COMPONENT
        + (raw_score - UNDISCLOSED_COMPENSATION_COMPONENT) * confidence
    )
    return _round2(_clamp(blended)), basis


def _freshness_component(
    posted_at: datetime | None,
    first_seen_at: datetime | None,
    now: datetime,
) -> tuple[Decimal, str, float | None]:
    posted = _coerce_utc(posted_at)
    seen = _coerce_utc(first_seen_at)
    timestamps = [value for value in (posted, seen) if value is not None]
    reference = min(timestamps) if timestamps else now
    age_seconds = max(0.0, (now - reference).total_seconds())
    age_hours = age_seconds / 3600.0
    if age_seconds <= 2 * 3600:
        component = _HUNDRED
        basis = "under_2h"
    elif age_seconds <= 24 * 3600:
        fraction = (age_seconds - 2 * 3600) / (22 * 3600)
        component = _HUNDRED - Decimal("20") * Decimal(str(fraction))
        basis = "under_24h"
    elif age_seconds <= 7 * 24 * 3600:
        fraction = (age_seconds - 24 * 3600) / (6 * 24 * 3600)
        component = Decimal("80") - Decimal("40") * Decimal(str(fraction))
        basis = "under_7d"
    elif age_seconds <= 30 * 24 * 3600:
        fraction = (age_seconds - 7 * 24 * 3600) / (23 * 24 * 3600)
        component = Decimal("40") - Decimal("30") * Decimal(str(fraction))
        basis = "under_30d"
    else:
        component = _ZERO
        basis = "over_30d"
    return _round2(_clamp(component)), basis, round(age_hours, 2)


def _location_component(text: str, remote: bool) -> tuple[Decimal, str]:
    lowered = _normalize_text(text)
    if _BENGALURU_RE.search(lowered):
        return _HUNDRED, "bengaluru"
    if _REMOTE_RE.search(lowered) or remote:
        if "india" in lowered or "anywhere in india" in lowered or "pan india" in lowered:
            return Decimal("90"), "remote_india"
        if "us" in lowered or "usa" in lowered or "united states" in lowered:
            return Decimal("25"), "remote_outside_india"
        return Decimal("70"), "remote_location_unspecified"
    if _INDIA_CITY_RE.search(lowered):
        return Decimal("80"), "india_other_city"
    if not lowered:
        return Decimal("40"), "location_unknown"
    return Decimal("15"), "outside_india"


def _eligibility_component(title: str, description: str, role_type: str) -> tuple[Decimal, str]:
    effective = (role_type or "unknown").strip().lower()
    combined = f"{title} {description[:3000]}"
    if effective == "internship":
        return _HUNDRED, "internship"
    if effective == "full_time":
        if _NEW_GRAD_RE.search(_normalize_text(combined)):
            return Decimal("85"), "full_time_new_grad"
        return Decimal("40"), "full_time_unspecified"
    if _NEW_GRAD_RE.search(_normalize_text(combined)):
        return Decimal("85"), "role_type_unknown_new_grad"
    return Decimal("50"), "role_type_unknown"


def _portal_component(
    capability: str, *, is_company_direct: bool, has_captcha: bool
) -> tuple[Decimal, str]:
    try:
        normalized = PortalCapability((capability or "").strip().lower())
    except ValueError:
        normalized = PortalCapability.GATED
    if normalized is PortalCapability.FRIENDLY_ATS:
        if has_captcha:
            return _ZERO, "friendly_ats_with_captcha"
        return _HUNDRED, "friendly_ats"
    if is_company_direct:
        return Decimal("80"), "company_direct"
    return Decimal("40"), "gated_or_unknown"


def evaluate_scoring(
    candidate: ScoringInput,
    weights: ScoringWeights | None = None,
    *,
    now: datetime | None = None,
) -> ScoreDecision:
    resolved_weights = weights or ScoringWeights.default()
    moment = _coerce_utc(now or candidate.now) or datetime.now(UTC)

    tier, title_hits, desc_hits = classify_domain(candidate.title, candidate.description)
    domain_rejected = tier == DOMAIN_TIER_UNRELATED
    seniority_hits = [] if domain_rejected else _seniority_hits(candidate.title)
    hard_rejected = domain_rejected or bool(seniority_hits)
    description = candidate.description or ""
    if hard_rejected:
        reasons: dict[str, Any] = {
            "hard_rejected": True,
            "hard_reject_reason": "unrelated_domain" if domain_rejected else "seniority_not_target",
            "domain": {
                "tier": tier,
                "title_hits": title_hits,
                "description_hits": desc_hits,
            },
            "weights": resolved_weights.to_mapping(),
        }
        if seniority_hits:
            reasons["seniority"] = {"title_hits": seniority_hits}
        return ScoreDecision(
            total=_ZERO,
            domain=_ZERO,
            compensation=_ZERO,
            freshness=_ZERO,
            location=_ZERO,
            portal=_ZERO,
            hard_rejected=True,
            domain_tier=tier,
            tailor_eligible=False,
            alert_required=False,
            auto_submit_eligible=False,
            reasons=reasons,
        )

    domain_score = DOMAIN_TIER_COMPONENT[tier]
    comp_score, comp_basis = _compensation_component(candidate.compensation, candidate.role_type)
    fresh_score, fresh_basis, age_hours = _freshness_component(
        candidate.posted_at, candidate.first_seen_at, moment
    )
    loc_score, loc_basis = _location_component(candidate.location, candidate.remote)
    combined_desc = f"{description} {candidate.location}"
    elig_score, elig_basis = _eligibility_component(
        candidate.title, combined_desc, candidate.role_type
    )
    location_total = _round2(Decimal("0.7") * loc_score + Decimal("0.3") * elig_score)
    portal_score, portal_basis = _portal_component(
        candidate.portal_capability,
        is_company_direct=candidate.is_company_direct,
        has_captcha=candidate.has_captcha,
    )

    total = (
        resolved_weights.domain * domain_score
        + resolved_weights.compensation * comp_score
        + resolved_weights.freshness * fresh_score
        + resolved_weights.location * location_total
        + resolved_weights.portal * portal_score
    ) / _HUNDRED
    total = _round2(_clamp(total))

    tailor_eligible = total >= TAILOR_MIN_SCORE
    alert_required = total >= TELEGRAM_ALERT_MIN_SCORE
    capability = PortalCapability.FRIENDLY_ATS.value
    auto_submit_eligible = (
        candidate.portal_capability == capability
        and not candidate.has_captcha
        and total >= AUTO_SUBMIT_MIN_SCORE
    )

    reasons = {
        "hard_rejected": False,
        "domain": {
            "tier": tier,
            "score": str(domain_score),
            "title_hits": title_hits,
            "description_hits": desc_hits,
        },
        "compensation": {
            "score": str(comp_score),
            "basis": comp_basis,
            "pay_type": candidate.compensation.pay_type,
            "role_type": candidate.role_type,
        },
        "freshness": {
            "score": str(fresh_score),
            "basis": fresh_basis,
            "age_hours": age_hours,
            "posted_at_uncertain": bool(candidate.posted_at_uncertain),
            "used_posted_at": candidate.posted_at is not None,
        },
        "location": {
            "score": str(location_total),
            "location_component": str(loc_score),
            "eligibility_component": str(elig_score),
            "location_basis": loc_basis,
            "eligibility_basis": elig_basis,
        },
        "portal": {
            "score": str(portal_score),
            "basis": portal_basis,
            "capability": candidate.portal_capability,
            "is_company_direct": bool(candidate.is_company_direct),
            "has_captcha": bool(candidate.has_captcha),
        },
        "weights": resolved_weights.to_mapping(),
    }
    return ScoreDecision(
        total=total,
        domain=domain_score,
        compensation=comp_score,
        freshness=fresh_score,
        location=location_total,
        portal=portal_score,
        hard_rejected=False,
        domain_tier=tier,
        tailor_eligible=tailor_eligible,
        alert_required=alert_required,
        auto_submit_eligible=auto_submit_eligible,
        reasons=reasons,
    )


__all__ = [
    "DEFAULT_WEIGHTS",
    "DOMAIN_TIER_COMPONENT",
    "DOMAIN_TIER_EDGE_AI",
    "DOMAIN_TIER_EMBEDDED",
    "DOMAIN_TIER_PRIORITY",
    "DOMAIN_TIER_ROBOTICS",
    "DOMAIN_TIER_UNRELATED",
    "MIN_CTC_INR_PER_YEAR",
    "MIN_STIPEND_INR_PER_MONTH",
    "UNDISCLOSED_COMPENSATION_COMPONENT",
    "WEIGHT_KEYS",
    "CompensationInput",
    "ScoreDecision",
    "ScoringConfigError",
    "ScoringInput",
    "ScoringWeights",
    "classify_domain",
    "evaluate_scoring",
]
