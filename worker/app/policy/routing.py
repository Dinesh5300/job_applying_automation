"""Submission routing and safety-change rules (executable truth).

Routing order (see AGENTS.md + job-platform-rules):
  global kill switch -> CAPTCHA hard pause -> duplicate refusal -> package QA refusal
  -> DRY_RUN simulation -> live routing (unknown/gated stage only; friendly ATS only with
  portal policy + adapter allowlist + score >= 70 + mode allowing it).
"""

from __future__ import annotations

from decimal import Decimal

from app.policy.types import (
    AUTO_SUBMIT_MIN_SCORE,
    ActorType,
    AutoSubmitMode,
    PolicyDecision,
    PortalCapability,
    ReasonCode,
    SafetyChangeDecision,
    SafetyConfig,
    SubmissionOutcome,
    SubmissionRequest,
)

# Every one of these settings may only be changed by the user and is written to audit_log.
USER_ONLY_SETTINGS: frozenset[str] = frozenset(
    {
        "dry_run",
        "auto_submit_mode",
        "auto_submit_probation_count",
        "auto_submit_adapter_allowlist",
        "voice_enabled",
        "automation_paused",
        "daily_llm_cost_cap_usd",
    }
)


def _decision(
    outcome: SubmissionOutcome,
    reasons: tuple[ReasonCode, ...],
    *,
    requires_approval: bool,
    live: bool,
    dry_run: bool,
    telegram_alert: bool = False,
    pause_adapter: bool = False,
) -> PolicyDecision:
    return PolicyDecision(
        outcome=outcome,
        reasons=reasons,
        requires_approval=requires_approval,
        live_submission_allowed=live,
        dry_run=dry_run,
        telegram_alert=telegram_alert,
        pause_adapter=pause_adapter,
    )


def evaluate_submission(request: SubmissionRequest, config: SafetyConfig) -> PolicyDecision:
    """Return the routing decision for a single submission attempt."""
    # 1. Global kill switch stops everything (scouting, tailoring, submitting).
    if config.automation_paused:
        return _decision(
            SubmissionOutcome.REFUSED,
            (ReasonCode.AUTOMATION_PAUSED,),
            requires_approval=False,
            live=False,
            dry_run=config.dry_run,
        )

    # 2. Any CAPTCHA/login/2FA event pauses the adapter and alerts. Package goes to approval.
    if request.captcha_detected:
        return _decision(
            SubmissionOutcome.PAUSE_ADAPTER,
            (ReasonCode.CAPTCHA_DETECTED,),
            requires_approval=True,
            live=False,
            dry_run=config.dry_run,
            telegram_alert=True,
            pause_adapter=True,
        )

    # 3. Duplicates are refused (re-checked immediately before any submit).
    if request.duplicate_exists:
        return _decision(
            SubmissionOutcome.REFUSED,
            (ReasonCode.DUPLICATE_EXISTS,),
            requires_approval=False,
            live=False,
            dry_run=config.dry_run,
        )

    # 4. An unready or QA-failed package is never submitted.
    package_reasons: list[ReasonCode] = []
    if not request.package_ready:
        package_reasons.append(ReasonCode.PACKAGE_NOT_READY)
    if not request.qa_passed:
        package_reasons.append(ReasonCode.QA_FAILED)
    if package_reasons:
        return _decision(
            SubmissionOutcome.REFUSED,
            tuple(package_reasons),
            requires_approval=False,
            live=False,
            dry_run=config.dry_run,
        )

    # 5. Dry run: simulate the full pipeline without any live submission.
    if config.dry_run:
        return _decision(
            SubmissionOutcome.DRY_RUN_ACCEPTED,
            (ReasonCode.DRY_RUN_SIMULATED,),
            requires_approval=False,
            live=False,
            dry_run=True,
        )

    # 6. Live routing. Unknown portal or missing policy is treated as gated (stage only).
    portal = request.portal
    if portal is None:
        return _decision(
            SubmissionOutcome.STAGE_FOR_APPROVAL,
            (ReasonCode.PORTAL_UNKNOWN,),
            requires_approval=True,
            live=False,
            dry_run=False,
        )
    if portal.capability is PortalCapability.GATED:
        return _decision(
            SubmissionOutcome.STAGE_FOR_APPROVAL,
            (ReasonCode.PORTAL_GATED,),
            requires_approval=True,
            live=False,
            dry_run=False,
        )

    stage_reasons: list[ReasonCode] = []
    if not portal.auto_submit_allowlisted:
        stage_reasons.append(ReasonCode.PORTAL_NOT_AUTO_SUBMIT_ALLOWED)
    if request.adapter_in_allowlist is not True:
        stage_reasons.append(ReasonCode.ADAPTER_NOT_ALLOWLISTED)
    if request.score < AUTO_SUBMIT_MIN_SCORE:
        stage_reasons.append(ReasonCode.SCORE_BELOW_AUTO_SUBMIT_THRESHOLD)

    mode = config.auto_submit_mode
    if mode is AutoSubmitMode.OFF:
        stage_reasons.append(ReasonCode.MODE_OFF)
    elif (
        mode is AutoSubmitMode.PROBATION
        and request.probation_completed_count < config.auto_submit_probation_count
    ):
        stage_reasons.append(ReasonCode.MODE_PROBATION_APPROVAL_REQUIRED)

    if stage_reasons:
        return _decision(
            SubmissionOutcome.STAGE_FOR_APPROVAL,
            tuple(stage_reasons),
            requires_approval=True,
            live=False,
            dry_run=False,
        )

    allowed_reason = (
        ReasonCode.LIVE_ALLOWED
        if mode is AutoSubmitMode.LIVE
        else ReasonCode.MODE_PROBATION_COMPLETE
    )
    return _decision(
        SubmissionOutcome.AUTO_SUBMIT_APPROVED,
        (allowed_reason,),
        requires_approval=False,
        live=True,
        dry_run=False,
    )


