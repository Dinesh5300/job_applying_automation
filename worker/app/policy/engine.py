"""PolicyEngine facade: the single executable entry point for all safety rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from app.policy import budget, dedup, facts, redaction, routing, scoring
from app.policy.budget import BudgetDecision
from app.policy.dedup import DedupCandidate, DedupDecision
from app.policy.facts import (
    BulletClaim,
    ContactGroundingDecision,
    FactEvidence,
    FactGateDecision,
    KeywordReport,
    ReadabilityReport,
)
from app.policy.scoring import ScoreDecision, ScoringInput, ScoringWeights
from app.policy.types import (
    ActorType,
    PolicyDecision,
    SafetyChangeDecision,
    SafetyConfig,
    SubmissionRequest,
)

__all__ = [
    "BudgetDecision",
    "BulletClaim",
    "ContactGroundingDecision",
    "DedupCandidate",
    "DedupDecision",
    "FactEvidence",
    "FactGateDecision",
    "KeywordReport",
    "PolicyEngine",
    "ReadabilityReport",
    "SafetyConfig",
    "ScoreDecision",
    "ScoringInput",
    "ScoringWeights",
]


class PolicyEngine:
    """Stateless policy facade bound to one immutable SafetyConfig."""

    def __init__(self, config: SafetyConfig | None = None) -> None:
        self.config = config or SafetyConfig()

    def evaluate_submission(self, request: SubmissionRequest) -> PolicyDecision:
        return routing.evaluate_submission(request, self.config)

    def evaluate_bullet(
        self,
        bullet: BulletClaim,
        facts_by_id: Mapping[str, FactEvidence],
        *,
        entailment_passed: bool,
    ) -> FactGateDecision:
        return facts.evaluate_bullet_grounding(
            bullet, facts_by_id, entailment_passed=entailment_passed
        )

    def evaluate_keywords(
        self,
        required_keywords: Sequence[str],
        generated_text: str,
        fact_rows: Sequence[FactEvidence],
        *,
        max_density_pct: float = facts.DEFAULT_KEYWORD_DENSITY_CAP_PCT,
    ) -> KeywordReport:
        return facts.evaluate_keywords(
            required_keywords, generated_text, fact_rows, max_density_pct=max_density_pct
        )

    def evaluate_readability(
        self,
        bullets: str | Sequence[str],
        *,
        min_flesch: float = facts.DEFAULT_MIN_FLESCH_READING_EASE,
        max_words_per_bullet: int = facts.DEFAULT_MAX_BULLET_WORDS,
    ) -> ReadabilityReport:
        return facts.evaluate_readability(
            bullets, min_flesch=min_flesch, max_words_per_bullet=max_words_per_bullet
        )

    def evaluate_contact_grounding(
        self, text: str, allowed_values: Sequence[str]
    ) -> ContactGroundingDecision:
        return facts.evaluate_contact_grounding(text, allowed_values)

    def evaluate_dedup(
        self,
        candidate: DedupCandidate,
        existing: Sequence[DedupCandidate],
        *,
        date_window_days: int = dedup.DEFAULT_FUZZY_DATE_WINDOW_DAYS,
        title_similarity_threshold: float = dedup.DEFAULT_TITLE_SIMILARITY_THRESHOLD,
    ) -> DedupDecision:
        return dedup.evaluate_dedup(
            candidate,
            existing,
            date_window_days=date_window_days,
            title_similarity_threshold=title_similarity_threshold,
        )

    def score_job(
        self,
        candidate: ScoringInput,
        weights: ScoringWeights | None = None,
        *,
        now: datetime | None = None,
    ) -> ScoreDecision:
        return scoring.evaluate_scoring(candidate, weights, now=now)

    def evaluate_llm_budget(self, spent_usd: Decimal | int | float | str) -> BudgetDecision:
        return budget.evaluate_llm_budget(spent_usd, self.config.daily_llm_cost_cap_usd)

    def authorize_safety_change(
        self,
        actor_type: ActorType | str,
        setting: str,
        current_value: object,
        new_value: object,
    ) -> SafetyChangeDecision:
        return routing.authorize_safety_change(actor_type, setting, current_value, new_value)

    def redact(self, text: str) -> str:
        return redaction.redact_pii(text)

    def redact_mapping(self, data: Mapping[str, object]) -> dict[str, object]:
        return redaction.redact_mapping(data)

    def ist_day_bounds_utc(self, now_utc: datetime) -> tuple[datetime, datetime]:
        return budget.ist_day_bounds_utc(now_utc)
