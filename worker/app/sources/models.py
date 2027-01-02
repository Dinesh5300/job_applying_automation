"""Shared source/listing value types (no DB or network access)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class ScoutListing:
    """Normalized raw listing emitted by a source adapter."""

    platform: str
    external_id: str
    canonical_url: str
    title: str
    company: str
    location: str = ""
    remote: bool = False
    description_text: str = ""
    raw_pay_text: str | None = None
    pay_min: Decimal | None = None
    pay_max: Decimal | None = None
    pay_currency: str | None = None
    pay_period: str | None = None
    pay_type: str = "undisclosed"
    role_type: str = "unknown"
    pay_confidence: float | None = None
    posted_at: datetime | None = None
    posted_at_uncertain: bool = False
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class FetchOutcome:
    not_modified: bool
    http_status: int
    etag: str | None
    last_modified: str | None
    listings: list[ScoutListing]
    latency_ms: int


class SourceFetchError(RuntimeError):
    """A source fetch failed in a way that should fail closed and retry later."""


class SourceParseError(SourceFetchError):
    """A source response could not be parsed as the expected public format."""
