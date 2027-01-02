"""Deterministic listing normalization: HTML sanitizing, pay parsing, role/date helpers.

Public JD text is untrusted data; this module only extracts structured fields and
never follows instructions found inside it.
"""

from __future__ import annotations

import html
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from typing import Any

_BLOCK_TAGS = frozenset(
    {"p", "br", "div", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "section"}
)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "template"})


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _SKIP_TAGS:
            self._skip_depth += 1
        elif tag in _BLOCK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag in _BLOCK_TAGS and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self.parts.append(data)


def strip_html(raw: str | None) -> str:
    """Decode HTML entities, remove tags/scripts, collapse whitespace into lines."""
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    parser = _TextExtractor()
    parser.feed(unescaped)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


_PERIOD_ANNUAL_MULTIPLIER: dict[str, Decimal] = {
    "hour": Decimal("2080"),
    "day": Decimal("260"),
    "week": Decimal("52"),
    "month": Decimal("12"),
    "year": Decimal("1"),
}
_SUFFIX_MULTIPLIER: dict[str, Decimal] = {
    "k": Decimal("1000"),
    "lakh": Decimal("100000"),
    "lakhs": Decimal("100000"),
    "cr": Decimal("10000000"),
    "crore": Decimal("10000000"),
    "crores": Decimal("10000000"),
    "million": Decimal("1000000"),
    "mn": Decimal("1000000"),
}
_STRUCTURED_INTERVALS: dict[str, str] = {
    "per-year-salary": "year",
    "per-year": "year",
    "year": "year",
    "yearly": "year",
    "annual": "year",
    "annually": "year",
    "per-month-salary": "month",
    "per-month": "month",
    "month": "month",
    "monthly": "month",
    "per-week-wage": "week",
    "per-week": "week",
    "week": "week",
    "weekly": "week",
    "per-day-wage": "day",
    "per-day": "day",
    "day": "day",
    "daily": "day",
    "per-hour-wage": "hour",
    "per-hour": "hour",
    "hour": "hour",
    "hourly": "hour",
}


@dataclass(frozen=True)
class ParsedPay:
    raw_text: str | None
    pay_min: Decimal | None
    pay_max: Decimal | None
    pay_currency: str | None
    pay_period: str | None
    pay_type: str
    confidence: float


_UNPAID_RE = re.compile(r"\bunpaid\b|\bno\s+stipend\b|\bwithout\s+stipend\b|\bnot\s+paid\b", re.I)
_UNDISCLOSED_RE = re.compile(
    r"\bcompetitive\s+(?:salary|pay|compensation|stipend|package|ctc)\b"
    r"|\b(?:salary|pay|compensation|stipend|ctc|package)\s*(?:is|:)?\s*"
    r"(?:competitive|negotiable|undisclosed|not disclosed|market rate|industry standard)\b"
    r"|\bas per (?:company|industry) (?:standards?|policy)\b"
    r"|\bnot disclosed\b|\bundisclosed\b|\bnegotiable salary\b",
    re.I,
)
_ESOP_RE = re.compile(r"\b(?:esop|equity|stock options?|stock grant)\b", re.I)
_FIXED_HINT_RE = re.compile(r"\b(?:fixed|base|stipend|salary|ctc|pay)\b", re.I)
_VARIABLE_RE = re.compile(
    r"\b(?:performance[- ]based|variable pay|performance bonus|incentive)\b", re.I
)

_LPA_RANGE_RE = re.compile(
    r"(?P<a>\d+(?:\.\d+)?)\s*(?:-|–|—|to)\s*(?P<b>\d+(?:\.\d+)?)\s*(?:lpa|lakhs?)\b", re.I
)
_LPA_RANGE_BOTH_RE = re.compile(
    r"(?P<a>\d+(?:\.\d+)?)\s*(?:lpa|lakhs?)\s*(?:-|–|—|to)\s*"
    r"(?P<b>\d+(?:\.\d+)?)\s*(?:lpa|lakhs?)\b",
    re.I,
)
_LPA_SINGLE_RE = re.compile(r"(?P<a>\d+(?:\.\d+)?)\s*(?:lpa|lakhs?)\b", re.I)

_CUR = r"(?:₹|rs\.?|inr|\$|usd|€|eur|£|gbp)"
_SUFFIX = r"(?:k|lakhs?|crores?|cr|million|mn)"
_CUR_AMOUNT_RE = re.compile(
    rf"(?P<sym>{_CUR})\s*(?P<a>\d[\d,]*(?:\.\d+)?)\s*(?P<asuf>{_SUFFIX})?"
    rf"(?:\s*(?:-|–|—|to)\s*(?P<sym2>{_CUR})?\s*(?P<b>\d[\d,]*(?:\.\d+)?)\s*(?P<bsuf>{_SUFFIX})?)?",
    re.I,
)
_PLAIN_AMOUNT_RE = re.compile(
    r"(?P<a>\d[\d,]*(?:\.\d+)?)\s*(?P<asuf>k)?\s*"
    r"(?:(?:-|–|—|to)\s*(?P<b>\d[\d,]*(?:\.\d+)?)\s*(?P<bsuf>k)?\s*)?"
    r"(?P<period>per\s*(?:month|year|annum|hour|week|day)|/\s*(?:month|year|hr|hour|week|day))",
    re.I,
)
_PAY_PERIOD_RE = (
    ("year", re.compile(r"\b(?:per annum|annual(?:ly)?|yearly|per year|/year|lpa|ctc)\b", re.I)),
    ("month", re.compile(r"\b(?:per month|monthly|/month|/mo|stipend)\b", re.I)),
    ("hour", re.compile(r"\b(?:per hour|hourly|/hour|/hr|per hr)\b", re.I)),
    ("week", re.compile(r"\b(?:per week|weekly|/week)\b", re.I)),
    ("day", re.compile(r"\b(?:per day|daily|/day)\b", re.I)),
)


