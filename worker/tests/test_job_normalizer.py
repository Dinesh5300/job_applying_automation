"""Unit tests for deterministic listing normalization (no DB/network)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.services.job_normalizer import (
    parse_pay,
    parse_posted_timestamp,
    parse_role_type,
    strip_html,
)


def test_strip_html_removes_scripts_styles_and_collapses_whitespace() -> None:
    raw = (
        "<div><h2>Robotics Intern</h2>"
        "<script>alert('x')</script>"
        "<p>Work on <b>ROS&nbsp;2</b> &amp; Nav2.</p>"
        "<style>.x{color:red}</style>"
        "<ul><li>SLAM</li><li>Kinematics</li></ul></div>"
    )
    text = strip_html(raw)
    assert "alert" not in text
    assert "color:red" not in text
    assert "Robotics Intern" in text
    assert "ROS 2 & Nav2." in text
    assert "SLAM" in text
    assert "Kinematics" in text
    # Block-level tags become line breaks.
    assert "\n" in text


def test_strip_html_handles_empty_and_none() -> None:
    assert strip_html(None) == ""
    assert strip_html("") == ""
    assert strip_html("   ") == ""


def test_parse_pay_lpa_range() -> None:
    parsed = parse_pay("CTC: 8 - 12 LPA (fixed)")
    assert parsed.pay_min == Decimal("800000")
    assert parsed.pay_max == Decimal("1200000")
    assert parsed.pay_currency == "INR"
    assert parsed.pay_period == "year"
    assert parsed.pay_type == "fixed"
    assert parsed.confidence >= 0.9
    assert "LPA" in (parsed.raw_text or "")


def test_parse_pay_single_lpa() -> None:
    parsed = parse_pay("Compensation: 6.5 LPA")
    assert parsed.pay_min == Decimal("650000")
    assert parsed.pay_max == Decimal("650000")
    assert parsed.pay_currency == "INR"
    assert parsed.pay_period == "year"


def test_parse_pay_inr_monthly_stipend() -> None:
    parsed = parse_pay("Stipend: ₹15,000 per month")
    assert parsed.pay_min == Decimal("15000")
    assert parsed.pay_max == Decimal("15000")
    assert parsed.pay_currency == "INR"
    assert parsed.pay_period == "month"
    assert parsed.pay_type == "fixed"


def test_parse_pay_plain_amount_with_period() -> None:
    parsed = parse_pay("Monthly stipend 25,000 per month")
    assert parsed.pay_min == Decimal("25000")
    assert parsed.pay_currency is None
    assert parsed.pay_period == "month"


def test_parse_pay_usd_currency_not_treated_as_inr() -> None:
    parsed = parse_pay("Salary: $120,000 - $160,000 per year")
    assert parsed.pay_min == Decimal("120000")
    assert parsed.pay_max == Decimal("160000")
    assert parsed.pay_currency == "USD"
    assert parsed.pay_period == "year"


def test_parse_pay_unpaid_and_undisclosed() -> None:
    unpaid = parse_pay("This is an unpaid internship")
    assert unpaid.pay_min == Decimal("0")
    assert unpaid.pay_max == Decimal("0")
    assert unpaid.pay_period == "month"
    assert unpaid.pay_type == "fixed"

    undisclosed = parse_pay("Salary: Competitive")
    assert undisclosed.pay_min is None
    assert undisclosed.pay_max is None
    assert undisclosed.pay_currency is None
    assert undisclosed.pay_period is None
    assert undisclosed.pay_type == "undisclosed"

    missing = parse_pay(None)
    assert missing.pay_type == "undisclosed"
    assert missing.pay_min is None
    assert missing.confidence < 0.5


def test_parse_pay_esop_without_fixed_amount() -> None:
    parsed = parse_pay("Compensation includes ESOP and equity only")
    assert parsed.pay_min is None
    assert parsed.pay_type == "esop"


def test_parse_pay_never_invents_numbers_from_plain_jd() -> None:
    parsed = parse_pay(
        "We are looking for a robotics intern with 2+ years of ROS 2 experience "
        "and 3 projects in SLAM. Office is near metro line 4."
    )
    assert parsed.pay_min is None
    assert parsed.pay_max is None
    assert parsed.pay_type == "undisclosed"


def test_parse_pay_structured_ashby_style() -> None:
    parsed = parse_pay(
        "Compensation: $180K – $250K • Offers Equity",
        structured={
            "min": 180000,
            "max": 250000,
            "currency": "USD",
            "interval": "per-year-salary",
        },
    )
    assert parsed.pay_min == Decimal("180000")
    assert parsed.pay_max == Decimal("250000")
    assert parsed.pay_currency == "USD"
    assert parsed.pay_period == "year"
    assert parsed.pay_type == "fixed"
    assert parsed.confidence >= 0.9


def test_parse_pay_structured_orders_reversed_bounds_and_single_value() -> None:
    reversed_range = parse_pay(
        "", structured={"min": 20000, "max": 10000, "currency": "INR", "interval": "monthly"}
    )
    assert reversed_range.pay_min == Decimal("10000")
    assert reversed_range.pay_max == Decimal("20000")
    assert reversed_range.pay_period == "month"

    single = parse_pay("", structured={"value": 1200000, "currency": "INR", "unitText": "YEAR"})
    assert single.pay_min == Decimal("1200000")
    assert single.pay_max == Decimal("1200000")
    assert single.pay_period == "year"


def test_parse_pay_structured_falls_back_to_text_for_unknown_interval() -> None:
    parsed = parse_pay(
        "Stipend ₹20,000 per month",
        structured={"min": 20000, "max": 20000, "currency": "INR", "interval": "weird"},
    )
    assert parsed.pay_period == "month"
    assert parsed.pay_currency == "INR"


@pytest.mark.parametrize(
    ("text", "hint", "expected"),
    [
        ("Robotics Software Intern", None, "internship"),
        ("Firmware Internship 2027", None, "internship"),
        ("Embedded Engineer", "Internship", "internship"),
        ("Graduate Software Engineer", None, "full_time"),
        ("Software Engineer", "Full-time", "full_time"),
        ("Robotics Engineer", "FullTime", "full_time"),
        ("Systems Engineer", None, "unknown"),
        ("Mechanical Designer", "Contract", "unknown"),
        ("Robotics Intern", "Full-time", "internship"),
    ],
)
def test_parse_role_type(text: str, hint: str | None, expected: str) -> None:
    assert parse_role_type(text, hint=hint) == expected


def test_parse_posted_timestamp_iso_and_epoch() -> None:
    dt, uncertain = parse_posted_timestamp("2027-01-01T12:30:00Z")
    assert dt == datetime(2027, 1, 1, 12, 30, tzinfo=UTC)
    assert uncertain is False

    offset_dt, offset_uncertain = parse_posted_timestamp("2027-01-01T17:30:00+05:30")
    assert offset_dt == datetime(2027, 1, 1, 12, 0, tzinfo=UTC)
    assert offset_uncertain is False

    # Lever uses epoch milliseconds.
    epoch_ms, epoch_uncertain = parse_posted_timestamp(1798776000000)
    assert epoch_ms == datetime(2027, 1, 1, 4, 0, tzinfo=UTC)
    assert epoch_uncertain is False

    # Date-only strings are flagged uncertain (no time-of-day).
    date_only, date_uncertain = parse_posted_timestamp("2027-01-01")
    assert date_only == datetime(2027, 1, 1, tzinfo=UTC)
    assert date_uncertain is True


def test_parse_posted_timestamp_invalid_values() -> None:
    for value in (None, "", "not-a-date", [], True):
        dt, uncertain = parse_posted_timestamp(value)
        assert dt is None
        assert uncertain is True
