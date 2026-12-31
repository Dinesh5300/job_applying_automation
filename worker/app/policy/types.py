"""Policy value types: safety config, portal policy snapshot, requests, decisions.

These types are pure (no env/DB/network access) so the policy engine is deterministic
and exhaustively unit-testable.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from enum import StrEnum

# Ranking thresholds from AGENTS.md / job-platform-rules.
TELEGRAM_ALERT_MIN_SCORE = Decimal("80")
TAILOR_MIN_SCORE = Decimal("60")
AUTO_SUBMIT_MIN_SCORE = Decimal("70")

# Safety defaults (AGENTS.md "Safety defaults (v2)").
DEFAULT_AUTO_SUBMIT_PROBATION_COUNT = 10
DEFAULT_DAILY_LLM_COST_CAP_USD = Decimal("2")


class AutoSubmitMode(StrEnum):
    OFF = "off"
    PROBATION = "probation"
    LIVE = "live"


class PortalCapability(StrEnum):
    FRIENDLY_ATS = "friendly_ats"
    GATED = "gated"


class LoginPolicy(StrEnum):
    NONE = "none"
    HUMAN_ONLY = "human_only"
    FORBIDDEN = "forbidden"


class ActorType(StrEnum):
    USER = "user"
    SYSTEM = "system"
    AGENT = "agent"
    VOICE = "voice"


class FactKind(StrEnum):
    PROVEN_SKILL = "proven_skill"
    ROADMAP_SKILL = "roadmap_skill"
    PROJECT = "project"
    EXPERIENCE = "experience"
    EDUCATION = "education"
    CERTIFICATION = "certification"


class FactStatus(StrEnum):
    UNVERIFIED = "unverified"
    VERIFIED = "verified"
    REJECTED = "rejected"


class SubmissionOutcome(StrEnum):
    DRY_RUN_ACCEPTED = "dry_run_accepted"
    AUTO_SUBMIT_APPROVED = "auto_submit_approved"
    STAGE_FOR_APPROVAL = "stage_for_approval"
    REFUSED = "refused"
    PAUSE_ADAPTER = "pause_adapter"


class ReasonCode(StrEnum):
    AUTOMATION_PAUSED = "automation_paused"
    CAPTCHA_DETECTED = "captcha_detected"
    DUPLICATE_EXISTS = "duplicate_exists"
    PACKAGE_NOT_READY = "package_not_ready"
    QA_FAILED = "qa_failed"
    DRY_RUN_SIMULATED = "dry_run_simulated"
    PORTAL_UNKNOWN = "portal_unknown"
    PORTAL_GATED = "portal_gated"
    PORTAL_NOT_AUTO_SUBMIT_ALLOWED = "portal_not_auto_submit_allowed"
    ADAPTER_NOT_ALLOWLISTED = "adapter_not_allowlisted"
    SCORE_BELOW_AUTO_SUBMIT_THRESHOLD = "score_below_auto_submit_threshold"
    MODE_OFF = "mode_off"
    MODE_PROBATION_APPROVAL_REQUIRED = "mode_probation_approval_required"
    MODE_PROBATION_COMPLETE = "mode_probation_complete"
    LIVE_ALLOWED = "live_allowed"
    ACTOR_NOT_USER = "actor_not_user"
    UNKNOWN_SETTING = "unknown_setting"
    INVALID_SETTING_VALUE = "invalid_setting_value"


def _as_decimal(value: Decimal | int | float | str, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must be a number, not bool")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{field_name} is not a valid decimal: {value!r}") from exc
    if not result.is_finite():
        raise ValueError(f"{field_name} must be finite")
    return result


@dataclass(frozen=True)
class SafetyConfig:
    """Runtime safety flags. Defaults are the approved safe defaults."""

    dry_run: bool = True
    auto_submit_mode: AutoSubmitMode = AutoSubmitMode.OFF
    auto_submit_probation_count: int = DEFAULT_AUTO_SUBMIT_PROBATION_COUNT
    voice_enabled: bool = False
    automation_paused: bool = False
    daily_llm_cost_cap_usd: Decimal = DEFAULT_DAILY_LLM_COST_CAP_USD

    def __post_init__(self) -> None:
        if not isinstance(self.dry_run, bool):
            raise ValueError("dry_run must be a bool")
        if not isinstance(self.voice_enabled, bool):
            raise ValueError("voice_enabled must be a bool")
        if not isinstance(self.automation_paused, bool):
            raise ValueError("automation_paused must be a bool")
        mode = AutoSubmitMode(self.auto_submit_mode)
        object.__setattr__(self, "auto_submit_mode", mode)
        count = self.auto_submit_probation_count
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("auto_submit_probation_count must be an integer >= 0")
        cap = _as_decimal(self.daily_llm_cost_cap_usd, "daily_llm_cost_cap_usd")
        if cap < 0:
            raise ValueError("daily_llm_cost_cap_usd must be >= 0")
        object.__setattr__(self, "daily_llm_cost_cap_usd", cap)


@dataclass(frozen=True)
class PortalPolicySnapshot:
    """Immutable view of a portal_policies row (mirrors DB guard constraints)."""

    portal_slug: str
    capability: PortalCapability
    adapter_name: str
    allowed_surfaces: tuple[str, ...] = ()
    robots_txt_checked: bool = False
    rate_limit_per_hour: int | None = None
    login_policy: LoginPolicy = LoginPolicy.FORBIDDEN
    auto_submit_allowed: bool = False
    user_signed_off: bool = False

    def __post_init__(self) -> None:
        if not self.portal_slug.strip():
            raise ValueError("portal_slug is required")
        if not self.adapter_name.strip():
            raise ValueError("adapter_name is required")
        capability = PortalCapability(self.capability)
        login_policy = LoginPolicy(self.login_policy)
        object.__setattr__(self, "capability", capability)
        object.__setattr__(self, "login_policy", login_policy)
        if self.rate_limit_per_hour is not None and self.rate_limit_per_hour <= 0:
            raise ValueError("rate_limit_per_hour must be > 0 when set")
        if self.auto_submit_allowed:
            if capability is not PortalCapability.FRIENDLY_ATS:
                raise ValueError("a gated portal can never allow auto-submit")
            if login_policy is not LoginPolicy.NONE:
                raise ValueError("auto-submit requires login_policy='none'")
            if not self.robots_txt_checked:
                raise ValueError("auto-submit requires a robots.txt check")
            if not self.user_signed_off:
                raise ValueError("auto-submit requires explicit user sign-off")
            if not self.allowed_surfaces:
                raise ValueError("auto-submit requires at least one allowed surface")

    @property
    def auto_submit_allowlisted(self) -> bool:
        """True only when every onboarding requirement for auto-submit is satisfied."""
        return (
            self.capability is PortalCapability.FRIENDLY_ATS
            and self.auto_submit_allowed
            and self.login_policy is LoginPolicy.NONE
            and self.robots_txt_checked
            and self.user_signed_off
            and bool(self.allowed_surfaces)
        )


@dataclass(frozen=True)
class SubmissionRequest:
    """All facts the engine needs before any submit/stage decision."""

    portal: PortalPolicySnapshot | None
    adapter_in_allowlist: bool = False
    captcha_detected: bool = False
    package_ready: bool = True
    qa_passed: bool = True
    score: Decimal = Decimal("0")
    duplicate_exists: bool = False
    probation_completed_count: int = 0

    def __post_init__(self) -> None:
        score = _as_decimal(self.score, "score")
        if score < 0 or score > 100:
            raise ValueError("score must be between 0 and 100")
        object.__setattr__(self, "score", score)
        if isinstance(self.probation_completed_count, bool) or (
            not isinstance(self.probation_completed_count, int)
            or self.probation_completed_count < 0
        ):
            raise ValueError("probation_completed_count must be an integer >= 0")


@dataclass(frozen=True)
class PolicyDecision:
    outcome: SubmissionOutcome
    reasons: tuple[ReasonCode, ...]
    requires_approval: bool
    live_submission_allowed: bool
    dry_run: bool
    telegram_alert: bool = False
    pause_adapter: bool = False

    @property
    def allowed(self) -> bool:
        return self.outcome in (
            SubmissionOutcome.DRY_RUN_ACCEPTED,
            SubmissionOutcome.AUTO_SUBMIT_APPROVED,
        )

    @property
    def refused(self) -> bool:
        return self.outcome is SubmissionOutcome.REFUSED


@dataclass(frozen=True)
class SafetyChangeDecision:
    allowed: bool
    reasons: tuple[ReasonCode, ...]
    setting: str
    old_value: object
    new_value: object
    audit_required: bool = True
