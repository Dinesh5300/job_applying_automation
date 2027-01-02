"""Small HTTP fetcher wrapper around httpx with an explicit identification UA."""

from __future__ import annotations

from collections.abc import Mapping

import httpx

DEFAULT_USER_AGENT = "job_applying_auto/0.1 (+personal job search)"
_ACCEPT = "application/json, text/html;q=0.9, text/plain;q=0.8, */*;q=0.5"


class HttpFetcher:
    def __init__(
        self,
        client: httpx.Client,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout: float = 20.0,
    ) -> None:
        self._client = client
        self.user_agent = user_agent
        self.timeout = timeout

    def get(self, url: str, *, headers: Mapping[str, str] | None = None) -> httpx.Response:
        merged = {
            "User-Agent": self.user_agent,
            "Accept": _ACCEPT,
            **dict(headers or {}),
        }
        return self._client.get(url, headers=merged, timeout=self.timeout, follow_redirects=True)


__all__ = ["DEFAULT_USER_AGENT", "HttpFetcher"]
