"""Public read-only source adapters: Greenhouse, Lever, Ashby, and direct careers JSON-LD.

No adapter logs in, solves a CAPTCHA, or bypasses an anti-bot gate. Every fetch
is a plain public GET with conditional headers; robots.txt is enforced by the
scout agent before these methods are called.
"""

from __future__ import annotations

import json
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.services.job_normalizer import (
    parse_pay,
    parse_posted_timestamp,
    parse_role_type,
    strip_html,
)
from app.sources.http import HttpFetcher
from app.sources.models import FetchOutcome, ScoutListing, SourceFetchError, SourceParseError
from app.sources.targets import ScoutTarget

GREENHOUSE_ROBOTS_URL = "https://boards-api.greenhouse.io/robots.txt"
LEVER_ROBOTS_URL = "https://api.lever.co/robots.txt"
# api.ashbyhq.com answers 401 for /robots.txt; the public job board host publishes
# the robots policy for Ashby-hosted listings (it allows posting pages, disallows
# /meeting/, /b/ and /api/).
ASHBY_ROBOTS_URL = "https://jobs.ashbyhq.com/robots.txt"


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(value)
    return ""


class SourceAdapter(ABC):
    platform: str = ""
    body_format: str = "json"

    @abstractmethod
    def build_url(self, target: ScoutTarget) -> str:
        raise NotImplementedError

    @abstractmethod
    def robots_url(self, target: ScoutTarget) -> str:
        raise NotImplementedError

    @abstractmethod
    def parse(
        self, payload: Any, target: ScoutTarget, *, fetched_at: datetime
    ) -> list[ScoutListing]:
        raise NotImplementedError

    def fetch(
        self,
        fetcher: HttpFetcher,
        target: ScoutTarget,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        now: datetime,
    ) -> FetchOutcome:
        url = self.build_url(target)
        headers: dict[str, str] = {}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        started = time.perf_counter()
        try:
            response = fetcher.get(url, headers=headers)
        except httpx.HTTPError as exc:
            raise SourceFetchError(f"request failed ({type(exc).__name__})") from None
        latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        if response.status_code == 304:
            return FetchOutcome(
                not_modified=True,
                http_status=304,
                etag=response.headers.get("etag") or etag,
                last_modified=response.headers.get("last-modified") or last_modified,
                listings=[],
                latency_ms=latency_ms,
            )
        if response.status_code != 200:
            raise SourceFetchError(f"HTTP {response.status_code} from {self.platform}")
        if self.body_format == "text":
            payload: Any = response.text
        else:
            try:
                payload = response.json()
            except ValueError:
                raise SourceParseError(f"invalid JSON response from {self.platform}") from None
        listings = self.parse(payload, target, fetched_at=now)
        return FetchOutcome(
            not_modified=False,
            http_status=response.status_code,
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
            listings=listings,
            latency_ms=latency_ms,
        )


