"""Two-layer deduplication policy.

Layer 1 (exact, backed by unique DB fingerprints):
  - canonical_url_hash          (normalized URL)
  - company_role_location_hash  (normalized company + role title + location)
Layer 2 (fuzzy, logged, never silently merged):
  - same normalized company + location + similar title within a posted-date window
    -> FUZZY_REVIEW (human decides; the dashboard "not a duplicate" override is
       recorded in audit_log when that UI exists in a later phase).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from difflib import SequenceMatcher
from enum import StrEnum
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_FUZZY_DATE_WINDOW_DAYS = 7
DEFAULT_TITLE_SIMILARITY_THRESHOLD = 0.9

_TRACKING_PARAM_PREFIXES = ("utm_",)
_TRACKING_PARAMS = frozenset(
    {"gclid", "fbclid", "msclkid", "mc_cid", "mc_eid", "igshid", "ref", "ref_src", "source"}
)
_COMPANY_SUFFIXES = frozenset(
    {"inc", "llc", "ltd", "limited", "pvt", "private", "corp", "corporation", "co", "company"}
)
_LOCATION_ALIASES = {"bangalore": "bengaluru", "blr": "bengaluru"}


class DedupOutcome(StrEnum):
    UNIQUE = "unique"
    EXACT_DUPLICATE = "exact_duplicate"
    FUZZY_REVIEW = "fuzzy_review"


class DedupReason(StrEnum):
    DUPLICATE_CANONICAL_URL = "duplicate_canonical_url"
    DUPLICATE_COMPANY_ROLE_LOCATION = "duplicate_company_role_location"
    FUZZY_MATCH = "fuzzy_match"


@dataclass(frozen=True)
class DedupCandidate:
    canonical_url: str
    company: str
    role_title: str
    location: str = ""
    posted_at: date | None = None


@dataclass(frozen=True)
class DedupDecision:
    outcome: DedupOutcome
    reasons: tuple[DedupReason, ...]
    canonical_url_hash: str
    company_role_location_hash: str
    matched_index: int | None = None
    similarity: float | None = None

    @property
    def blocking(self) -> bool:
        """True when the candidate may not proceed without human resolution."""
        return self.outcome is not DedupOutcome.UNIQUE


def normalize_url(url: str) -> str:
    """Normalize a job URL for exact dedup. Raises ValueError for non-http(s) URLs."""
    raw = url.strip()
    parsed = urlsplit(raw)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError(f"invalid canonical URL: {url!r}")
    host = parsed.hostname.lower()
    if host.startswith("www."):
        host = host[4:]
    port = parsed.port
    netloc = host
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if key.lower() not in _TRACKING_PARAMS
        and not key.lower().startswith(_TRACKING_PARAM_PREFIXES)
    ]
    query_pairs.sort()
    query = urlencode(query_pairs)
    return urlunsplit((scheme, netloc, path, query, ""))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def canonical_url_hash(url: str) -> str:
    return _sha256(normalize_url(url))


def _strip_punctuation(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s]", " ", text.casefold()).split())


def normalize_company(company: str) -> str:
    tokens = _strip_punctuation(company).split()
    while len(tokens) > 1 and tokens[-1] in _COMPANY_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def normalize_role_title(title: str) -> str:
    return _strip_punctuation(title)


def normalize_location(location: str) -> str:
    tokens = _strip_punctuation(location).split()
    return " ".join(_LOCATION_ALIASES.get(token, token) for token in tokens)


def company_role_location_hash(company: str, role_title: str, location: str) -> str:
    key = "|".join(
        (normalize_company(company), normalize_role_title(role_title), normalize_location(location))
    )
    return _sha256(key)


def _candidate_keys(candidate: DedupCandidate) -> tuple[str, str]:
    url_hash = canonical_url_hash(candidate.canonical_url)
    crl_hash = company_role_location_hash(
        candidate.company, candidate.role_title, candidate.location
    )
    return url_hash, crl_hash


def _within_window(left: date | None, right: date | None, window_days: int) -> bool:
    # Uncertain/missing dates cannot rule out a duplicate, so they stay in the window.
    if left is None or right is None:
        return True
    return abs((left - right).days) <= window_days


def evaluate_dedup(
    candidate: DedupCandidate,
    existing: Sequence[DedupCandidate],
    *,
    date_window_days: int = DEFAULT_FUZZY_DATE_WINDOW_DAYS,
    title_similarity_threshold: float = DEFAULT_TITLE_SIMILARITY_THRESHOLD,
) -> DedupDecision:
    """Layer-1 exact fingerprints, then layer-2 fuzzy review check."""
    if date_window_days < 0:
        raise ValueError("date_window_days must be >= 0")
    if not 0 < title_similarity_threshold <= 1:
        raise ValueError("title_similarity_threshold must be in (0, 1]")

    candidate_url_hash, candidate_crl_hash = _candidate_keys(candidate)

    existing_keys = [_candidate_keys(item) for item in existing]
    for index, (url_hash, crl_hash) in enumerate(existing_keys):
        if url_hash == candidate_url_hash:
            return DedupDecision(
                outcome=DedupOutcome.EXACT_DUPLICATE,
                reasons=(DedupReason.DUPLICATE_CANONICAL_URL,),
                canonical_url_hash=candidate_url_hash,
                company_role_location_hash=candidate_crl_hash,
                matched_index=index,
            )
        if crl_hash == candidate_crl_hash:
            return DedupDecision(
                outcome=DedupOutcome.EXACT_DUPLICATE,
                reasons=(DedupReason.DUPLICATE_COMPANY_ROLE_LOCATION,),
                canonical_url_hash=candidate_url_hash,
                company_role_location_hash=candidate_crl_hash,
                matched_index=index,
            )

    cand_company = normalize_company(candidate.company)
    cand_title = normalize_role_title(candidate.role_title)
    cand_location = normalize_location(candidate.location)
    best_index: int | None = None
    best_similarity = 0.0
    for index, item in enumerate(existing):
        if normalize_company(item.company) != cand_company:
            continue
        if normalize_location(item.location) != cand_location:
            continue
        if not _within_window(candidate.posted_at, item.posted_at, date_window_days):
            continue
        similarity = SequenceMatcher(
            None, cand_title, normalize_role_title(item.role_title)
        ).ratio()
        if similarity >= title_similarity_threshold and similarity > best_similarity:
            best_index = index
            best_similarity = similarity

    if best_index is not None:
        return DedupDecision(
            outcome=DedupOutcome.FUZZY_REVIEW,
            reasons=(DedupReason.FUZZY_MATCH,),
            canonical_url_hash=candidate_url_hash,
            company_role_location_hash=candidate_crl_hash,
            matched_index=best_index,
            similarity=round(best_similarity, 4),
        )

    return DedupDecision(
        outcome=DedupOutcome.UNIQUE,
        reasons=(),
        canonical_url_hash=candidate_url_hash,
        company_role_location_hash=candidate_crl_hash,
    )
