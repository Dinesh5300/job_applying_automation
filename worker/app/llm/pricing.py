"""Model pricing table used for daily LLM cost-cap accounting.

Prices are USD per 1 million tokens. Unknown models fail closed (configuration
error) so the daily cap cannot be bypassed by pointing the router at an
unpriced model without registering pricing for it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

_USD_QUANTUM = Decimal("0.000001")


@dataclass(frozen=True)
class ModelPricing:
    input_usd_per_million: Decimal
    output_usd_per_million: Decimal

    def __post_init__(self) -> None:
        for field_name in ("input_usd_per_million", "output_usd_per_million"):
            value = getattr(self, field_name)
            if value < 0:
                raise ValueError(f"{field_name} must be >= 0")

    def estimate_cost(self, prompt_tokens: int, completion_tokens: int) -> Decimal:
        if prompt_tokens < 0 or completion_tokens < 0:
            raise ValueError("token counts must be >= 0")
        million = Decimal(1_000_000)
        cost = (
            Decimal(prompt_tokens) * self.input_usd_per_million
            + Decimal(completion_tokens) * self.output_usd_per_million
        ) / million
        return cost.quantize(_USD_QUANTUM, rounding=ROUND_HALF_UP)


DEFAULT_PRICING: dict[str, ModelPricing] = {
    # Current defaults (paid-tier list prices, USD per 1M tokens; output includes thinking tokens).
    "gemini-3.5-flash-lite": ModelPricing(Decimal("0.30"), Decimal("2.50")),
    "gemini-helium": ModelPricing(Decimal("1.50"), Decimal("7.50")),
    "gemini-3.8-flash": ModelPricing(Decimal("1.50"), Decimal("7.50")),
    # Legacy models kept registered for historical usage rows/rollback.
    "gemini-2.5-flash-lite": ModelPricing(Decimal("0.10"), Decimal("0.40")),
    "gemini-2.5-flash": ModelPricing(Decimal("0.30"), Decimal("2.50")),
    "gemini-2.5-pro": ModelPricing(Decimal("1.25"), Decimal("10.00")),
    "gemini-2.0-flash": ModelPricing(Decimal("0.10"), Decimal("0.40")),
}
