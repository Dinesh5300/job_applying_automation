"""Two-layer dedup policy tests."""

from __future__ import annotations

from datetime import date

import pytest

from app.policy import (
    DedupCandidate,
    DedupOutcome,
    DedupReason,
    canonical_url_hash,
    company_role_location_hash,
    evaluate_dedup,
    normalize_url,
)


def candidate(**overrides: object) -> DedupCandidate:
    values: dict[str, object] = {
        "canonical_url": "https://boards.greenhouse.io/acme/jobs/123?utm_source=telegram",
        "company": "Acme Robotics Pvt. Ltd.",
        "role_title": "Robotics Engineering Intern",
        "location": "Bengaluru, India",
        "posted_at": date(2026, 12, 20),
    }
    values.update(overrides)
    return DedupCandidate(**values)  # type: ignore[arg-type]


def test_normalize_url_strips_tracking_and_www() -> None:
    original = "HTTPS://www.Boards.Example.com//jobs//123/?utm_source=x&b=2&a=1&gclid=zz#frag"
    normalized = normalize_url(original)
    assert normalized == "https://boards.example.com/jobs/123?a=1&b=2"


def test_normalize_url_drops_default_ports_and_keeps_custom_ports() -> None:
    assert normalize_url("http://example.com:80/jobs/1") == "http://example.com/jobs/1"
    assert normalize_url("https://example.com:443/jobs/1/") == "https://example.com/jobs/1"
    assert normalize_url("https://example.com:8443/jobs/1") == "https://example.com:8443/jobs/1"


def test_normalize_url_rejects_non_http_urls() -> None:
    for bad in ("", "ftp://example.com/job", "javascript:alert(1)", "not a url"):
        with pytest.raises(ValueError):
            normalize_url(bad)


def test_hashes_are_stable_hex_and_equivalent_across_variants() -> None:
    a = canonical_url_hash("https://www.example.com/jobs/1/?utm_medium=email#top")
    b = canonical_url_hash("https://example.com/jobs/1")
    assert a == b
    assert len(a) == 64

    h1 = company_role_location_hash(
        "Acme Robotics Pvt. Ltd.", "Robotics Intern", "Bengaluru, India"
    )
    h2 = company_role_location_hash("acme robotics", "robotics   intern", "bengaluru india")
    assert h1 == h2
    assert h1 != company_role_location_hash("Acme Robotics", "Robotics Intern", "Remote, India")
    assert h1 != company_role_location_hash("Acme Robotics", "Sales Intern", "Bengaluru, India")


def test_exact_canonical_url_duplicate_is_blocked() -> None:
    existing = [candidate()]
    new = candidate(
        canonical_url="https://boards.greenhouse.io/acme/jobs/123?utm_campaign=other",
        company="Different Company",
        role_title="Other Role",
        location="Remote",
    )
    decision = evaluate_dedup(new, existing)
    assert decision.outcome is DedupOutcome.EXACT_DUPLICATE
    assert decision.reasons == (DedupReason.DUPLICATE_CANONICAL_URL,)
    assert decision.blocking is True
    assert decision.matched_index == 0


def test_exact_company_role_location_duplicate_is_blocked_across_urls() -> None:
    existing = [candidate()]
    new = candidate(canonical_url="https://boards.greenhouse.io/acme/jobs/123?gh_src=mirror")
    # Same URL query stripped -> same canonical URL; also verify a different URL path:
    new_other_url = candidate(
        canonical_url="https://boards.greenhouse.io/acme/jobs/456",
        company="ACME ROBOTICS PRIVATE LIMITED",
        role_title="robotics engineering intern",
        location="Bengaluru India",
    )
    decision = evaluate_dedup(new_other_url, existing)
    assert decision.outcome is DedupOutcome.EXACT_DUPLICATE
    assert decision.reasons == (DedupReason.DUPLICATE_COMPANY_ROLE_LOCATION,)
    assert decision.blocking is True
    assert new.canonical_url != new_other_url.canonical_url


def test_fuzzy_match_same_company_location_similar_title_within_window() -> None:
    existing = [candidate()]
    new = candidate(
        canonical_url="https://boards.greenhouse.io/acme/jobs/999",
        role_title="Robotics Engineer Intern",
        posted_at=date(2026, 12, 23),
    )
    decision = evaluate_dedup(new, existing)
    assert decision.outcome is DedupOutcome.FUZZY_REVIEW
    assert decision.reasons == (DedupReason.FUZZY_MATCH,)
    assert decision.blocking is True
    assert decision.similarity is not None and decision.similarity >= 0.9


def test_fuzzy_outside_date_window_is_unique() -> None:
    existing = [candidate()]
    new = candidate(
        canonical_url="https://boards.greenhouse.io/acme/jobs/999",
        role_title="Robotics Engineer Intern",
        posted_at=date(2026, 12, 30),
    )
    decision = evaluate_dedup(new, existing, date_window_days=7)
    assert decision.outcome is DedupOutcome.UNIQUE
    assert decision.blocking is False


def test_fuzzy_missing_posted_date_still_reviews() -> None:
    existing = [candidate(posted_at=None)]
    new = candidate(
        canonical_url="https://boards.greenhouse.io/acme/jobs/999",
        role_title="Robotics Engineer Intern",
    )
    decision = evaluate_dedup(new, existing)
    assert decision.outcome is DedupOutcome.FUZZY_REVIEW


def test_different_title_company_or_location_is_unique() -> None:
    existing = [candidate()]
    variants = [
        candidate(
            canonical_url="https://boards.greenhouse.io/acme/jobs/1",
            role_title="Embedded Firmware Intern",
        ),
        candidate(
            canonical_url="https://boards.greenhouse.io/acme/jobs/2",
            company="Other Robotics",
        ),
        candidate(
            canonical_url="https://boards.greenhouse.io/acme/jobs/3",
            location="Remote, India",
        ),
    ]
    for variant in variants:
        decision = evaluate_dedup(variant, existing)
        assert decision.outcome is DedupOutcome.UNIQUE, variant


def test_empty_existing_set_is_unique() -> None:
    decision = evaluate_dedup(candidate(), [])
    assert decision.outcome is DedupOutcome.UNIQUE
    assert decision.matched_index is None
    assert decision.blocking is False


def test_dedup_arguments_validated() -> None:
    with pytest.raises(ValueError):
        evaluate_dedup(candidate(), [], date_window_days=-1)
    with pytest.raises(ValueError):
        evaluate_dedup(candidate(), [], title_similarity_threshold=0)
    with pytest.raises(ValueError):
        evaluate_dedup(candidate(), [], title_similarity_threshold=1.5)
