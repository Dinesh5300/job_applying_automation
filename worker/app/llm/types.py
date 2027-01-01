"""Typed LLM router contracts (pure types, provider-agnostic)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol

from app.policy.budget import BudgetDecision


class LlmTier(StrEnum):
    CHEAP = "cheap"
    STRONG = "strong"


class LlmError(Exception):
    """Base error for LLM router failures."""


class LlmNotConfiguredError(LlmError):
    """Raised when no LLM provider/API key is configured."""


class LlmConfigurationError(LlmError):
    """Raised when model/pricing configuration is invalid (fail closed)."""


class LlmProviderError(LlmError):
    """Provider-side failure (network, HTTP status, malformed provider response)."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LlmBudgetExceededError(LlmError):
    """Raised when the daily IST-day cost cap hard-stops LLM calls."""

    def __init__(self, decision: BudgetDecision) -> None:
        super().__init__(decision.reason)
        self.decision = decision


@dataclass(frozen=True)
class LlmRequest:
    tier: LlmTier | str
    purpose: str
    prompt: str
    system: str = ""
    response_schema: dict[str, Any] | None = None
    temperature: float = 0.0
    max_output_tokens: int | None = None
    agent_run_id: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "tier", LlmTier(self.tier))
        purpose = self.purpose.strip()
        if not purpose:
            raise ValueError("purpose is required")
        object.__setattr__(self, "purpose", purpose)
        if not self.prompt.strip():
            raise ValueError("prompt is required")
        if not 0.0 <= float(self.temperature) <= 2.0:
            raise ValueError("temperature must be between 0 and 2")
        if self.max_output_tokens is not None and self.max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be > 0")
        if self.response_schema is not None and not isinstance(self.response_schema, dict):
            raise ValueError("response_schema must be a JSON schema dict")


@dataclass(frozen=True)
class LlmProviderResult:
    text: str
    prompt_tokens: int
    completion_tokens: int
    request_id: str | None = None

    def __post_init__(self) -> None:
        for field_name in ("prompt_tokens", "completion_tokens"):
            value = getattr(self, field_name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{field_name} must be an integer >= 0")


@dataclass(frozen=True)
class LlmResponse:
    text: str
    tier: LlmTier
    model: str
    purpose: str
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Decimal
    request_id: str | None
    budget: BudgetDecision


class LlmProvider(Protocol):
    """Minimal synchronous provider interface (tests use deterministic fakes)."""

    def generate(
        self,
        *,
        model: str,
        system: str,
        prompt: str,
        response_schema: dict[str, Any] | None = None,
        temperature: float = 0.0,
        max_output_tokens: int | None = None,
    ) -> LlmProviderResult: ...
