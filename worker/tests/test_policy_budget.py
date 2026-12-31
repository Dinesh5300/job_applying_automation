"""LLM cost-cap and IST-day boundary tests."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.policy import (
    BudgetLevel,
    PolicyEngine,
    SafetyConfig,
    evaluate_llm_budget,
    ist_day_bounds_utc,
)


def test_ist_day_bounds_just_before_midnight() -> None:
    # 2026-12-31 18:29 UTC == 2026-12-31 23:59 IST
    start, end = ist_day_bounds_utc(datetime(2026, 12, 31, 18, 29, tzinfo=UTC))
    assert start == datetime(2026, 12, 30, 18, 30, tzinfo=UTC)
    assert end == datetime(2026, 12, 31, 18, 30, tzinfo=UTC)


def test_ist_day_bounds_at_midnight_rolls_over() -> None:
    # 2026-12-31 18:30 UTC == 2027-01-01 00:00 IST
    start, end = ist_day_bounds_utc(datetime(2026, 12, 31, 18, 30, tzinfo=UTC))
    assert start == datetime(2026, 12, 31, 18, 30, tzinfo=UTC)
    assert end == datetime(2027, 1, 1, 18, 30, tzinfo=UTC)


def test_ist_day_bounds_accepts_other_timezones() -> None:
    # 2026-12-31 23:00 IST expressed as UTC+0 -> 17:30 UTC
    start, end = ist_day_bounds_utc(datetime(2026, 12, 31, 17, 30, tzinfo=UTC))
    assert start == datetime(2026, 12, 30, 18, 30, tzinfo=UTC)
    assert end == datetime(2026, 12, 31, 18, 30, tzinfo=UTC)


def test_ist_day_bounds_requires_timezone_aware_datetime() -> None:
    with pytest.raises(ValueError):
        ist_day_bounds_utc(datetime(2026, 12, 31, 18, 0))


def test_budget_ok_below_80_percent() -> None:
    decision = evaluate_llm_budget(Decimal("1.00"), Decimal("2.00"))
    assert decision.level is BudgetLevel.OK
    assert decision.llm_call_allowed is True
    assert decision.alert_required is False
    assert decision.ratio == Decimal("0.5")


def test_budget_alert_at_80_percent() -> None:
    decision = evaluate_llm_budget(Decimal("1.60"), Decimal("2.00"))
    assert decision.level is BudgetLevel.ALERT
    assert decision.llm_call_allowed is True
    assert decision.alert_required is True


def test_budget_hard_stop_at_100_percent() -> None:
    decision = evaluate_llm_budget(Decimal("2.00"), Decimal("2.00"))
    assert decision.level is BudgetLevel.HARD_STOP
    assert decision.llm_call_allowed is False
    assert decision.alert_required is True


def test_budget_hard_stop_above_100_percent() -> None:
    decision = evaluate_llm_budget(Decimal("2.01"), Decimal("2.00"))
    assert decision.level is BudgetLevel.HARD_STOP
    assert decision.llm_call_allowed is False


def test_zero_cap_is_always_hard_stop() -> None:
    for spent in ("0", "0.01"):
        decision = evaluate_llm_budget(spent, 0)
        assert decision.level is BudgetLevel.HARD_STOP
        assert decision.llm_call_allowed is False
        assert decision.alert_required is True


def test_budget_rejects_invalid_inputs() -> None:
    with pytest.raises(ValueError):
        evaluate_llm_budget(-1, 2)
    with pytest.raises(ValueError):
        evaluate_llm_budget(1, -2)
    with pytest.raises(ValueError):
        evaluate_llm_budget(1, 2, alert_ratio=0)
    with pytest.raises(ValueError):
        evaluate_llm_budget(1, 2, alert_ratio="1.5")
    with pytest.raises(ValueError):
        evaluate_llm_budget(True, 2)  # type: ignore[arg-type]


def test_engine_uses_configured_daily_cap() -> None:
    policy = PolicyEngine(SafetyConfig(daily_llm_cost_cap_usd=Decimal("5")))
    assert policy.evaluate_llm_budget("3.99").level is BudgetLevel.OK
    at_alert = policy.evaluate_llm_budget("4.00")
    assert at_alert.level is BudgetLevel.ALERT
    assert policy.evaluate_llm_budget("5.00").level is BudgetLevel.HARD_STOP