class GreenhouseAdapter(SourceAdapter):
    platform = "greenhouse"

    def build_url(self, target: ScoutTarget) -> str:
        return f"https://boards-api.greenhouse.io/v1/boards/{target.token}/jobs?content=true"

    def robots_url(self, target: ScoutTarget) -> str:
        return GREENHOUSE_ROBOTS_URL

    def parse(
        self, payload: Any, target: ScoutTarget, *, fetched_at: datetime
    ) -> list[ScoutListing]:
        body = _as_mapping(payload)
        jobs = body.get("jobs")
        if not isinstance(jobs, list):
            raise SourceParseError("greenhouse response missing jobs list")
        listings: list[ScoutListing] = []
        for raw_job in jobs:
            job = _as_mapping(raw_job)
            external_id = _as_text(job.get("id")).strip()
            title = _as_text(job.get("title")).strip()
            absolute_url = _as_text(job.get("absolute_url")).strip()
            if not external_id or not title or not absolute_url:
                continue
            metadata_raw = job.get("metadata")
            metadata: list[Any] = metadata_raw if isinstance(metadata_raw, list) else []
            employment_type = ""
            work_type = ""
            pay_parts: list[str] = []
            for raw_meta in metadata:
                meta = _as_mapping(raw_meta)
                name = _as_text(meta.get("name")).strip()
                value = meta.get("value")
                if isinstance(value, list):
                    value_text = ", ".join(_as_text(item) for item in value if item is not None)
                else:
                    value_text = _as_text(value)
                if name.casefold() in ("employment type", "commitment"):
                    employment_type = value_text
                elif name.casefold() in ("job type", "workplace type", "remote"):
                    work_type = value_text
                if any(word in name.casefold() for word in ("salary", "pay", "compensation")):
                    pay_parts.append(value_text)
            location = _as_text(_as_mapping(job.get("location")).get("name")).strip()
            description = strip_html(_as_text(job.get("content")))
            pay_text = "\n".join(part for part in [*pay_parts, description] if part)
            parsed_pay = parse_pay(pay_text)
            posted_at, posted_uncertain = parse_posted_timestamp(job.get("first_published"))
            if posted_at is None:
                posted_at, posted_uncertain = parse_posted_timestamp(job.get("updated_at"))
                posted_uncertain = True
            remote = "remote" in location.casefold() or "remote" in work_type.casefold()
            role_type = parse_role_type(title, hint=employment_type)
            listings.append(
                ScoutListing(
                    platform=self.platform,
                    external_id=external_id,
                    canonical_url=absolute_url,
                    title=title,
                    company=_as_text(job.get("company_name")).strip() or target.display_company,
                    location=location,
                    remote=remote,
                    description_text=description,
                    raw_pay_text=parsed_pay.raw_text,
                    pay_min=parsed_pay.pay_min,
                    pay_max=parsed_pay.pay_max,
                    pay_currency=parsed_pay.pay_currency,
                    pay_period=parsed_pay.pay_period,
                    pay_type=parsed_pay.pay_type,
                    role_type=role_type,
                    pay_confidence=parsed_pay.confidence,
                    posted_at=posted_at,
                    posted_at_uncertain=posted_uncertain,
                    details={
                        "board": target.token,
                        "employment_type": employment_type,
                        "workplace_type": work_type,
                        "apply_url": absolute_url,
                        "ats_type": self.platform,
                        "is_company_direct": False,
                        "remote": remote,
                        "fetched_at": fetched_at.isoformat(),
                    },
                )
            )
        return listings


class LeverAdapter(SourceAdapter):
    platform = "lever"

    def build_url(self, target: ScoutTarget) -> str:
        return f"https://api.lever.co/v0/postings/{target.token}?mode=json"

    def robots_url(self, target: ScoutTarget) -> str:
        return LEVER_ROBOTS_URL

    def parse(
        self, payload: Any, target: ScoutTarget, *, fetched_at: datetime
    ) -> list[ScoutListing]:
        if not isinstance(payload, list):
            raise SourceParseError("lever response must be a JSON list")
        listings: list[ScoutListing] = []
        for raw_job in payload:
            job = _as_mapping(raw_job)
            external_id = _as_text(job.get("id")).strip()
            title = _as_text(job.get("text")).strip()
            hosted_url = _as_text(job.get("hostedUrl")).strip()
            if not external_id or not title or not hosted_url:
                continue
            categories = _as_mapping(job.get("categories"))
            location = _as_text(categories.get("location")).strip()
            if not location:
                all_locations = categories.get("allLocations")
                if isinstance(all_locations, list) and all_locations:
                    location = _as_text(all_locations[0]).strip()
            commitment = _as_text(categories.get("commitment")).strip()
            workplace_type = _as_text(job.get("workplaceType")).strip()
            description = (
                _as_text(job.get("descriptionPlain")).strip()
                or strip_html(_as_text(job.get("description")))
                or strip_html(_as_text(job.get("descriptionBody")))
            )
            salary_raw = (
                _as_text(job.get("salaryDescriptionPlain")).strip()
                or strip_html(_as_text(job.get("salaryDescription")))
                or description
            )
            structured = (
                job.get("salaryRange") if isinstance(job.get("salaryRange"), Mapping) else None
            )
            parsed_pay = parse_pay(salary_raw, structured=structured)
            posted_at, posted_uncertain = parse_posted_timestamp(job.get("createdAt"))
            remote = "remote" in location.casefold() or workplace_type.casefold() == "remote"
            role_type = parse_role_type(title, hint=commitment)
            listings.append(
                ScoutListing(
                    platform=self.platform,
                    external_id=external_id,
                    canonical_url=hosted_url,
                    title=title,
                    company=target.display_company,
                    location=location,
                    remote=remote,
                    description_text=description,
                    raw_pay_text=parsed_pay.raw_text,
                    pay_min=parsed_pay.pay_min,
                    pay_max=parsed_pay.pay_max,
                    pay_currency=parsed_pay.pay_currency,
                    pay_period=parsed_pay.pay_period,
                    pay_type=parsed_pay.pay_type,
                    role_type=role_type,
                    pay_confidence=parsed_pay.confidence,
                    posted_at=posted_at,
                    posted_at_uncertain=posted_uncertain,
                    details={
                        "site": target.token,
                        "team": _as_text(categories.get("team")).strip(),
                        "department": _as_text(categories.get("department")).strip(),
                        "commitment": commitment,
                        "workplace_type": workplace_type,
                        "apply_url": _as_text(job.get("applyUrl")).strip() or hosted_url,
                        "ats_type": self.platform,
                        "is_company_direct": False,
                        "remote": remote,
                        "fetched_at": fetched_at.isoformat(),
                    },
                )
            )
        return listings


