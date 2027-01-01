"""Draft models and strict parsing for the package generator."""

from __future__ import annotations

import json
from dataclasses import dataclass


class DraftFormatError(ValueError):
    """Raised when LLM output is not valid draft JSON."""


@dataclass(frozen=True)
class DraftBullet:
    text: str
    fact_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class DraftCoverLetter:
    text: str
    fact_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class PackageDraft:
    bullets: tuple[DraftBullet, ...]
    cover_letter: DraftCoverLetter


def _parse_fact_ids(value: object) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise DraftFormatError("fact_ids must be a list")
    parsed: list[str] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (str, int)):
            raise DraftFormatError("fact_ids entries must be strings or integers")
        fact_id = str(item).strip()
        if not fact_id:
            raise DraftFormatError("fact_ids entries cannot be blank")
        parsed.append(fact_id)
    return tuple(dict.fromkeys(parsed))


def _extract_json_object(raw_text: str) -> dict[str, object]:
    text = raw_text.strip()
    if not text:
        raise DraftFormatError("LLM returned an empty response")
    if text.startswith("```"):
        lines = text.splitlines()
        if lines and lines[0].strip().startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start == -1 or end == -1 or end <= start:
            raise DraftFormatError("LLM response is not valid JSON") from None
        try:
            parsed = json.loads(text[start : end + 1])
        except json.JSONDecodeError:
            raise DraftFormatError("LLM response is not valid JSON") from None
    if not isinstance(parsed, dict):
        raise DraftFormatError("LLM response JSON must be an object")
    return parsed


def parse_package_draft(raw_text: str) -> PackageDraft:
    """Parse structured draft JSON; malformed output raises DraftFormatError."""
    data = _extract_json_object(raw_text)
    raw_bullets = data.get("bullets")
    if not isinstance(raw_bullets, list):
        raise DraftFormatError("draft JSON must contain a 'bullets' list")
    bullets: list[DraftBullet] = []
    for index, item in enumerate(raw_bullets):
        if not isinstance(item, dict):
            raise DraftFormatError(f"bullet {index} must be an object")
        text = item.get("text")
        if not isinstance(text, str):
            raise DraftFormatError(f"bullet {index} text must be a string")
        bullets.append(
            DraftBullet(text=text.strip(), fact_ids=_parse_fact_ids(item.get("fact_ids")))
        )

    raw_cover = data.get("cover_letter")
    if raw_cover is None:
        cover = DraftCoverLetter(text="", fact_ids=())
    elif isinstance(raw_cover, dict):
        cover_text = raw_cover.get("text", "")
        if not isinstance(cover_text, str):
            raise DraftFormatError("cover_letter text must be a string")
        cover = DraftCoverLetter(
            text=cover_text.strip(), fact_ids=_parse_fact_ids(raw_cover.get("fact_ids"))
        )
    else:
        raise DraftFormatError("cover_letter must be an object")

    return PackageDraft(bullets=tuple(bullets), cover_letter=cover)