def _validate_setting_value(setting: str, value: object) -> object:
    if setting == "auto_submit_mode":
        return AutoSubmitMode(str(value))
    if setting in {"dry_run", "voice_enabled", "automation_paused"}:
        if not isinstance(value, bool):
            raise ValueError(f"{setting} must be a bool")
        return value
    if setting == "auto_submit_probation_count":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("auto_submit_probation_count must be an integer >= 0")
        return value
    if setting == "daily_llm_cost_cap_usd":
        cap = Decimal(str(value))
        if cap < 0:
            raise ValueError("daily_llm_cost_cap_usd must be >= 0")
        return cap
    if setting == "auto_submit_adapter_allowlist":
        if isinstance(value, (str, list, tuple, set, frozenset)):
            return value
        raise ValueError("auto_submit_adapter_allowlist must be a string or collection")
    raise KeyError(setting)


def authorize_safety_change(
    actor_type: ActorType | str,
    setting: str,
    current_value: object,
    new_value: object,
) -> SafetyChangeDecision:
    """Only the user may change safety settings; every attempt is auditable."""
    actor = ActorType(actor_type)
    normalized_setting = setting.strip().lower()
    if normalized_setting not in USER_ONLY_SETTINGS:
        return SafetyChangeDecision(
            allowed=False,
            reasons=(ReasonCode.UNKNOWN_SETTING,),
            setting=normalized_setting,
            old_value=current_value,
            new_value=new_value,
        )
    if actor is not ActorType.USER:
        return SafetyChangeDecision(
            allowed=False,
            reasons=(ReasonCode.ACTOR_NOT_USER,),
            setting=normalized_setting,
            old_value=current_value,
            new_value=new_value,
        )
    try:
        validated = _validate_setting_value(normalized_setting, new_value)
    except (ValueError, ArithmeticError, KeyError):
        return SafetyChangeDecision(
            allowed=False,
            reasons=(ReasonCode.INVALID_SETTING_VALUE,),
            setting=normalized_setting,
            old_value=current_value,
            new_value=new_value,
        )
    return SafetyChangeDecision(
        allowed=True,
        reasons=(),
        setting=normalized_setting,
        old_value=current_value,
        new_value=validated,
    )
