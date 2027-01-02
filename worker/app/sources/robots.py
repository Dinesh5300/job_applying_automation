"""robots.txt checks (fail closed) with a short-lived per-host cache."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from app.sources.http import HttpFetcher

logger = logging.getLogger("app.sources.robots")


@dataclass(frozen=True)
class RobotsDecision:
    allowed: bool
    robots_url: str
    http_status: int | None
    checked_at: datetime
    crawl_delay_seconds: float | None = None
    reason: str = ""


@dataclass(frozen=True)
class _CachedRobots:
    parser: RobotFileParser | None
    http_status: int | None
    crawl_delay_seconds: float | None
    fetched_at: datetime
    reason: str


def robots_url_for(url: str) -> str:
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"invalid URL for robots check: {url!r}")
    return f"{parsed.scheme}://{parsed.netloc}/robots.txt"


class RobotsChecker:
    """Fetch and enforce robots.txt; unavailable/non-200 robots.txt fails closed."""

    def __init__(
        self,
        fetcher: HttpFetcher,
        *,
        user_agent: str,
        now_fn: Callable[[], datetime] | None = None,
        cache_seconds: int = 3600,
    ) -> None:
        self._fetcher = fetcher
        self._user_agent = user_agent
        self._now_fn = now_fn or (lambda: datetime.now(UTC))
        self._cache_seconds = cache_seconds
        self._cache: dict[str, _CachedRobots] = {}

    def _load(self, robots_url: str, now: datetime) -> _CachedRobots:
        cached = self._cache.get(robots_url)
        if cached is not None and now - cached.fetched_at < timedelta(seconds=self._cache_seconds):
            return cached
        try:
            response = self._fetcher.get(robots_url)
        except httpx.HTTPError as exc:
            entry = _CachedRobots(
                parser=None,
                http_status=None,
                crawl_delay_seconds=None,
                fetched_at=now,
                reason=f"robots_fetch_failed:{type(exc).__name__}",
            )
            self._cache[robots_url] = entry
            return entry
        if response.status_code != 200:
            entry = _CachedRobots(
                parser=None,
                http_status=response.status_code,
                crawl_delay_seconds=None,
                fetched_at=now,
                reason=f"robots_http_{response.status_code}",
            )
            self._cache[robots_url] = entry
            return entry
        parser = RobotFileParser()
        parser.set_url(robots_url)
        parser.parse(response.text.splitlines())
        delay = parser.crawl_delay(self._user_agent)
        if delay is None:
            delay = parser.crawl_delay("*")
        entry = _CachedRobots(
            parser=parser,
            http_status=response.status_code,
            crawl_delay_seconds=float(delay) if delay is not None else None,
            fetched_at=now,
            reason="",
        )
        self._cache[robots_url] = entry
        return entry

    def check(
        self, robots_url: str, target_url: str, *, now: datetime | None = None
    ) -> RobotsDecision:
        moment = now or self._now_fn()
        entry = self._load(robots_url, moment)
        if entry.parser is None:
            logger.info(
                "robots.txt unavailable for %s (%s); failing closed", robots_url, entry.reason
            )
            return RobotsDecision(
                allowed=False,
                robots_url=robots_url,
                http_status=entry.http_status,
                checked_at=moment,
                reason=entry.reason,
            )
        allowed = entry.parser.can_fetch(self._user_agent, target_url)
        return RobotsDecision(
            allowed=allowed,
            robots_url=robots_url,
            http_status=entry.http_status,
            checked_at=moment,
            crawl_delay_seconds=entry.crawl_delay_seconds,
            reason="" if allowed else "robots_disallowed",
        )


__all__ = ["RobotsChecker", "RobotsDecision", "robots_url_for"]
