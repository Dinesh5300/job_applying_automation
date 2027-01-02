"""Public source adapters, robots.txt checks, and conditional HTTP fetching (Phase 3)."""

from app.sources.adapters import (
    ADAPTERS,
    AshbyAdapter,
    CareersAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    SourceAdapter,
)
from app.sources.http import DEFAULT_USER_AGENT, HttpFetcher
from app.sources.models import FetchOutcome, ScoutListing, SourceFetchError, SourceParseError
from app.sources.robots import RobotsChecker, RobotsDecision
from app.sources.targets import ScoutTarget, parse_scout_targets

__all__ = [
    "ADAPTERS",
    "DEFAULT_USER_AGENT",
    "AshbyAdapter",
    "CareersAdapter",
    "FetchOutcome",
    "GreenhouseAdapter",
    "HttpFetcher",
    "LeverAdapter",
    "RobotsChecker",
    "RobotsDecision",
    "ScoutListing",
    "ScoutTarget",
    "SourceAdapter",
    "SourceFetchError",
    "SourceParseError",
    "get_adapter",
    "parse_scout_targets",
]


def get_adapter(platform: str) -> SourceAdapter:
    try:
        return ADAPTERS[platform.strip().lower()]
    except KeyError:
        raise ValueError(f"unsupported source platform: {platform!r}") from None
