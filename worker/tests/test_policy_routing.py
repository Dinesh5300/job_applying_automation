"""Submission routing and safety-change policy tests (allow + refuse paths)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from app.policy import (
    ActorType,
    AutoSubmitMode,
    LoginPolicy,
    PolicyEngine,
    PortalCapability,
    PortalPolicySnapshot,
    ReasonCode,
    SafetyConfig,
    SubmissionOutcome,
    authorize_safety_change,
)
from tests.factories import (
    friendly_portal_snapshot,
    gated_portal_snapshot,
    live_config,
    submission_request,
)


def engine(config: SafetyConfig) -> PolicyEngine:
    return PolicyEngine(config)


def test_default_config_simulates_dry_run_only() -> None:
    decision = engine(SafetyConfig()).evaluate_submission(submission_request())
    assert decision.outcome is SubmissionOutcome.DRY_RUN_ACCEPTED
    assert decision.reasons == (ReasonCode.DRY_RUN_SIMULATED,)
    assert decision.allowed is True
    assert decision.live_submission_allowed is False
    assert decision.dry_run is True
    assert decision.requires_approval is False


def test_dry_run_accepts_even_gated_or_unknown_portal_without_live_submit() -> None:
    config = SafetyConfig(dry_run=True)
    for portal in (None, gated_portal_snapshot()):
        decision = engine(config).evaluate_submission(submission_request(portal=portal))
        assert decision.outcome is SubmissionOutcome.DRY_RUN_ACCEPTED
        assert decision.live_submission_allowed is False
        assert decision.dry_run is True


def test_automation_paused_refuses_everything() -> None:
    decision = engine(SafetyConfig(automation_paused=True)).evaluate_submission(
        submission_request()
    )
    assert decision.outcome is SubmissionOutcome.REFUSED
    assert decision.reasons == (ReasonCode.AUTOMATION_PAUSED,)
    assert decision.allowed is False
    assert decision.live_submission_allowed is False


def test_captcha_pauses_adapter_alerts_and_stages_for_approval() -> None:
    for config in (SafetyConfig(), live_config()):
        decision = engine(config).evaluate_submission(submission_request(captcha_detected=True))
        assert decision.outcome is SubmissionOutcome.PAUSE_ADAPTER
        assert decision.reasons == (ReasonCode.CAPTCHA_DETECTED,)
        assert decision.pause_adapter is True
        assert decision.telegram_alert is True
        assert decision.requires_approval is True
        assert decision.live_submission_allowed is False


def test_duplicate_is_refused() -> None:
    decision = engine(live_config()).evaluate_submission(submission_request(duplicate_exists=True))
    assert decision.outcome is SubmissionOutcome.REFUSED
    assert decision.reasons == (ReasonCode.DUPLICATE_EXISTS,)
    assert decision.live_submission_allowed is False


def test_bad_package_is_refused_even_in_dry_run() -> None:
    config = SafetyConfig(dry_run=True)
    not_ready = engine(config).evaluate_submission(submission_request(package_ready=False))
    assert not_ready.outcome is SubmissionOutcome.REFUSED
    assert ReasonCode.PACKAGE_NOT_READY in not_ready.reasons

    qa_failed = engine(config).evaluate_submission(submission_request(qa_passed=False))
    assert qa_failed.outcome is SubmissionOutcome.REFUSED
    assert ReasonCode.QA_FAILED in qa_failed.reasons

    both = engine(config).evaluate_submission(
        submission_request(package_ready=False, qa_passed=False)
    )
    assert set(both.reasons) == {ReasonCode.PACKAGE_NOT_READY, ReasonCode.QA_FAILED}


def test_live_mode_allows_fully_allowlisted_friendly_ats() -> None:
    decision = engine(live_config()).evaluate_submission(submission_request())
    assert decision.outcome is SubmissionOutcome.AUTO_SUBMIT_APPROVED
    assert decision.reasons == (ReasonCode.LIVE_ALLOWED,)
    assert decision.allowed is True
    assert decision.live_submission_allowed is True
    assert decision.requires_approval is False
    assert decision.dry_run is False


def test_score_below_70_is_staged_not_submitted() -> None:
    decision = engine(live_config()).evaluate_submission(submission_request(score=Decimal("69.99")))
    assert decision.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert ReasonCode.SCORE_BELOW_AUTO_SUBMIT_THRESHOLD in decision.reasons
    assert decision.live_submission_allowed is False
    assert decision.requires_approval is True


def test_exactly_70_meets_threshold() -> None:
    decision = engine(live_config()).evaluate_submission(submission_request(score=Decimal("70")))
    assert decision.outcome is SubmissionOutcome.AUTO_SUBMIT_APPROVED


def test_mode_off_stages_even_friendly_allowlisted_portal() -> None:
    decision = engine(live_config(auto_submit_mode="off")).evaluate_submission(submission_request())
    assert decision.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert ReasonCode.MODE_OFF in decision.reasons
    assert decision.live_submission_allowed is False


def test_probation_requires_approval_for_first_n_then_allows() -> None:
    config = live_config(auto_submit_mode="probation", auto_submit_probation_count=10)
    before = engine(config).evaluate_submission(submission_request(probation_completed_count=9))
    assert before.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert before.reasons == (ReasonCode.MODE_PROBATION_APPROVAL_REQUIRED,)

    at_limit = engine(config).evaluate_submission(submission_request(probation_completed_count=10))
    assert at_limit.outcome is SubmissionOutcome.AUTO_SUBMIT_APPROVED
    assert at_limit.reasons == (ReasonCode.MODE_PROBATION_COMPLETE,)
    assert at_limit.live_submission_allowed is True


def test_probation_zero_count_immediately_allows() -> None:
    config = live_config(auto_submit_mode="probation", auto_submit_probation_count=0)
    decision = engine(config).evaluate_submission(submission_request(probation_completed_count=0))
    assert decision.outcome is SubmissionOutcome.AUTO_SUBMIT_APPROVED


@pytest.mark.parametrize(
    ("slug", "adapter"),
    [
        ("workday", "workday"),
        ("internshala", "internshala"),
        ("linkedin", "linkedin"),
        ("naukri", "naukri"),
        ("unstop", "unstop"),
        ("wellfound", "wellfound"),
    ],
)
def test_gated_portals_never_auto_submit(slug: str, adapter: str) -> None:
    portal = gated_portal_snapshot(portal_slug=slug, adapter_name=adapter)
    decision = engine(live_config()).evaluate_submission(
        submission_request(portal=portal, score=100, adapter_in_allowlist=True)
    )
    assert decision.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert decision.reasons == (ReasonCode.PORTAL_GATED,)
    assert decision.live_submission_allowed is False
    assert decision.requires_approval is True


def test_unknown_portal_or_missing_policy_is_staged_only() -> None:
    decision = engine(live_config()).evaluate_submission(submission_request(portal=None))
    assert decision.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert decision.reasons == (ReasonCode.PORTAL_UNKNOWN,)
    assert decision.live_submission_allowed is False


def test_friendly_portal_without_auto_submit_approval_is_staged() -> None:
    portal = friendly_portal_snapshot(auto_submit_allowed=False, user_signed_off=False)
    decision = engine(live_config()).evaluate_submission(submission_request(portal=portal))
    assert decision.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert ReasonCode.PORTAL_NOT_AUTO_SUBMIT_ALLOWED in decision.reasons


def test_adapter_not_in_allowlist_is_staged() -> None:
    decision = engine(live_config()).evaluate_submission(
        submission_request(adapter_in_allowlist=False)
    )
    assert decision.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert decision.reasons == (ReasonCode.ADAPTER_NOT_ALLOWLISTED,)


def test_multiple_stage_reasons_are_reported_together() -> None:
    decision = engine(live_config(auto_submit_mode="off")).evaluate_submission(
        submission_request(
            adapter_in_allowlist=False,
            score=50,
        )
    )
    assert decision.outcome is SubmissionOutcome.STAGE_FOR_APPROVAL
    assert set(decision.reasons) == {
        ReasonCode.ADAPTER_NOT_ALLOWLISTED,
        ReasonCode.SCORE_BELOW_AUTO_SUBMIT_THRESHOLD,
        ReasonCode.MODE_OFF,
    }


def test_portal_policy_snapshot_rejects_illegal_auto_submit_combinations() -> None:
    with pytest.raises(ValueError):
        gated_portal_snapshot(auto_submit_allowed=True, login_policy=LoginPolicy.NONE)
    with pytest.raises(ValueError):
        friendly_portal_snapshot(robots_txt_checked=False)
    with pytest.raises(ValueError):
        friendly_portal_snapshot(user_signed_off=False)
    with pytest.raises(ValueError):
        friendly_portal_snapshot(login_policy=LoginPolicy.HUMAN_ONLY)
    with pytest.raises(ValueError):
        friendly_portal_snapshot(allowed_surfaces=())
    with pytest.raises(ValueError):
        friendly_portal_snapshot(rate_limit_per_hour=0)
    with pytest.raises(ValueError):
        PortalPolicySnapshot(
            portal_slug="",
            capability=PortalCapability.GATED,
            adapter_name="linkedin",
        )


def test_friendly_snapshot_auto_submit_allowlisted_flag() -> None:
    assert friendly_portal_snapshot().auto_submit_allowlisted is True
    assert friendly_portal_snapshot(auto_submit_allowed=False).auto_submit_allowlisted is False
    assert gated_portal_snapshot().auto_submit_allowlisted is False


def test_submission_request_validates_score() -> None:
    with pytest.raises(ValueError):
        submission_request(score=-1)
    with pytest.raises(ValueError):
        submission_request(score=101)
    with pytest.raises(ValueError):
        submission_request(probation_completed_count=-1)


def test_only_user_can_change_safety_settings() -> None:
    allowed = authorize_safety_change(
        ActorType.USER, "auto_submit_mode", AutoSubmitMode.OFF, "live"
    )
    assert allowed.allowed is True
    assert allowed.new_value is AutoSubmitMode.LIVE
    assert allowed.audit_required is True

    for actor in (ActorType.SYSTEM, ActorType.AGENT, ActorType.VOICE):
        denied = authorize_safety_change(actor, "auto_submit_mode", AutoSubmitMode.OFF, "live")
        assert denied.allowed is False
        assert denied.reasons == (ReasonCode.ACTOR_NOT_USER,)
        assert denied.audit_required is True
        assert denied.new_value == "live"


def test_safety_change_validation() -> None:
    bad_mode = authorize_safety_change(ActorType.USER, "auto_submit_mode", "off", "turbo")
    assert bad_mode.allowed is False
    assert bad_mode.reasons == (ReasonCode.INVALID_SETTING_VALUE,)

    bad_pause = authorize_safety_change(ActorType.USER, "automation_paused", False, "nope")
    assert bad_pause.allowed is False
    assert bad_pause.reasons == (ReasonCode.INVALID_SETTING_VALUE,)

    unknown = authorize_safety_change(ActorType.USER, "theme_color", "blue", "red")
    assert unknown.allowed is False
    assert unknown.reasons == (ReasonCode.UNKNOWN_SETTING,)

    cap = authorize_safety_change(ActorType.USER, "daily_llm_cost_cap_usd", Decimal("2"), "5")
    assert cap.allowed is True
    assert cap.new_value == Decimal("5")

    negative_cap = authorize_safety_change(
        ActorType.USER, "daily_llm_cost_cap_usd", Decimal("2"), "-1"
    )
    assert negative_cap.allowed is False


def test_engine_facade_exposes_safety_checks() -> None:
    policy = PolicyEngine(live_config())
    assert policy.config.auto_submit_mode is AutoSubmitMode.LIVE
    decision = policy.evaluate_submission(submission_request())
    assert decision.outcome is SubmissionOutcome.AUTO_SUBMIT_APPROVED
