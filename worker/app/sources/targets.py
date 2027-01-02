"""Scout target parsing from SCOUT_TARGETS (JSON list in env/.env)."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

SUPPORTED_PLATFORMS = ("greenhouse", "lever", "ashby", "careers")
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


@dataclass(frozen=True)
class ScoutTarget:
    platform: str
    token: str = ""
    url: str = ""
    company: str = ""

    @property
    def target_key(self) -> str:
        if self.platform == "careers":
            return f"careers:{self.url}"
        return f"{self.platform}:{self.token}"

    @property
    def agent_name(self) -> str:
        return "scout_careers" if self.platform == "careers" else "scout_bulk"

    @property
    def display_company(self) -> str:
        return self.company.strip() or self.token

    def to_payload(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "token": self.token,
            "url": self.url,
            "company": self.company,
            "target_key": self.target_key,
        }

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> ScoutTarget:
        platform = str(payload.get("platform", "")).strip().lower()
        token = str(
            payload.get("token") or payload.get("board") or payload.get("site") or ""
        ).strip()
        url = str(payload.get("url") or "").strip()
        company = str(payload.get("company") or "").strip()
        return _validate_target(platform, token, url, company)


def _validate_target(platform: str, token: str, url: str, company: str) -> ScoutTarget:
    if platform not in SUPPORTED_PLATFORMS:
        raise ValueError(f"unsupported scout platform: {platform!r}")
    if platform == "careers":
        if not url.startswith(("http://", "https://")):
            raise ValueError("careers target requires an http(s) url")
        if not company:
            raise ValueError("careers target requires company")
        return ScoutTarget(platform=platform, url=url, company=company)
    if not token or not _TOKEN_RE.fullmatch(token):
        raise ValueError(f"{platform} target requires a valid board/site token")
    return ScoutTarget(platform=platform, token=token, company=company or token)


def parse_scout_targets(raw: str | None) -> list[ScoutTarget]:
    """Parse SCOUT_TARGETS JSON into validated targets. Empty means no targets."""
    if raw is None or not raw.strip():
        return []
    try:
        decoded: Any = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("SCOUT_TARGETS must be a JSON list") from exc
    if not isinstance(decoded, list):
        raise ValueError("SCOUT_TARGETS must be a JSON list")
    targets: list[ScoutTarget] = []
    seen: set[str] = set()
    for index, item in enumerate(decoded):
        if not isinstance(item, Mapping):
            raise ValueError(f"SCOUT_TARGETS[{index}] must be an object")
        platform = str(item.get("platform", "")).strip().lower()
        token = str(item.get("token") or item.get("board") or item.get("site") or "").strip()
        url = str(item.get("url") or "").strip()
        company = str(item.get("company") or "").strip()
        target = _validate_target(platform, token, url, company)
        if target.target_key in seen:
            continue
        seen.add(target.target_key)
        targets.append(target)
    return targets


__all__ = ["SUPPORTED_PLATFORMS", "ScoutTarget", "parse_scout_targets"]