class AshbyAdapter(SourceAdapter):
    platform = "ashby"

    def build_url(self, target: ScoutTarget) -> str:
        return (
            f"https://api.ashbyhq.com/posting-api/job-board/{target.token}?includeCompensation=true"
        )

    def robots_url(self, target: ScoutTarget) -> str:
        return ASHBY_ROBOTS_URL

    def parse(
        self, payload: Any, target: ScoutTarget, *, fetched_at: datetime
    ) -> list[ScoutListing]:
        body = _as_mapping(payload)
        jobs = body.get("jobs")
        if not isinstance(jobs, list):
            raise SourceParseError("ashby response missing jobs list")
        listings: list[ScoutListing] = []
        for raw_job in jobs:
            job = _as_mapping(raw_job)
            if job.get("isListed") is False:
                continue
            external_id = _as_text(job.get("id")).strip()
            title = _as_text(job.get("title")).strip()
            job_url = _as_text(job.get("jobUrl")).strip()
            if not external_id or not title or not job_url:
                continue
            secondary = job.get("secondaryLocations")
            location_parts: list[str] = []
            primary_location = _as_text(job.get("location")).strip()
            if primary_location:
                location_parts.append(primary_location)
            if isinstance(secondary, list):
                for item in secondary:
                    text = _as_text(_as_mapping(item).get("location")).strip()
                    if text and text not in location_parts:
                        location_parts.append(text)
            if not location_parts:
                address = _as_mapping(_as_mapping(job.get("address")).get("postalAddress"))
                city = _as_text(address.get("addressLocality")).strip()
                region = _as_text(address.get("addressRegion")).strip()
                country = _as_text(address.get("addressCountry")).strip()
                joined = ", ".join(part for part in (city, region, country) if part)
                if joined:
                    location_parts.append(joined)
            location = "; ".join(location_parts)
            employment_type = _as_text(job.get("employmentType")).strip()
            workplace_type = _as_text(job.get("workplaceType")).strip()
            description = _as_text(job.get("descriptionPlain")).strip() or strip_html(
                _as_text(job.get("descriptionHtml"))
            )
            compensation = _as_mapping(job.get("compensation"))
            pay_summary_parts = [
                _as_text(compensation.get("compensationTierSummary")).strip(),
                _as_text(compensation.get("scrapeableCompensationSalarySummary")).strip(),
                _as_text(job.get("compensationTierSummary")).strip(),
            ]
            pay_text = "\n".join(part for part in [*pay_summary_parts, description] if part)
            parsed_pay = parse_pay(pay_text)
            posted_at, posted_uncertain = parse_posted_timestamp(job.get("publishedAt"))
            remote = (
                job.get("isRemote") is True
                or workplace_type.casefold() == "remote"
                or "remote" in location.casefold()
            )
            role_type = parse_role_type(title, hint=employment_type)
            listings.append(
                ScoutListing(
                    platform=self.platform,
                    external_id=external_id,
                    canonical_url=job_url,
                    title=title,
                    company=target.display_company,
                    location=location,
                    remote=remote,
                    description_text=description,
                    raw_pay_text=parsed_pay.raw_text,
                    pay_min=parsed_pay.pay_min,
                    pay_max=parsed_pay.pay_max,
                    pay_currency=parsed_pay.pay_currency,
                    pay_period=parsed_pay.pay_period,
                    pay_type=parsed_pay.pay_type,
                    role_type=role_type,
                    pay_confidence=parsed_pay.confidence,
                    posted_at=posted_at,
                    posted_at_uncertain=posted_uncertain,
                    details={
                        "board": target.token,
                        "department": _as_text(job.get("department")).strip(),
                        "team": _as_text(job.get("team")).strip(),
                        "employment_type": employment_type,
                        "workplace_type": workplace_type,
                        "apply_url": _as_text(job.get("applyUrl")).strip() or job_url,
                        "ats_type": self.platform,
                        "is_company_direct": False,
                        "remote": remote,
                        "fetched_at": fetched_at.isoformat(),
                    },
                )
            )
        return listings


