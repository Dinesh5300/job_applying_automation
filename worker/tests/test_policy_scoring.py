"""Unit tests for deterministic scoring policy and eval-case evaluator."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.policy.dedup import DedupCandidate, DedupOutcome, evaluate_dedup
from app.policy.engine import PolicyEngine
from app.policy.evals import evaluate_eval_case
from app.policy.scoring import (
    DEFAULT_WEIGHTS,
    DOMAIN_TIER_EDGE_AI,
    DOMAIN_TIER_EMBEDDED,
    DOMAIN_TIER_ROBOTICS,
    DOMAIN_TIER_UNRELATED,
    MIN_CTC_INR_PER_YEAR,
    MIN_STIPEND_INR_PER_MONTH,
    UNDISCLOSED_COMPENSATION_COMPONENT,
    CompensationInput,
    ScoringConfigError,
    ScoringInput,
    ScoringWeights,
    classify_domain,
    evaluate_scoring,
)

NOW = datetime(2027, 1, 1, 12, 0, tzinfo=UTC)


def _input(**overrides: object) -> ScoringInput:
    values: dict[str, object] = {
        "title": "Robotics Software Intern",
        "company": "Acme Robotics",
        "location": "Bengaluru, India",
        "remote": False,
        "description": "ROS 2, SLAM, Nav2 mobile robots",
        "posted_at": NOW,
        "first_seen_at": NOW,
        "posted_at_uncertain": False,
        "role_type": "internship",
        "compensation": CompensationInput(pay_type="undisclosed", role_type="internship"),
        "portal_capability": "friendly_ats",
        "is_company_direct": False,
        "has_captcha": False,
        "now": NOW,
    }
    values.update(overrides)
    return ScoringInput(**values)  # type: ignore[arg-type]


def _weights(**overrides: object) -> ScoringWeights:
    values: dict[str, object] = dict(DEFAULT_WEIGHTS)
    values.update(overrides)
    return ScoringWeights.from_mapping(values)


def test_default_weights_match_plan_v1() -> None:
    weights = ScoringWeights.default()
    assert weights.to_mapping() == {
        "domain": 40.0,
        "compensation": 25.0,
        "freshness": 15.0,
        "location": 15.0,
        "portal": 5.0,
    }
    assert ScoringWeights.from_mapping(weights.to_mapping()) == weights


def test_weights_validation() -> None:
    with pytest.raises(ScoringConfigError):
        ScoringWeights.from_mapping({"domain": 40})
    with pytest.raises(ScoringConfigError):
        ScoringWeights.from_mapping({**DEFAULT_WEIGHTS, "domain": 41})
    with pytest.raises(ScoringConfigError):
        ScoringWeights.from_mapping({**DEFAULT_WEIGHTS, "portal": -1, "domain": 46})
    with pytest.raises(ScoringConfigError):
        ScoringWeights.from_mapping({**DEFAULT_WEIGHTS, "domain": "abc"})


def test_domain_tier_classification_title_first() -> None:
    assert classify_domain("Robotics Software Intern")[0] == DOMAIN_TIER_ROBOTICS
    assert classify_domain("Embedded Firmware Intern")[0] == DOMAIN_TIER_EMBEDDED
    assert classify_domain("Computer Vision Intern")[0] == DOMAIN_TIER_EDGE_AI
    # Title hard-reject wins even if the description mentions robotics.
    tier, hits, _ = classify_domain(
        "Sales Development Representative", "Sell our autonomous robotics platform"
    )
    assert tier == DOMAIN_TIER_UNRELATED
    assert hits
    # Description fallback only when title has no domain signal.
    assert (
        classify_domain("Hardware Intern", "Work with ROS 2 and manipulators")[0]
        == DOMAIN_TIER_ROBOTICS
    )
    assert classify_domain("Product Designer")[0] == DOMAIN_TIER_UNRELATED


def test_boilerplate_robotics_jd_does_not_classify_non_engineering_roles() -> None:
    boilerplate = (
        "Figure is an AI robotics company developing autonomous general-purpose humanoid "
        "robots. Our robots are engineered to perform a variety of tasks. "
        "You will work closely with firmware, embedded, middleware and AI/ML engineers."
    )
    for title in (
        "Indirect Procurement",
        "Warehouse Supervisor",
        "Developer Productivity Intern",
        "Software Engineer, Privacy & Data Governance",
        "Mechanical Technician",
        "Director of Revenue Operations",
    ):
        tier, _, _ = classify_domain(title, boilerplate)
        assert tier == DOMAIN_TIER_UNRELATED, (title, tier)
        decision = evaluate_scoring(_input(title=title, description=boilerplate), now=NOW)
        assert decision.hard_rejected is True
        assert decision.total == Decimal("0")
        assert decision.tailor_eligible is False
        assert decision.alert_required is False


def test_domain_keywords_in_title_classify_without_description() -> None:
    assert classify_domain("Robot Learning Engineer")[0] == DOMAIN_TIER_ROBOTICS
    assert (
        classify_domain("Chassis Controls Engineer, Brakes & Steering")[0] == DOMAIN_TIER_ROBOTICS
    )
    assert classify_domain("Calibration, Localization and Mapping System Safety Engineer")[0] == (
        DOMAIN_TIER_ROBOTICS
    )
    assert classify_domain("Real-Time Robotics Perception Engineer")[0] == DOMAIN_TIER_ROBOTICS
    assert classify_domain("Embedded Software Engineer - Battery Management Systems")[0] == (
        DOMAIN_TIER_EMBEDDED
    )
    assert classify_domain("AI Electrical Engineer")[0] == DOMAIN_TIER_EMBEDDED
    assert classify_domain("Machine Learning Engineer - Planning")[0] == DOMAIN_TIER_EDGE_AI
    assert classify_domain("Research Intern, PhD (AI, Robotics)")[0] == DOMAIN_TIER_ROBOTICS


def test_description_fallback_requires_concrete_signal_and_technical_title_family() -> None:
    # Generic internship boilerplate is not enough for an unrelated technical family.
    assert (
        classify_domain(
            "Software Engineer Intern, Software Systems",
            "Zoox is building self-driving vehicles. Interns work in simulation and testing.",
        )[0]
        == DOMAIN_TIER_UNRELATED
    )
    # A technical title plus a concrete embedded signal qualifies as tier 2.
    assert (
        classify_domain(
            "Test Automation Intern",
            "Figure builds humanoid robots. Implement test plans for humanoid software/firmware.",
        )[0]
        == DOMAIN_TIER_EMBEDDED
    )
    # A concrete robotics signal qualifies an adjacent technical title as tier 1.
    assert (
        classify_domain(
            "Hardware Intern",
            "Work with ROS 2, kinematics and manipulators on mobile robots.",
        )[0]
        == DOMAIN_TIER_ROBOTICS
    )
    # A robotics title with no description at all still classifies from the title.
    assert classify_domain("Robotics Software Intern")[0] == DOMAIN_TIER_ROBOTICS


@pytest.mark.parametrize(
    "title",
    [
        "Sales Engineer",
        "Business Development Manager",
        "Marketing Associate",
        "E-commerce Web Developer",
        "Frontend Developer",
        "Full Stack Engineer",
        "Customer Support Executive",
        "HR Recruiter",
        "Data Entry Operator",
        "Accountant",
        "Business Operations Associate",
        "Indirect Procurement",
        "Warehouse Supervisor",
        "Manufacturing Engineer",
        "Humanoid Robot Pilot",
        "Service Manager, Robot Technicians",
        "Corporate Counsel",
        "Senior Recruiter, AI/ML Research",
        "Solutions Engineer, Physical AI",
    ],
)
def test_hard_reject_titles_score_zero_with_no_actions(title: str) -> None:
    decision = evaluate_scoring(_input(title=title), now=NOW)
    assert decision.hard_rejected is True
    assert decision.total == Decimal("0")
    assert decision.tailor_eligible is False
    assert decision.alert_required is False
    assert decision.auto_submit_eligible is False
    assert decision.reasons["hard_rejected"] is True
    assert decision.reasons["hard_reject_reason"] == "unrelated_domain"


@pytest.mark.parametrize(
    "title",
    [
        "Senior Robotics Controls Engineer",
        "Sr. Controls Engineer (Functional Safety)",
        "Staff Robotics Software Engineer",
        "Lead, Robotics Software Engineer",
        "Engineering Manager, Robot Data Visualization",
        "Senior/Staff Embedded Software Engineer",
        "Principal Firmware Engineer",
        "Director of Robotics",
        "Head of Autonomy",
        "Robotics Architect",
    ],
)
def test_seniority_titles_are_hard_rejected_for_new_grad_candidate(title: str) -> None:
    decision = evaluate_scoring(
        _input(
            title=title,
            description="ROS 2, SLAM, Nav2, firmware and STM32.",
            role_type="full_time",
            posted_at=NOW,
            first_seen_at=NOW,
        ),
        now=NOW,
    )
    assert decision.hard_rejected is True
    assert decision.total == Decimal("0")
    assert decision.tailor_eligible is False
    assert decision.alert_required is False
    assert decision.auto_submit_eligible is False
    assert decision.reasons["hard_rejected"] is True
    assert decision.reasons["hard_reject_reason"] == "seniority_not_target"
    assert decision.reasons["seniority"]["title_hits"]
    expected_tier = (
        DOMAIN_TIER_EMBEDDED
        if ("Embedded" in title or "Firmware" in title)
        else DOMAIN_TIER_ROBOTICS
    )
    assert decision.domain_tier == expected_tier
    assert decision.reasons["domain"]["tier"] == expected_tier


def test_internship_title_is_exempt_from_seniority_gate() -> None:
    decision = evaluate_scoring(
        _input(
            title="Robotics Intern (Senior Year)",
            role_type="internship",
            description="ROS 2 and manipulators",
            posted_at=NOW,
            first_seen_at=NOW,
        ),
        now=NOW,
    )
    assert decision.hard_rejected is False
    assert decision.domain_tier == DOMAIN_TIER_ROBOTICS
    assert decision.tailor_eligible is True


def test_tier1_robotics_intern_friendly_score_and_flags() -> None:
    decision = evaluate_scoring(_input(), now=NOW)
    assert decision.domain_tier == DOMAIN_TIER_ROBOTICS
    assert decision.total == Decimal("87.50")
    assert decision.domain == Decimal("100")
    assert decision.compensation == Decimal("50")
    assert decision.freshness == Decimal("100")
    assert decision.location == Decimal("100")
    assert decision.portal == Decimal("100")
    assert decision.tailor_eligible is True
    assert decision.alert_required is True
    assert decision.auto_submit_eligible is True
    assert decision.reasons["domain"]["tier"] == DOMAIN_TIER_ROBOTICS


def test_policy_engine_facade_scores_jobs() -> None:
    decision = PolicyEngine().score_job(_input(), _weights(), now=NOW)
    assert decision.total == Decimal("87.50")
    assert decision.alert_required is True


def test_compensation_undisclosed_neutral_baseline() -> None:
    decision = evaluate_scoring(_input(), now=NOW)
    assert decision.compensation == UNDISCLOSED_COMPENSATION_COMPONENT
    assert decision.reasons["compensation"]["basis"] == "undisclosed_neutral"


def test_compensation_monthly_stipend_normalized_not_compared_to_lpa() -> None:
    comp = CompensationInput(
        pay_type="fixed",
        pay_min=Decimal("15000"),
        pay_max=Decimal("15000"),
        pay_currency="INR",
        pay_period="month",
        pay_confidence=1.0,
        role_type="internship",
    )
    decision = evaluate_scoring(_input(compensation=comp), now=NOW)
    assert decision.compensation == Decimal("80")
    assert decision.total == Decimal("95.00")
    assert decision.reasons["compensation"]["basis"] == "internship_stipend"

    # 5000/month is below the 10000/month floor after annualizing, not a direct
    # monthly-vs-LPA comparison.
    low = CompensationInput(
        pay_type="fixed",
        pay_min=Decimal("5000"),
        pay_max=Decimal("5000"),
        pay_currency="INR",
        pay_period="month",
        pay_confidence=1.0,
        role_type="internship",
    )
    low_decision = evaluate_scoring(_input(compensation=low), now=NOW)
    assert low_decision.compensation == Decimal("30")
    assert str(MIN_STIPEND_INR_PER_MONTH) == "10000"
    assert str(MIN_CTC_INR_PER_YEAR) == "600000"


@pytest.mark.parametrize(
    ("annual_lpa", "expected_component"),
    [("6", "60"), ("12", "100"), ("3", "30")],
)
def test_compensation_full_time_ctc_thresholds(annual_lpa: str, expected_component: str) -> None:
    amount = Decimal(annual_lpa) * Decimal("100000")
    comp = CompensationInput(
        pay_type="fixed",
        pay_min=amount,
        pay_max=amount,
        pay_currency="INR",
        pay_period="year",
        pay_confidence=1.0,
        role_type="full_time",
    )
    decision = evaluate_scoring(
        _input(
            title="Embedded Firmware Engineer",
            location="Pune, India",
            role_type="full_time",
            compensation=comp,
        ),
        now=NOW,
    )
    assert decision.compensation == Decimal(expected_component)
    assert decision.reasons["compensation"]["basis"] == "full_time_ctc"


def test_compensation_low_confidence_pulls_toward_neutral() -> None:
    comp = CompensationInput(
        pay_type="fixed",
        pay_min=Decimal("1200000"),
        pay_max=Decimal("1200000"),
        pay_currency="INR",
        pay_period="year",
        pay_confidence=0.2,
        role_type="full_time",
    )
    decision = evaluate_scoring(_input(role_type="full_time", compensation=comp), now=NOW)
    assert decision.compensation == Decimal("60")


def test_compensation_non_inr_neutral_and_esop_cap() -> None:
    usd = CompensationInput(
        pay_type="fixed",
        pay_min=Decimal("120000"),
        pay_max=Decimal("120000"),
        pay_currency="USD",
        pay_period="year",
        pay_confidence=1.0,
        role_type="full_time",
    )
    assert evaluate_scoring(_input(compensation=usd), now=NOW).compensation == Decimal("50")
    esop = CompensationInput(
        pay_type="esop",
        pay_min=Decimal("1200000"),
        pay_max=Decimal("1200000"),
        pay_currency="INR",
        pay_period="year",
        pay_confidence=1.0,
        role_type="full_time",
    )
    esop_decision = evaluate_scoring(_input(role_type="full_time", compensation=esop), now=NOW)
    assert esop_decision.compensation == Decimal("65")
    esop_none = CompensationInput(pay_type="esop", role_type="full_time")
    assert evaluate_scoring(_input(compensation=esop_none), now=NOW).compensation == Decimal("35")


def test_unpaid_zero_compensation_scores_zero_component() -> None:
    comp = CompensationInput(
        pay_type="fixed",
        pay_min=Decimal("0"),
        pay_max=Decimal("0"),
        pay_currency="INR",
        pay_period="month",
        pay_confidence=1.0,
    )
    decision = evaluate_scoring(_input(compensation=comp), now=NOW)
    assert decision.compensation == Decimal("0")
    assert decision.reasons["compensation"]["basis"] == "unpaid_or_zero"


def test_freshness_uses_min_posted_and_first_seen() -> None:
    old_posted = NOW - timedelta(days=40)
    decision = evaluate_scoring(
        _input(posted_at=old_posted, first_seen_at=NOW, posted_at_uncertain=True), now=NOW
    )
    assert decision.freshness == Decimal("0")
    assert decision.reasons["freshness"]["basis"] == "over_30d"
    assert decision.reasons["freshness"]["posted_at_uncertain"] is True

    old_seen = NOW - timedelta(days=40)
    decision2 = evaluate_scoring(_input(posted_at=NOW, first_seen_at=old_seen), now=NOW)
    assert decision2.freshness == Decimal("0")


def test_freshness_boundaries() -> None:
    cases = [
        (timedelta(hours=1), Decimal("100"), "under_2h"),
        (timedelta(hours=2), Decimal("100"), "under_2h"),
        (timedelta(hours=13), Decimal("90"), "under_24h"),
        (timedelta(hours=24), Decimal("80"), "under_24h"),
        (timedelta(days=7), Decimal("40"), "under_7d"),
        (timedelta(days=30), Decimal("10"), "under_30d"),
        (timedelta(days=31), Decimal("0"), "over_30d"),
    ]
    for age, expected, basis in cases:
        decision = evaluate_scoring(_input(posted_at=NOW - age, first_seen_at=NOW - age), now=NOW)
        assert decision.freshness == expected, (age, decision.freshness)
        assert decision.reasons["freshness"]["basis"] == basis

    # Missing timestamps are flagged uncertain and treated as just-seen without penalty.
    missing = evaluate_scoring(_input(posted_at=None, first_seen_at=None), now=NOW)
    assert missing.freshness == Decimal("100")
    assert missing.reasons["freshness"]["used_posted_at"] is False


@pytest.mark.parametrize(
    ("location", "remote", "expected_location_component"),
    [
        ("Bengaluru, India", False, "100"),
        ("Bangalore", False, "100"),
        ("Remote, India", False, "90"),
        ("Anywhere in India", True, "90"),
        ("Pune, India", False, "80"),
        ("Remote - US", True, "25"),
        ("Remote", True, "70"),
        ("San Francisco, USA", False, "15"),
        ("", False, "40"),
    ],
)
def test_location_component(location: str, remote: bool, expected_location_component: str) -> None:
    decision = evaluate_scoring(_input(location=location, remote=remote), now=NOW)
    assert decision.reasons["location"]["location_component"] == expected_location_component


@pytest.mark.parametrize(
    ("role_type", "title", "expected_eligibility"),
    [
        ("internship", "Robotics Intern", "100"),
        ("full_time", "Robotics Engineer (New Grad)", "85"),
        ("full_time", "Robotics Engineer", "40"),
        ("unknown", "Graduate Robotics Engineer", "85"),
        ("unknown", "Robotics Engineer", "50"),
    ],
)
def test_eligibility_component(role_type: str, title: str, expected_eligibility: str) -> None:
    decision = evaluate_scoring(
        _input(title=title, role_type=role_type, description="ROS 2 robotics"),
        now=NOW,
    )
    assert decision.reasons["location"]["eligibility_component"] == expected_eligibility


def test_portal_component_and_auto_submit_guard() -> None:
    friendly = evaluate_scoring(_input(), now=NOW)
    assert friendly.portal == Decimal("100")
    assert friendly.auto_submit_eligible is True

    gated = evaluate_scoring(_input(portal_capability="gated"), now=NOW)
    assert gated.portal == Decimal("40")
    assert gated.auto_submit_eligible is False
    assert gated.alert_required is True  # score still >= 80 with robotics/internship

    direct = evaluate_scoring(_input(portal_capability="gated", is_company_direct=True), now=NOW)
    assert direct.portal == Decimal("80")
    assert direct.auto_submit_eligible is False

    captcha = evaluate_scoring(_input(has_captcha=True), now=NOW)
    assert captcha.portal == Decimal("0")
    assert captcha.auto_submit_eligible is False
    assert captcha.reasons["portal"]["basis"] == "friendly_ats_with_captcha"

    # Friendly ATS but score below 70 -> not auto-submit eligible.
    low = evaluate_scoring(
        _input(
            title="Computer Vision Engineer",
            description="OpenCV",
            location="San Francisco, USA",
            role_type="full_time",
            portal_capability="friendly_ats",
        ),
        now=NOW,
    )
    assert low.total >= Decimal("60")
    assert low.total < Decimal("70")
    assert low.auto_submit_eligible is False
    assert low.tailor_eligible is True
    assert low.alert_required is False


def test_alert_and_tailor_thresholds() -> None:
    alert = evaluate_scoring(_input(), now=NOW)
    assert alert.total >= Decimal("80")
    assert alert.alert_required is True
    assert alert.tailor_eligible is True

    tailor_only = evaluate_scoring(
        _input(
            title="Computer Vision Intern",
            location="San Francisco, USA",
            portal_capability="gated",
        ),
        now=NOW,
    )
    assert tailor_only.total == Decimal("61.58")
    assert tailor_only.tailor_eligible is True
    assert tailor_only.alert_required is False

    below = evaluate_scoring(
        _input(
            title="Computer Vision Engineer",
            location="San Francisco, USA",
            role_type="full_time",
            portal_capability="gated",
        ),
        now=NOW,
    )
    assert below.total < Decimal("60")
    assert below.tailor_eligible is False


def test_uncertain_posted_at_is_flagged_without_extra_penalty() -> None:
    certain = evaluate_scoring(_input(posted_at_uncertain=False), now=NOW)
    uncertain = evaluate_scoring(_input(posted_at_uncertain=True), now=NOW)
    assert certain.total == uncertain.total
    assert uncertain.reasons["freshness"]["posted_at_uncertain"] is True


def test_eval_case_evaluator_passes_and_reports_failures() -> None:
    passed = evaluate_eval_case(
        name="unit_scoring",
        kind="scoring",
        input_data={
            "title": "Robotics Software Intern",
            "location": "Bengaluru, India",
            "role_type": "internship",
            "posted_at": NOW.isoformat(),
            "first_seen_at": NOW.isoformat(),
            "compensation": {"pay_type": "undisclosed"},
            "portal_capability": "friendly_ats",
            "now": NOW.isoformat(),
        },
        expected={"total": "87.5", "alert_required": True, "hard_rejected": False},
    )
    assert passed.passed is True
    assert passed.errors == ()

    failed = evaluate_eval_case(
        name="unit_fail",
        kind="scoring",
        input_data={"title": "Robotics Software Intern"},
        expected={"total": "1"},
    )
    assert failed.passed is False
    assert failed.errors

    unknown = evaluate_eval_case(name="unknown", kind="fact_gate", input_data={}, expected={})
    assert unknown.passed is False


def test_eval_case_evaluator_jd_parse_and_dedup() -> None:
    jd = evaluate_eval_case(
        name="jd",
        kind="jd_parse",
        input_data={"raw_text": "CTC: 8 - 12 LPA"},
        expected={
            "pay_min": "800000",
            "pay_max": "1200000",
            "pay_currency": "INR",
            "pay_period": "year",
            "pay_type": "fixed",
        },
    )
    assert jd.passed is True, jd.errors

    existing = DedupCandidate(
        canonical_url="https://boards.greenhouse.io/acme/jobs/1",
        company="Acme Robotics",
        role_title="Robotics Software Intern",
        location="Bengaluru",
    )
    assert (
        evaluate_dedup(
            DedupCandidate(
                canonical_url="https://boards.greenhouse.io/acme/jobs/1?utm_source=x",
                company="Acme Robotics",
                role_title="Robotics Software Intern",
                location="Bengaluru",
            ),
            [existing],
        ).outcome
        is DedupOutcome.EXACT_DUPLICATE
    )
    dedup = evaluate_eval_case(
        name="dedup",
        kind="dedup",
        input_data={
            "candidate": {
                "canonical_url": "https://boards.greenhouse.io/acme/jobs/1?utm_source=x",
                "company": "Acme Robotics",
                "role_title": "Robotics Software Intern",
                "location": "Bengaluru",
                "posted_at": "2027-01-01",
            },
            "existing": [
                {
                    "canonical_url": "https://boards.greenhouse.io/acme/jobs/1",
                    "company": "Acme Robotics",
                    "role_title": "Robotics Software Intern",
                    "location": "Bengaluru",
                    "posted_at": "2027-01-01",
                }
            ],
        },
        expected={"outcome": "exact_duplicate", "blocking": True},
    )
    assert dedup.passed is True, dedup.errors
