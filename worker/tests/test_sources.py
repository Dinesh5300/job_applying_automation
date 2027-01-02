"""Unit tests for public source adapters, targets, HTTP fetcher, and robots.txt."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from app.sources import (
    AshbyAdapter,
    CareersAdapter,
    GreenhouseAdapter,
    LeverAdapter,
    SourceFetchError,
    get_adapter,
    parse_scout_targets,
)
from app.sources.http import DEFAULT_USER_AGENT, HttpFetcher
from app.sources.models import SourceParseError
from app.sources.robots import RobotsChecker, robots_url_for
from app.sources.targets import ScoutTarget

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)


def _fetcher(handler: Callable[[httpx.Request], httpx.Response]) -> HttpFetcher:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return HttpFetcher(client)


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------


def test_parse_scout_targets_valid_and_deduped() -> None:
    raw = (
        '[{"platform":"Greenhouse","token":"figureai","company":"Figure AI"},'
        '{"platform":"greenhouse","token":"figureai"},'
        '{"platform":"lever","token":"zoox","company":"Zoox"},'
        '{"platform":"ashby","token":"physicalintelligence"},'
        '{"platform":"careers","url":"https://example.com/careers","company":"Example"}]'
    )
    targets = parse_scout_targets(raw)
    assert [target.target_key for target in targets] == [
        "greenhouse:figureai",
        "lever:zoox",
        "ashby:physicalintelligence",
        "careers:https://example.com/careers",
    ]
    assert targets[0].company == "Figure AI"
    assert targets[0].agent_name == "scout_bulk"
    assert targets[3].agent_name == "scout_careers"
    assert targets[3].display_company == "Example"
    # Round-trip payload preserves the target.
    assert ScoutTarget.from_payload(targets[0].to_payload()) == targets[0]


def test_parse_scout_targets_empty_means_no_targets() -> None:
    assert parse_scout_targets("") == []
    assert parse_scout_targets("   ") == []
    assert parse_scout_targets(None) == []


@pytest.mark.parametrize(
    "raw",
    [
        "not-json",
        '{"platform":"greenhouse","token":"x"}',
        '[{"platform":"workday","token":"x"}]',
        '[{"platform":"greenhouse"}]',
        '[{"platform":"greenhouse","token":"bad token!"}]',
        '[{"platform":"greenhouse","token":"../etc"}]',
        '[{"platform":"careers","company":"No URL"}]',
        '[{"platform":"careers","url":"ftp://example.com/jobs","company":"Bad"}]',
        '[{"platform":"careers","url":"https://example.com/jobs"}]',
        '["greenhouse"]',
    ],
)
def test_parse_scout_targets_rejects_invalid(raw: str) -> None:
    with pytest.raises(ValueError):
        parse_scout_targets(raw)


def test_source_fetch_error_is_runtime_error() -> None:
    assert issubclass(SourceParseError, SourceFetchError)
    assert issubclass(SourceFetchError, RuntimeError)


def test_get_adapter_supported_only() -> None:
    assert isinstance(get_adapter("greenhouse"), GreenhouseAdapter)
    assert isinstance(get_adapter("lever"), LeverAdapter)
    assert isinstance(get_adapter("ashby"), AshbyAdapter)
    assert isinstance(get_adapter("careers"), CareersAdapter)
    with pytest.raises(ValueError):
        get_adapter("workday")


# ---------------------------------------------------------------------------
# Adapters: parse fixtures
# ---------------------------------------------------------------------------


def test_greenhouse_parse_fixture() -> None:
    adapter = GreenhouseAdapter()
    target = ScoutTarget(platform="greenhouse", token="figureai", company="Figure AI")
    assert adapter.build_url(target) == (
        "https://boards-api.greenhouse.io/v1/boards/figureai/jobs?content=true"
    )
    assert adapter.robots_url(target) == "https://boards-api.greenhouse.io/robots.txt"
    payload = {
        "jobs": [
            {
                "id": 12345,
                "title": "Robotics Software Intern",
                "absolute_url": "https://boards.greenhouse.io/figureai/jobs/12345?gh_src=x",
                "location": {"name": "Bengaluru, India"},
                "content": (
                    "&lt;p&gt;Work on &lt;b&gt;ROS 2&lt;/b&gt; and Nav2.&lt;/p&gt;"
                    "<script>evil()</script>"
                ),
                "first_published": "2027-01-01T10:00:00-05:00",
                "updated_at": "2027-01-02T00:00:00-05:00",
                "company_name": "Figure AI",
                "metadata": [
                    {"name": "Employment Type", "value": "Internship"},
                    {"name": "Salary Range", "value": "₹40,000 - ₹50,000 per month"},
                    {"name": "Workplace Type", "value": "Onsite"},
                ],
            },
            {
                "id": 222,
                "title": "Embedded Firmware Engineer",
                "absolute_url": "https://boards.greenhouse.io/figureai/jobs/222",
                "location": {"name": "Remote, India"},
                "content": "<p>C/C++ firmware for STM32</p>",
                "first_published": None,
                "updated_at": "2027-01-01T00:00:00Z",
                "metadata": [{"name": "Employment Type", "value": "Full-time"}],
            },
            # Invalid entry missing URL is skipped, never crashes the batch.
            {"id": 333, "title": "No URL"},
        ]
    }
    listings = adapter.parse(payload, target, fetched_at=NOW)
    assert len(listings) == 2

    first = listings[0]
    assert first.platform == "greenhouse"
    assert first.external_id == "12345"
    assert first.title == "Robotics Software Intern"
    assert first.company == "Figure AI"
    assert first.location == "Bengaluru, India"
    assert first.remote is False
    assert "ROS 2" in first.description_text
    assert "evil" not in first.description_text
    assert first.role_type == "internship"
    assert first.pay_currency == "INR"
    assert first.pay_period == "month"
    assert first.pay_min == Decimal("40000")
    assert first.pay_max == Decimal("50000")
    assert first.posted_at == datetime(2027, 1, 1, 15, 0, tzinfo=UTC)
    assert first.posted_at_uncertain is False

    second = listings[1]
    assert second.remote is True
    assert second.role_type == "full_time"
    assert second.posted_at == datetime(2027, 1, 1, 0, 0, tzinfo=UTC)
    assert second.posted_at_uncertain is True  # fell back to updated_at


def test_greenhouse_parse_missing_jobs_list_raises() -> None:
    adapter = GreenhouseAdapter()
    target = ScoutTarget(platform="greenhouse", token="acme", company="Acme")
    with pytest.raises(SourceParseError):
        adapter.parse({"unexpected": []}, target, fetched_at=NOW)


def test_lever_parse_fixture() -> None:
    adapter = LeverAdapter()
    target = ScoutTarget(platform="lever", token="zoox", company="Zoox")
    assert adapter.build_url(target) == "https://api.lever.co/v0/postings/zoox?mode=json"
    assert adapter.robots_url(target) == "https://api.lever.co/robots.txt"
    payload = [
        {
            "id": "abc-123",
            "text": "Embedded Firmware Intern",
            "hostedUrl": "https://jobs.lever.co/zoox/abc-123",
            "createdAt": 1798776000000,
            "workplaceType": "onsite",
            "descriptionPlain": "Firmware for microcontrollers",
            "categories": {
                "location": "Bengaluru",
                "team": "Embedded",
                "commitment": "Intern",
            },
            "salaryRange": {
                "min": 25000,
                "max": 35000,
                "currency": "INR",
                "interval": "per-month-salary",
            },
            "applyUrl": "https://jobs.lever.co/zoox/abc-123/apply",
        },
        {
            "id": "def-456",
            "text": "Robotics Engineer",
            "hostedUrl": "https://jobs.lever.co/zoox/def-456",
            "createdAt": "not-a-date",
            "description": "<p>ROS 2 autonomy</p>",
            "categories": {"allLocations": ["Remote"], "commitment": "Full-time"},
        },
        {"id": "missing-url", "text": "Skip me"},
    ]
    listings = adapter.parse(payload, target, fetched_at=NOW)
    assert len(listings) == 2
    first, second = listings
    assert first.external_id == "abc-123"
    assert first.company == "Zoox"
    assert first.location == "Bengaluru"
    assert first.role_type == "internship"
    assert first.pay_min == Decimal("25000")
    assert first.pay_max == Decimal("35000")
    assert first.pay_currency == "INR"
    assert first.pay_period == "month"
    assert first.posted_at == datetime(2027, 1, 1, 4, 0, tzinfo=UTC)
    assert first.posted_at_uncertain is False
    assert first.details["apply_url"] == "https://jobs.lever.co/zoox/abc-123/apply"

    assert second.location == "Remote"
    assert second.remote is True
    assert second.role_type == "full_time"
    assert second.posted_at is None
    assert second.posted_at_uncertain is True
    assert "ROS 2 autonomy" in second.description_text


def test_lever_parse_rejects_non_list_payload() -> None:
    adapter = LeverAdapter()
    target = ScoutTarget(platform="lever", token="zoox", company="Zoox")
    with pytest.raises(SourceParseError):
        adapter.parse({"jobs": []}, target, fetched_at=NOW)


def test_ashby_parse_fixture() -> None:
    adapter = AshbyAdapter()
    target = ScoutTarget(
        platform="ashby", token="physicalintelligence", company="Physical Intelligence"
    )
    assert adapter.build_url(target) == (
        "https://api.ashbyhq.com/posting-api/job-board/physicalintelligence"
        "?includeCompensation=true"
    )
    # Ashby robots are published on the public job board host.
    assert adapter.robots_url(target) == "https://jobs.ashbyhq.com/robots.txt"
    payload = {
        "jobs": [
            {
                "id": "job-1",
                "title": "Robot Learning Intern",
                "jobUrl": "https://jobs.ashbyhq.com/physicalintelligence/job-1",
                "location": "Bengaluru",
                "secondaryLocations": [
                    {"location": "Remote, India"},
                    {"location": "Bengaluru"},
                ],
                "employmentType": "Intern",
                "workplaceType": "Hybrid",
                "isRemote": False,
                "isListed": True,
                "descriptionPlain": "Work on manipulation and ROS 2.",
                "publishedAt": "2027-01-01T10:00:00Z",
                "compensation": {
                    "compensationTierSummary": "₹50,000 - ₹60,000 per month",
                },
            },
            {
                "id": "job-2",
                "title": "Unlisted Role",
                "jobUrl": "https://jobs.ashbyhq.com/physicalintelligence/job-2",
                "isListed": False,
            },
            {
                "id": "job-3",
                "title": "Firmware Engineer",
                "jobUrl": "https://jobs.ashbyhq.com/physicalintelligence/job-3",
                "location": "",
                "address": {
                    "postalAddress": {
                        "addressLocality": "Pune",
                        "addressRegion": "MH",
                        "addressCountry": "IN",
                    }
                },
                "employmentType": "Full-time",
                "workplaceType": "Remote",
                "isRemote": True,
                "descriptionHtml": "<p>STM32 firmware and CAN bus</p>",
                "compensation": {"compensationTierSummary": "$140K – $180K • Offers Equity"},
            },
        ]
    }
    listings = adapter.parse(payload, target, fetched_at=NOW)
    assert len(listings) == 2
    first, second = listings
    assert first.title == "Robot Learning Intern"
    assert first.location == "Bengaluru; Remote, India"
    assert first.remote is True
    assert first.role_type == "internship"
    assert first.pay_min == Decimal("50000")
    assert first.pay_max == Decimal("60000")
    assert first.pay_period == "month"
    assert first.pay_currency == "INR"
    assert first.posted_at == datetime(2027, 1, 1, 10, 0, tzinfo=UTC)

    assert second.location == "Pune, MH, IN"
    assert second.remote is True
    assert second.role_type == "full_time"
    assert second.pay_currency == "USD"
    assert second.pay_min == Decimal("140000")
    assert second.pay_max == Decimal("180000")
    assert "STM32 firmware" in second.description_text


def test_ashby_parse_missing_jobs_list_raises() -> None:
    adapter = AshbyAdapter()
    target = ScoutTarget(platform="ashby", token="acme", company="Acme")
    with pytest.raises(SourceParseError):
        adapter.parse([], target, fetched_at=NOW)


def test_careers_adapter_parses_jsonld_jobposting() -> None:
    adapter = CareersAdapter()
    target = ScoutTarget(
        platform="careers", url="https://robotics.example/careers", company="Robotics Example"
    )
    assert adapter.build_url(target) == "https://robotics.example/careers"
    assert adapter.robots_url(target) == "https://robotics.example/robots.txt"
    html = """
    <html><head>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@graph": [
        {"@type": "Organization", "name": "Robotics Example"},
        {"@type": "WebPage", "name": "Careers"},
        {"@type": "JobPosting",
         "title": "Autonomy Intern",
         "url": "https://robotics.example/jobs/autonomy-intern",
         "identifier": {"@type": "PropertyValue", "value": "RE-001"},
         "hiringOrganization": {"@type": "Organization", "name": "Robotics Example"},
         "description": "<p>ROS 2, SLAM and Nav2</p><script>ignore()<\\/script>",
         "employmentType": ["INTERN"],
         "datePosted": "2027-01-01",
         "jobLocation": {"@type": "Place", "address": {
            "addressLocality": "Bengaluru", "addressRegion": "KA", "addressCountry": "IN"}},
         "baseSalary": {"@type": "MonetaryAmount", "currency": "INR",
            "value": {"@type": "QuantitativeValue", "minValue": 20000, "maxValue": 30000,
                      "unitText": "MONTH"}}}
      ]
    }
    </script>
    <script type="application/ld+json">not valid json</script>
    <script type="application/ld+json">
    {"@type": "JobPosting", "title": "Duplicate Role",
     "url": "https://robotics.example/jobs/autonomy-intern",
     "identifier": "RE-001", "description": "dup"}
    </script>
    <script type="application/ld+json">
    {"@type": "JobPosting", "title": "No URL Role", "description": "skip"}
    </script>
    </head></html>
    """
    listings = adapter.parse(html, target, fetched_at=NOW)
    assert len(listings) == 1
    listing = listings[0]
    assert listing.platform == "careers"
    assert listing.external_id == "RE-001"
    assert listing.title == "Autonomy Intern"
    assert listing.company == "Robotics Example"
    assert listing.location == "Bengaluru, KA, IN"
    assert listing.role_type == "internship"
    assert listing.pay_min == Decimal("20000")
    assert listing.pay_max == Decimal("30000")
    assert listing.pay_currency == "INR"
    assert listing.pay_period == "month"
    assert listing.pay_type == "fixed"
    assert listing.posted_at_uncertain is True
    assert listing.details["is_company_direct"] is True
    assert "ignore" not in listing.description_text


def test_careers_adapter_remote_and_string_location() -> None:
    adapter = CareersAdapter()
    target = ScoutTarget(
        platform="careers", url="https://robotics.example/careers", company="Robotics Example"
    )
    html = """
    <script type="application/ld+json">
    {"@type": "JobPosting", "title": "Embedded Intern", "url": "https://robotics.example/jobs/2",
     "description": "Firmware",
     "jobLocationType": "TELECOMMUTE",
     "applicantLocationRequirements": {"@type": "Country", "name": "India"},
     "hiringOrganization": "Robotics Example",
     "employmentType": "INTERN",
     "datePosted": "2027-01-01T08:00:00Z"}
    </script>
    """
    listings = adapter.parse(html, target, fetched_at=NOW)
    assert len(listings) == 1
    assert listings[0].remote is True
    assert "Remote (India)" in listings[0].location
    assert listings[0].company == "Robotics Example"
    assert listings[0].posted_at == datetime(2027, 1, 1, 8, 0, tzinfo=UTC)


def test_careers_adapter_rejects_non_text_payload() -> None:
    adapter = CareersAdapter()
    target = ScoutTarget(
        platform="careers", url="https://robotics.example/careers", company="Robotics Example"
    )
    with pytest.raises(SourceParseError):
        adapter.parse({"html": ""}, target, fetched_at=NOW)


# ---------------------------------------------------------------------------
# Conditional fetch + robots fail-closed behavior (httpx.MockTransport)
# ---------------------------------------------------------------------------


def test_http_fetcher_sets_explicit_user_agent_and_accept() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ok": True})

    fetcher = _fetcher(handler)
    response = fetcher.get("https://example.test/jobs")
    assert response.status_code == 200
    assert seen[0].headers["user-agent"] == DEFAULT_USER_AGENT
    assert "application/json" in seen[0].headers["accept"]


def test_adapter_fetch_sends_conditional_headers_and_handles_304() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(304, headers={"etag": '"v2"'})

    adapter = GreenhouseAdapter()
    target = ScoutTarget(platform="greenhouse", token="acme", company="Acme")
    outcome = adapter.fetch(
        _fetcher(handler),
        target,
        etag='"v1"',
        last_modified="Thu, 01 Jan 2027 00:00:00 GMT",
        now=NOW,
    )
    assert outcome.not_modified is True
    assert outcome.http_status == 304
    assert outcome.etag == '"v2"'
    assert outcome.listings == []
    assert seen[0].headers["if-none-match"] == '"v1"'
    assert seen[0].headers["if-modified-since"] == "Thu, 01 Jan 2027 00:00:00 GMT"


def test_adapter_fetch_200_returns_etag_and_listings() -> None:
    payload = {
        "jobs": [
            {
                "id": 1,
                "title": "Robotics Intern",
                "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
                "location": {"name": "Bengaluru"},
                "content": "ROS 2",
            }
        ]
    }

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json=payload,
            headers={"etag": '"v1"', "last-modified": "Fri, 01 Jan 2027 00:00:00 GMT"},
        )

    adapter = GreenhouseAdapter()
    target = ScoutTarget(platform="greenhouse", token="acme", company="Acme")
    outcome = adapter.fetch(_fetcher(handler), target, now=NOW)
    assert outcome.not_modified is False
    assert outcome.http_status == 200
    assert outcome.etag == '"v1"'
    assert outcome.last_modified == "Fri, 01 Jan 2027 00:00:00 GMT"
    assert len(outcome.listings) == 1


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
def test_adapter_fetch_non_200_fails_closed(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="nope")

    adapter = AshbyAdapter()
    target = ScoutTarget(platform="ashby", token="acme", company="Acme")
    with pytest.raises(SourceFetchError) as excinfo:
        adapter.fetch(_fetcher(handler), target, now=NOW)
    assert f"HTTP {status}" in str(excinfo.value)


def test_adapter_fetch_invalid_json_and_network_error() -> None:
    adapter = GreenhouseAdapter()
    target = ScoutTarget(platform="greenhouse", token="acme", company="Acme")

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    with pytest.raises(SourceParseError):
        adapter.fetch(_fetcher(bad_json), target, now=NOW)

    def network_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(SourceFetchError) as excinfo:
        adapter.fetch(_fetcher(network_error), target, now=NOW)
    assert "request failed" in str(excinfo.value)


def test_robots_url_for_rejects_non_http() -> None:
    with pytest.raises(ValueError):
        robots_url_for("ftp://example.com/jobs")
    assert robots_url_for("https://boards.example.com/jobs/1") == (
        "https://boards.example.com/robots.txt"
    )


def test_robots_checker_allows_and_parses_crawl_delay() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.lever.co/robots.txt"
        return httpx.Response(200, text="User-agent: *\nAllow: /\nCrawl-delay: 1\n")

    checker = RobotsChecker(_fetcher(handler), user_agent=DEFAULT_USER_AGENT)
    decision = checker.check(
        "https://api.lever.co/robots.txt",
        "https://api.lever.co/v0/postings/zoox?mode=json",
        now=NOW,
    )
    assert decision.allowed is True
    assert decision.http_status == 200
    assert decision.crawl_delay_seconds == 1.0
    assert decision.reason == ""


def test_robots_checker_disallows_target_path() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="User-agent: *\nDisallow: /api/\nAllow: /jobs\n",
        )

    checker = RobotsChecker(_fetcher(handler), user_agent=DEFAULT_USER_AGENT)
    blocked = checker.check(
        "https://jobs.ashbyhq.com/robots.txt",
        "https://jobs.ashbyhq.com/api/private",
        now=NOW,
    )
    assert blocked.allowed is False
    assert blocked.reason == "robots_disallowed"

    allowed = checker.check(
        "https://jobs.ashbyhq.com/robots.txt",
        "https://jobs.ashbyhq.com/acme/123",
        now=NOW,
    )
    assert allowed.allowed is True


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500])
def test_robots_checker_fails_closed_on_non_200(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="blocked")

    checker = RobotsChecker(_fetcher(handler), user_agent=DEFAULT_USER_AGENT)
    decision = checker.check(
        "https://api.ashbyhq.com/robots.txt",
        "https://api.ashbyhq.com/posting-api/job-board/acme",
        now=NOW,
    )
    assert decision.allowed is False
    assert decision.http_status == status
    assert decision.reason == f"robots_http_{status}"


def test_robots_checker_fails_closed_on_network_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    checker = RobotsChecker(_fetcher(handler), user_agent=DEFAULT_USER_AGENT)
    decision = checker.check(
        "https://boards-api.greenhouse.io/robots.txt",
        "https://boards-api.greenhouse.io/v1/boards/acme/jobs",
        now=NOW,
    )
    assert decision.allowed is False
    assert decision.http_status is None
    assert decision.reason.startswith("robots_fetch_failed:")


def test_robots_checker_caches_within_ttl() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, text="User-agent: *\nAllow: /\n")

    checker = RobotsChecker(_fetcher(handler), user_agent=DEFAULT_USER_AGENT, cache_seconds=3600)
    for _ in range(3):
        decision = checker.check(
            "https://api.lever.co/robots.txt",
            "https://api.lever.co/v0/postings/zoox",
            now=NOW,
        )
        assert decision.allowed is True
    assert calls == 1