_JSONLD_RE = re.compile(
    r'<script[^>]*type\s*=\s*["\']application/ld\+json["\'][^>]*>(.*?)</script>',
    re.I | re.S,
)


def _iter_jsonld_nodes(data: Any) -> list[Mapping[str, Any]]:
    nodes: list[Mapping[str, Any]] = []
    if isinstance(data, list):
        for item in data:
            nodes.extend(_iter_jsonld_nodes(item))
    elif isinstance(data, Mapping):
        graph = data.get("@graph")
        if isinstance(graph, list):
            nodes.extend(_iter_jsonld_nodes(graph))
        nodes.append(data)
    return nodes


def _is_job_posting(node: Mapping[str, Any]) -> bool:
    node_type = node.get("@type")
    if isinstance(node_type, list):
        return any(_as_text(item).casefold() == "jobposting" for item in node_type)
    return _as_text(node_type).casefold() == "jobposting"


def _extract_location(node: Mapping[str, Any]) -> str:
    parts: list[str] = []
    raw_location = node.get("jobLocation")
    locations = raw_location if isinstance(raw_location, list) else [raw_location]
    for item in locations:
        loc = _as_mapping(item)
        if not loc:
            continue
        name = _as_text(loc.get("name")).strip()
        if name:
            parts.append(name)
            continue
        address = _as_mapping(loc.get("address"))
        pieces = [
            _as_text(address.get("addressLocality")).strip(),
            _as_text(address.get("addressRegion")).strip(),
            _as_text(address.get("addressCountry")).strip(),
        ]
        joined = ", ".join(piece for piece in pieces if piece)
        if joined and joined not in parts:
            parts.append(joined)
    requirements = node.get("applicantLocationRequirements")
    req_items = requirements if isinstance(requirements, list) else [requirements]
    for item in req_items:
        text = _as_text(_as_mapping(item).get("name")).strip()
        if text and text.casefold() in ("anywhere", "remote", "worldwide", "india"):
            if not parts:
                parts.append(f"Remote ({text})")
            break
    return "; ".join(parts)


def _structured_base_salary(node: Mapping[str, Any]) -> Mapping[str, Any] | None:
    base = node.get("baseSalary")
    if not isinstance(base, Mapping):
        return None
    value = base.get("value")
    if isinstance(value, Mapping):
        return {
            "min": value.get("minValue", value.get("value")),
            "max": value.get("maxValue", value.get("value")),
            "currency": base.get("currency"),
            "unitText": value.get("unitText"),
        }
    if isinstance(value, (int, float, str)):
        return {
            "min": value,
            "max": value,
            "currency": base.get("currency"),
            "unitText": base.get("unitText"),
        }
    return None