def _to_decimal(token: str, suffix: str | None = None) -> Decimal | None:
    cleaned = token.replace(",", "").strip()
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    if suffix:
        multiplier = _SUFFIX_MULTIPLIER.get(suffix.lower())
        if multiplier is not None:
            value *= multiplier
    return value


def _snippet(text: str, start: int, end: int) -> str:
    left = max(0, start - 40)
    right = min(len(text), end + 40)
    snippet = " ".join(text[left:right].split())
    return snippet[:300] or text[:300]


def _detect_currency(text: str) -> str | None:
    lowered = text.casefold()
    if re.search(r"₹|\binr\b|\brs\.?\s*\d|\brupees?\b|\blpa\b|\blakhs?\b", lowered):
        return "INR"
    if re.search(r"\$|\busd\b|\bdollars?\b", lowered):
        return "USD"
    if re.search(r"€|\beur\b|\beuros?\b", lowered):
        return "EUR"
    if re.search(r"£|\bgbp\b|\bpounds?\b", lowered):
        return "GBP"
    return None


def _detect_period(text: str) -> str | None:
    for period, pattern in _PAY_PERIOD_RE:
        if pattern.search(text):
            return period
    return None


def _parse_text_pay(raw: str) -> ParsedPay:
    lowered = raw.casefold()
    currency = _detect_currency(raw)
    period = _detect_period(raw)

    unpaid = _UNPAID_RE.search(raw)
    if unpaid:
        return ParsedPay(
            raw_text=_snippet(raw, unpaid.start(), unpaid.end()),
            pay_min=Decimal("0"),
            pay_max=Decimal("0"),
            pay_currency=currency,
            pay_period="month",
            pay_type="fixed",
            confidence=0.9,
        )

    min_amount: Decimal | None = None
    max_amount: Decimal | None = None
    snippet: str | None = None

    for pattern in (_LPA_RANGE_RE, _LPA_RANGE_BOTH_RE):
        match = pattern.search(raw)
        if match:
            first = _to_decimal(match.group("a"))
            second = _to_decimal(match.group("b"))
            if first is not None and second is not None:
                first *= Decimal("100000")
                second *= Decimal("100000")
                min_amount, max_amount = sorted((first, second))
                currency = currency or "INR"
                period = "year"
                snippet = _snippet(raw, match.start(), match.end())
                break

    if min_amount is None:
        lpa_single = _LPA_SINGLE_RE.search(raw)
        if lpa_single and lpa_single.group("a"):
            value = _to_decimal(lpa_single.group("a"))
            if value is not None:
                value *= Decimal("100000")
                min_amount = max_amount = value
                currency = currency or "INR"
                period = "year"
                snippet = _snippet(raw, lpa_single.start(), lpa_single.end())

    if min_amount is None:
        match = _CUR_AMOUNT_RE.search(raw)
        if match:
            first = _to_decimal(match.group("a"), match.group("asuf"))
            second = (
                _to_decimal(match.group("b"), match.group("bsuf")) if match.group("b") else None
            )
            if first is not None:
                if second is None:
                    min_amount = max_amount = first
                else:
                    min_amount, max_amount = sorted((first, second))
                snippet = _snippet(raw, match.start(), match.end())
                if currency is None:
                    sym = (match.group("sym") or "").casefold()
                    currency = (
                        "INR"
                        if sym in ("₹", "rs", "rs.", "inr")
                        else "USD"
                        if sym in ("$", "usd")
                        else "EUR"
                        if sym in ("€", "eur")
                        else "GBP"
                        if sym in ("£", "gbp")
                        else None
                    )

    if min_amount is None:
        match = _PLAIN_AMOUNT_RE.search(raw)
        if match:
            first = _to_decimal(match.group("a"), match.group("asuf"))
            second = (
                _to_decimal(match.group("b"), match.group("bsuf")) if match.group("b") else None
            )
            if first is not None:
                if second is None:
                    min_amount = max_amount = first
                else:
                    min_amount, max_amount = sorted((first, second))
                snippet = _snippet(raw, match.start(), match.end())
                if period is None:
                    period = _detect_period(match.group("period"))

    if min_amount is not None:
        pay_type = "fixed"
        if _ESOP_RE.search(lowered) and not _FIXED_HINT_RE.search(lowered):
            pay_type = "esop"
        elif _VARIABLE_RE.search(lowered) and not _FIXED_HINT_RE.search(lowered):
            pay_type = "variable"
        confidence = 0.9 if (currency and period) else 0.75 if (currency or period) else 0.55
        return ParsedPay(
            raw_text=snippet,
            pay_min=min_amount,
            pay_max=max_amount,
            pay_currency=currency,
            pay_period=period,
            pay_type=pay_type,
            confidence=confidence,
        )

    undisclosed = _UNDISCLOSED_RE.search(raw)
    if undisclosed:
        return ParsedPay(
            raw_text=_snippet(raw, undisclosed.start(), undisclosed.end()),
            pay_min=None,
            pay_max=None,
            pay_currency=None,
            pay_period=None,
            pay_type="undisclosed",
            confidence=0.7,
        )

    esop = _ESOP_RE.search(lowered)
    if esop and re.search(r"salary|stipend|pay|compensation|ctc|package", lowered):
        return ParsedPay(
            raw_text=_snippet(raw, esop.start(), esop.end()),
            pay_min=None,
            pay_max=None,
            pay_currency=None,
            pay_period=None,
            pay_type="esop",
            confidence=0.5,
        )

    return ParsedPay(
        raw_text=None,
        pay_min=None,
        pay_max=None,
        pay_currency=None,
        pay_period=None,
        pay_type="undisclosed",
        confidence=0.4,
    )


