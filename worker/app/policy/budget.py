"""LLM cost-cap and IST-day boundary rules.

Daily cap resets at IST midnight (UTC+05:30); all timestamps are stored in UTC.
Alert at 80% of the daily cap, hard stop at 100%.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum

IST = timezone(timedelta(hours=5, minutes=30), name="IST")
DEFAULT_ALERT_RATIO = Decimal("0.8")


class BudgetLevel(StrEnum):
    OK = "ok"
    ALERT = "alert"
    HARD_STOP = "hard_stop"


@dataclass(frozen=True)
class BudgetDecision:
    level: BudgetLevel
    llm_call_allowed: bool
    alert_required: bool
    spent_usd: Decimal
    cap_usd: Decimal
    ratio: Decimal | None
    reason: str


def _to_decimal(value: Decimal | int | float | str, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number, not bool")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} is not a valid decimal: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"{name} must be finite")
    return result


def ist_day_bounds_utc(now_utc: datetime) -> tuple[datetime, datetime]:
    """Return [start, end) UTC bounds for the current IST calendar day."""
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ValueError("now_utc must be timezone-aware")
    local_date = now_utc.astimezone(IST).date()
    start_local = datetime.combine(local_date, time.min, tzinfo=IST)
    end_local = start_local + timedelta(days=1)
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def evaluate_llm_budget(
    spent_usd: Decimal | int | float | str,
    cap_usd: Decimal | int | float | str,
    *,
    alert_ratio: Decimal | float | str = DEFAULT_ALERT_RATIO,
) -> BudgetDecision:
    spent = _to_decimal(spent_usd, "spent_usd")
    cap = _to_decimal(cap_usd, "cap_usd")
    ratio_threshold = _to_decimal(alert_ratio, "alert_ratio")
    if spent < 0:
        raise ValueError("spent_usd must be >= 0")
    if cap < 0:
        raise ValueError("cap_usd must be >= 0")
    if not (Decimal("0") < ratio_threshold <= Decimal("1")):
        raise ValueError("alert_ratio must be in (0, 1]")

    if cap == 0:
        return BudgetDecision(
            level=BudgetLevel.HARD_STOP,
            llm_call_allowed=False,
            alert_required=True,
            spent_usd=spent,
            cap_usd=cap,
            ratio=None,
            reason="daily LLM cost cap is 0 (no spend allowed)",
        )

    ratio = spent / cap
    if spent >= cap:
        return BudgetDecision(
            level=BudgetLevel.HARD_STOP,
            llm_call_allowed=False,
            alert_required=True,
            spent_usd=spent,
            cap_usd=cap,
            ratio=ratio,
            reason="daily LLM cost cap reached (hard stop)",
        )
    if spent >= cap * ratio_threshold:
        return BudgetDecision(
            level=BudgetLevel.ALERT,
            llm_call_allowed=True,
            alert_required=True,
            spent_usd=spent,
            cap_usd=cap,
            ratio=ratio,
            reason="daily LLM cost at or above alert threshold",
        )
    return BudgetDecision(
        level=BudgetLevel.OK,
        llm_call_allowed=True,
        alert_required=False,
        spent_usd=spent,
        cap_usd=cap,
        ratio=ratio,
        reason="within daily LLM cost cap",
    )
