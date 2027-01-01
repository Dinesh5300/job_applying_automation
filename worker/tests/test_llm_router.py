"""Integration tests for the LLM router: tiers, pricing, daily cap, usage logs."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from job_db.models import LlmUsage
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import Settings
from app.llm.router import LlmRouter
from app.llm.types import (
    LlmBudgetExceededError,
    LlmConfigurationError,
    LlmNotConfiguredError,
    LlmRequest,
)
from app.policy.budget import BudgetLevel
from tests.phase2_helpers import FakeProvider

pytestmark = pytest.mark.integration

FIXED_NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


def _settings(**overrides: object) -> Settings:
    values: dict[str, object] = {"_env_file": None}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def _usage(
    *,
    occurred_at: datetime,
    cost_usd: str,
    purpose: str = "seed",
    tier: str = "strong",
) -> LlmUsage:
    return LlmUsage(
        occurred_at=occurred_at,
        tier=tier,
        model="gemini-2.5-pro",
        purpose=purpose,
        prompt_tokens=1,
        completion_tokens=1,
        cost_usd=Decimal(cost_usd),
    )


def test_router_selects_tiers_and_logs_llm_usage(db_session: Session) -> None:
    provider = FakeProvider(default_text="ok", prompt_tokens=200, completion_tokens=120)
    router = LlmRouter(
        db_session,
        _settings(gemini_api_key="test-key"),
        provider=provider,
        now=lambda: FIXED_NOW,
    )
    cheap = router.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="parse jd"))
    strong = router.generate(LlmRequest(tier="strong", purpose="tailoring", prompt="write bullets"))
    assert cheap.model == "gemini-2.5-flash-lite"
    assert cheap.tier.value == "cheap"
    assert cheap.cost_usd == Decimal("0.000068")
    assert cheap.budget.level is BudgetLevel.OK
    assert strong.model == "gemini-2.5-pro"
    assert strong.tier.value == "strong"
    assert strong.cost_usd == Decimal("0.001450")
    assert [call.model for call in provider.calls] == [
        "gemini-2.5-flash-lite",
        "gemini-2.5-pro",
    ]

    rows = db_session.scalars(select(LlmUsage).order_by(LlmUsage.id)).all()
    assert len(rows) == 2
    for row in rows:
        db_session.refresh(row)
    assert [row.tier for row in rows] == ["cheap", "strong"]
    assert [row.model for row in rows] == ["gemini-2.5-flash-lite", "gemini-2.5-pro"]
    assert [row.purpose for row in rows] == ["jd_parse", "tailoring"]
    assert [row.total_tokens for row in rows] == [320, 320]
    assert rows[0].cost_usd == Decimal("0.000068")
    assert rows[1].cost_usd == Decimal("0.001450")
    assert rows[0].request_id == "fake-request-0"
    assert rows[1].request_id == "fake-request-1"
    assert all(row.latency_ms is not None and row.latency_ms >= 0 for row in rows)
    assert all(row.occurred_at == FIXED_NOW for row in rows)


def test_router_requires_provider_and_priced_model(db_session: Session) -> None:
    unconfigured = LlmRouter(db_session, _settings(gemini_api_key=""))
    assert unconfigured.is_configured is False
    with pytest.raises(LlmNotConfiguredError):
        unconfigured.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="x"))

    provider = FakeProvider(default_text="ok")
    unpriced = LlmRouter(
        db_session,
        _settings(gemini_api_key="test-key", llm_cheap_model="gemini-unpriced"),
        provider=provider,
    )
    with pytest.raises(LlmConfigurationError):
        unpriced.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="x"))
    assert provider.calls == []
    assert db_session.scalar(select(func.count(LlmUsage.id))) == 0


def test_router_alerts_at_80_percent_and_hard_stops_at_cap(db_session: Session) -> None:
    alerts: list[str] = []
    db_session.add(_usage(occurred_at=FIXED_NOW, cost_usd="1.60"))
    db_session.flush()
    provider = FakeProvider(default_text="ok")
    settings = _settings(gemini_api_key="test-key", daily_llm_cost_cap_usd="2")
    router = LlmRouter(
        db_session,
        settings,
        provider=provider,
        notifier=alerts.append,
        now=lambda: FIXED_NOW,
    )
    assert router.today_spend_usd() == Decimal("1.600000")

    first = router.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="one"))
    assert first.budget.level is BudgetLevel.ALERT
    assert first.budget.alert_required is True
    assert first.budget.llm_call_allowed is True
    assert len(alerts) == 1
    assert "LLM daily cost alert" in alerts[0]

    # SameIST day: alert logged but notifier not spammed again.
    second = router.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="two"))
    assert second.budget.level is BudgetLevel.ALERT
    assert len(alerts) == 1
    assert len(provider.calls) == 2

    db_session.add(_usage(occurred_at=FIXED_NOW, cost_usd="0.50"))
    db_session.flush()
    spent_before = db_session.scalar(select(func.count(LlmUsage.id)))
    with pytest.raises(LlmBudgetExceededError) as exc_info:
        router.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="three"))
    assert exc_info.value.decision.level is BudgetLevel.HARD_STOP
    assert exc_info.value.decision.llm_call_allowed is False
    assert len(provider.calls) == 2  # blocked before provider call
    assert db_session.scalar(select(func.count(LlmUsage.id))) == spent_before


def test_router_zero_cap_is_hard_stop(db_session: Session) -> None:
    provider = FakeProvider(default_text="ok")
    router = LlmRouter(
        db_session,
        _settings(gemini_api_key="test-key", daily_llm_cost_cap_usd="0"),
        provider=provider,
        now=lambda: FIXED_NOW,
    )
    with pytest.raises(LlmBudgetExceededError):
        router.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="x"))
    assert provider.calls == []


def test_router_daily_cap_resets_at_ist_midnight(db_session: Session) -> None:
    # 2027-01-02 00:00 UTC == 2027-01-02 05:30 IST.
    now = datetime(2027, 1, 2, 0, 0, tzinfo=UTC)
    prior_ist_day = datetime(2027, 1, 1, 18, 0, tzinfo=UTC)  # Jan 1 23:30 IST
    ist_day_start = datetime(2027, 1, 1, 18, 30, tzinfo=UTC)  # Jan 2 00:00 IST
    later = datetime(2027, 1, 1, 19, 0, tzinfo=UTC)  # Jan 2 00:30 IST
    db_session.add_all(
        [
            _usage(occurred_at=prior_ist_day, cost_usd="1.90"),
            _usage(occurred_at=ist_day_start, cost_usd="0.50"),
            _usage(occurred_at=later, cost_usd="0.25"),
        ]
    )
    db_session.flush()
    router = LlmRouter(
        db_session,
        _settings(gemini_api_key="test-key", daily_llm_cost_cap_usd="2"),
        provider=FakeProvider(default_text="ok"),
        now=lambda: now,
    )
    assert router.today_spend_usd() == Decimal("0.75")
    assert router.today_spend_usd(now) == Decimal("0.75")
    response = router.generate(LlmRequest(tier="cheap", purpose="jd_parse", prompt="x"))
    assert response.budget.level is BudgetLevel.OK
    assert response.budget.spent_usd == Decimal("0.75")

    with pytest.raises(ValueError):
        router.today_spend_usd(datetime(2027, 1, 2, 0, 0))  # naive datetime refused