def parse_pay(raw_text: str | None, *, structured: Mapping[str, Any] | None = None) -> ParsedPay:
    """Parse pay from text and/or a structured ATS pay object; never invents numbers."""
    raw = (raw_text or "").strip()
    if structured:
        min_raw = structured.get("min", structured.get("minValue", structured.get("value")))
        max_raw = structured.get("max", structured.get("maxValue", structured.get("value")))
        currency_raw = structured.get("currency")
        interval_raw = structured.get(
            "interval", structured.get("unitText", structured.get("period"))
        )
        first_value = _to_decimal(str(min_raw)) if min_raw is not None else None
        second_value = _to_decimal(str(max_raw)) if max_raw is not None else None
        if first_value is not None or second_value is not None:
            if first_value is not None and second_value is not None:
                low, high = sorted((first_value, second_value))
            else:
                single = first_value if first_value is not None else second_value
                assert single is not None
                low = high = single
            interval_key = str(interval_raw or "").strip().lower()
            period = _STRUCTURED_INTERVALS.get(interval_key)
            if period is None:
                period = _detect_period(raw) if raw else None
            currency = str(currency_raw).strip().upper() if currency_raw else _detect_currency(raw)
            # Structured ATS/JSON-LD salary ranges describe fixed base pay, even when
            # the surrounding text also mentions equity or bonuses.
            pay_type = "fixed"
            confidence = 0.95 if (currency and period) else 0.8 if (currency or period) else 0.6
            return ParsedPay(
                raw_text=(" ".join(raw.split())[:300] or None),
                pay_min=low,
                pay_max=high,
                pay_currency=currency,
                pay_period=period,
                pay_type=pay_type,
                confidence=confidence,
            )
    if not raw:
        return ParsedPay(None, None, None, None, None, "undisclosed", 0.4)
    return _parse_text_pay(raw)


_ROLE_INTERN_RE = re.compile(r"\bintern(?:ship)?\b", re.I)
_ROLE_FULL_TIME_RE = re.compile(
    r"\b(?:full[- ]?time|new grad(?:uate)?|graduate|junior|entry[- ]level|fresher|early career|"
    r"2027|ctc|lpa|per annum)\b",
    re.I,
)


def parse_role_type(text: str, hint: str | None = None) -> str:
    """Return 'internship', 'full_time', or 'unknown' from text + ATS hint."""
    combined = f"{text} {hint or ''}".strip()
    if _ROLE_INTERN_RE.search(combined) or re.search(r"\bintern\b", (hint or ""), re.I):
        return "internship"
    if _ROLE_FULL_TIME_RE.search(combined) or re.search(r"full[- ]?time", (hint or ""), re.I):
        return "full_time"
    return "unknown"


def parse_posted_timestamp(value: Any) -> tuple[datetime | None, bool]:
    """Parse ISO string, datetime, or epoch ms/s into UTC. Returns (dt, uncertain)."""
    if value is None:
        return None, True
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC), False
        return value.astimezone(UTC), False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        if seconds > 10_000_000_000:  # epoch milliseconds (Lever createdAt)
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=UTC), False
        except (OverflowError, OSError, ValueError):
            return None, True
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            return None, True
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", cleaned):
            try:
                parsed_day = datetime.strptime(cleaned, "%Y-%m-%d").replace(tzinfo=UTC)
            except ValueError:
                return None, True
            return parsed_day, True
        normalized = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError:
            return None, True
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC), False
    return None, True


def parse_iso_or_date(value: Any) -> datetime | None:
    """Convenience helper returning only the parsed UTC datetime (or None)."""
    parsed, _ = parse_posted_timestamp(value)
    return parsed


__all__ = [
    "ParsedPay",
    "parse_iso_or_date",
    "parse_pay",
    "parse_posted_timestamp",
    "parse_role_type",
    "strip_html",
]