class CareersAdapter(SourceAdapter):
    platform = "careers"
    body_format = "text"

    def build_url(self, target: ScoutTarget) -> str:
        return target.url

    def robots_url(self, target: ScoutTarget) -> str:
        parsed = urlsplit(target.url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"invalid careers URL: {target.url!r}")
        return f"{parsed.scheme}://{parsed.netloc}/robots.txt"

    def parse(
        self, payload: Any, target: ScoutTarget, *, fetched_at: datetime
    ) -> list[ScoutListing]:
        if not isinstance(payload, str):
            raise SourceParseError("careers response must be HTML text")
        listings: list[ScoutListing] = []
        seen_ids: set[str] = set()
        for block in _JSONLD_RE.findall(payload):
            cleaned = block.strip()
            if not cleaned:
                continue
            try:
                decoded = json.loads(cleaned)
            except json.JSONDecodeError:
                continue
            for node in _iter_jsonld_nodes(decoded):
                if not _is_job_posting(node):
                    continue
                title = _as_text(node.get("title")).strip()
                url = _as_text(node.get("url")).strip()
                if not url:
                    identifier = node.get("identifier")
                    if isinstance(identifier, Mapping):
                        url = _as_text(identifier.get("url") or identifier.get("value")).strip()
                    else:
                        url = _as_text(identifier).strip()
                if not url.startswith(("http://", "https://")):
                    continue
                external_id = _as_text(node.get("identifier")).strip()
                if isinstance(node.get("identifier"), Mapping):
                    external_id = _as_text(_as_mapping(node.get("identifier")).get("value")).strip()
                external_id = external_id or url
                if not title or external_id in seen_ids:
                    continue
                seen_ids.add(external_id)
                organization = node.get("hiringOrganization")
                if isinstance(organization, Mapping):
                    company = _as_text(organization.get("name")).strip()
                else:
                    company = _as_text(organization).strip()
                company = company or target.display_company
                raw_description = _as_text(node.get("description"))
                description = strip_html(raw_description)
                employment_raw = node.get("employmentType")
                if isinstance(employment_raw, list):
                    employment_type = ", ".join(_as_text(item) for item in employment_raw)
                else:
                    employment_type = _as_text(employment_raw)
                parsed_pay = parse_pay(
                    description,
                    structured=_structured_base_salary(node),
                )
                posted_at, posted_uncertain = parse_posted_timestamp(node.get("datePosted"))
                location = _extract_location(node)
                remote = (
                    _as_text(node.get("jobLocationType")).casefold() == "telecommute"
                    or "remote" in location.casefold()
                    or "remote" in title.casefold()
                )
                role_type = parse_role_type(title, hint=employment_type)
                listings.append(
                    ScoutListing(
                        platform=self.platform,
                        external_id=external_id,
                        canonical_url=url,
                        title=title,
                        company=company,
                        location=location,
                        remote=remote,
                        description_text=description,
                        raw_pay_text=parsed_pay.raw_text,
                        pay_min=parsed_pay.pay_min,
                        pay_max=parsed_pay.pay_max,
                        pay_currency=parsed_pay.pay_currency,
                        pay_period=parsed_pay.pay_period,
                        pay_type=parsed_pay.pay_type,
                        role_type=role_type,
                        pay_confidence=parsed_pay.confidence,
                        posted_at=posted_at,
                        posted_at_uncertain=posted_uncertain,
                        details={
                            "careers_url": target.url,
                            "employment_type": employment_type,
                            "apply_url": url,
                            "ats_type": self.platform,
                            "is_company_direct": True,
                            "remote": remote,
                            "fetched_at": fetched_at.isoformat(),
                        },
                    )
                )
        return listings


ADAPTERS: dict[str, SourceAdapter] = {
    "greenhouse": GreenhouseAdapter(),
    "lever": LeverAdapter(),
    "ashby": AshbyAdapter(),
    "careers": CareersAdapter(),
}


def listing_text_preview(listings: Sequence[ScoutListing], limit: int = 5) -> list[str]:
    """Small non-secret debug summary helper used by logs/tests."""
    return [f"{item.platform}:{item.external_id} {item.title}"[:120] for item in listings[:limit]]


__all__ = [
    "ADAPTERS",
    "ASHBY_ROBOTS_URL",
    "GREENHOUSE_ROBOTS_URL",
    "LEVER_ROBOTS_URL",
    "AshbyAdapter",
    "CareersAdapter",
    "GreenhouseAdapter",
    "LeverAdapter",
    "SourceAdapter",
]
