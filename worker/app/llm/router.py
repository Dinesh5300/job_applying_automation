"""LLM router: cheap/strong tiers, IST-day cost cap, and usage logging.

Every call logs tokens and USD cost to ``llm_usage``. The router enforces the
daily cap before each call using ``PolicyEngine.evaluate_llm_budget``:
alert at 80%, hard stop at 100% (and a zero cap always stops).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from decimal import Decimal

from job_db.models import LlmUsage
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.llm.pricing import DEFAULT_PRICING, ModelPricing
from app.llm.providers import GeminiProvider
from app.llm.types import (
    LlmBudgetExceededError,
    LlmConfigurationError,
    LlmNotConfiguredError,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    LlmTier,
)
from app.policy.budget import IST, BudgetDecision, ist_day_bounds_utc
from app.policy.engine import PolicyEngine

logger = logging.getLogger("app.llm.router")


class LlmRouter:
    """Provider-agnostic router bound to one DB session and Settings."""

    def __init__(
        self,
        session: Session,
        settings: Settings,
        provider: LlmProvider | None = None,
        *,
        pricing: Mapping[str, ModelPricing] | None = None,
        policy: PolicyEngine | None = None,
        notifier: Callable[[str], None] | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        if provider is not None:
            self.provider: LlmProvider | None = provider
        elif settings.llm_configured:
            self.provider = GeminiProvider(
                settings.gemini_api_key, timeout_seconds=settings.llm_timeout_seconds
            )
        else:
            self.provider = None
        self.pricing: dict[str, ModelPricing] = dict(DEFAULT_PRICING)
        if pricing:
            self.pricing.update(pricing)
        self.policy = policy or PolicyEngine(settings.to_safety_config())
        self.notifier = notifier
        self._now = now or (lambda: datetime.now(UTC))
        self._alerted_date: date | None = None

    @property
    def is_configured(self) -> bool:
        return self.provider is not None

    def ensure_configured(self) -> None:
        if self.provider is None:
            raise LlmNotConfiguredError(
                "LLM provider is not configured; set GEMINI_API_KEY on the backend"
            )

    def model_for_tier(self, tier: LlmTier | str) -> str:
        normalized = LlmTier(tier)
        model = (
            self.settings.llm_cheap_model
            if normalized is LlmTier.CHEAP
            else self.settings.llm_strong_model
        )
        model = model.strip()
        if not model:
            raise LlmConfigurationError(f"no model configured for tier {normalized.value}")
        return model

    def pricing_for(self, model: str) -> ModelPricing:
        pricing = self.pricing.get(model)
        if pricing is None:
            raise LlmConfigurationError(
                f"no pricing registered for model {model!r}; refusing to call an unpriced model"
            )
        return pricing

    def today_spend_usd(self, now_utc: datetime | None = None) -> Decimal:
        moment = now_utc or self._now()
        if moment.tzinfo is None or moment.utcoffset() is None:
            raise ValueError("now_utc must be timezone-aware")
        start, end = ist_day_bounds_utc(moment)
        value = self.session.execute(
            select(func.coalesce(func.sum(LlmUsage.cost_usd), 0)).where(
                LlmUsage.occurred_at >= start,
                LlmUsage.occurred_at < end,
            )
        ).scalar_one()
        return Decimal(str(value)) if value is not None else Decimal("0")

    def _maybe_alert(self, decision: BudgetDecision, now_utc: datetime) -> None:
        current_ist_date = now_utc.astimezone(IST).date()
        logger.warning(
            "LLM daily cost alert: spent %s USD of %s USD cap (%s)",
            decision.spent_usd,
            decision.cap_usd,
            decision.reason,
        )
        if self._alerted_date == current_ist_date:
            return
        self._alerted_date = current_ist_date
        if self.notifier is not None:
            self.notifier(
                f"LLM daily cost alert: spent ${decision.spent_usd} of ${decision.cap_usd} cap"
            )

    def generate(self, request: LlmRequest) -> LlmResponse:
        self.ensure_configured()
        provider = self.provider
        assert provider is not None
        now = self._now()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("router clock must return a timezone-aware UTC datetime")

        decision = self.policy.evaluate_llm_budget(self.today_spend_usd(now))
        if not decision.llm_call_allowed:
            logger.warning("LLM call refused: %s", decision.reason)
            raise LlmBudgetExceededError(decision)
        if decision.alert_required:
            self._maybe_alert(decision, now)

        tier = LlmTier(request.tier)
        model = self.model_for_tier(tier)
        pricing = self.pricing_for(model)

        started = time.perf_counter()
        result = provider.generate(
            model=model,
            system=request.system,
            prompt=request.prompt,
            response_schema=request.response_schema,
            temperature=request.temperature,
            max_output_tokens=request.max_output_tokens,
        )
        latency_ms = int((time.perf_counter() - started) * 1000)
        cost_usd = pricing.estimate_cost(result.prompt_tokens, result.completion_tokens)

        usage = LlmUsage(
            agent_run_id=request.agent_run_id,
            occurred_at=now,
            tier=tier.value,
            model=model,
            purpose=request.purpose,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            request_id=result.request_id,
        )
        self.session.add(usage)
        self.session.flush()

        return LlmResponse(
            text=result.text,
            tier=tier,
            model=model,
            purpose=request.purpose,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            cost_usd=cost_usd,
            request_id=result.request_id,
            budget=decision,
        )
