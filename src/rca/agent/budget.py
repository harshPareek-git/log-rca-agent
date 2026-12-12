"""Per-investigation budgets: wall clock, tool calls, tokens and dollars.

    budget = Budget.from_settings(settings)
    budget.add_usage(message.model, message.usage)    # after every response
    budget.tool_called()                                # after every tool call
    if (reason := budget.exceeded()) is not None: ...   # "tool_calls", "tokens", "cost" or "wall_clock"

Cost is computed per response from its own `model` (a server-side fallback can answer with a
different model) and that model's list prices, including cache writes and reads.
"""

import time
from dataclasses import dataclass, field
from typing import Any

from rca.config import Settings

USAGE_KEYS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float
    cache_write: float  # 5-minute cache writes


PRICES: dict[str, Price] = {
    "claude-opus-5-5": Price(4.0, 20.0, 0.20, 5.0),
    "claude-fable-5-2": Price(8.0, 40.0, 0.20, 10.0),
    "claude-sonnet-5-5": Price(2.0, 10.0, 0.10, 2.5),
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01, 0.125),
}
UNKNOWN_PRICE = PRICES["claude-fable-5-2"]  # an unknown model is costed high, never as free


def price_of(model: str) -> tuple[Price, bool]:
    """(price, known): matches dated ids too, e.g. claude-opus-5-5-20261001."""
    for name, price in PRICES.items():
        if model == name or model.startswith(f"{name}-"):
            return price, True
    return UNKNOWN_PRICE, False


def cost_of(model: str, usage: dict[str, int]) -> float:
    price, _known = price_of(model)
    return (usage.get("input_tokens", 0) * price.input + usage.get("output_tokens", 0) * price.output
            + usage.get("cache_creation_input_tokens", 0) * price.cache_write
            + usage.get("cache_read_input_tokens", 0) * price.cache_read) / 1_000_000


def usage_dict(usage: Any) -> dict[str, int]:
    return {k: int(getattr(usage, k, 0) or 0) for k in USAGE_KEYS}


@dataclass
class Budget:
    max_seconds: float
    max_tool_calls: int
    max_tokens: int  # input (cached or not) + output, summed over every response
    max_cost_usd: float
    started: float = field(default_factory=time.monotonic)
    tool_calls: int = 0
    usage: dict[str, int] = field(default_factory=lambda: dict.fromkeys(USAGE_KEYS, 0))
    cost_usd: float = 0.0
    unpriced_models: set[str] = field(default_factory=set)

    @classmethod
    def from_settings(cls, settings: Settings) -> "Budget":
        return cls(max_seconds=settings.agent_max_seconds, max_tool_calls=settings.agent_max_tool_calls,
                   max_tokens=settings.agent_max_total_tokens, max_cost_usd=settings.agent_max_cost_usd)

    def add_usage(self, model: str, usage: Any) -> None:
        counts = usage if isinstance(usage, dict) else usage_dict(usage)
        for key in USAGE_KEYS:
            self.usage[key] += int(counts.get(key, 0) or 0)
        self.cost_usd += cost_of(model, counts)
        if not price_of(model)[1]:
            self.unpriced_models.add(model)

    def tool_called(self) -> None:
        self.tool_calls += 1

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started

    @property
    def remaining_seconds(self) -> float:
        return max(0.0, self.max_seconds - self.elapsed)

    @property
    def tokens(self) -> int:
        return sum(self.usage.values())

    def exceeded(self) -> str | None:
        """The first cap reached, or None."""
        if self.cost_usd >= self.max_cost_usd:
            return "cost"
        if self.tokens >= self.max_tokens:
            return "tokens"
        if self.tool_calls >= self.max_tool_calls:
            return "tool_calls"
        if self.elapsed >= self.max_seconds:
            return "wall_clock"
        return None

    def summary(self) -> dict[str, Any]:
        return {"seconds": round(self.elapsed, 1), "tool_calls": self.tool_calls, "tokens": self.tokens,
                "cost_usd": round(self.cost_usd, 6),
                "limits": {"seconds": self.max_seconds, "tool_calls": self.max_tool_calls, "tokens": self.max_tokens,
                           "cost_usd": self.max_cost_usd},
                "unpriced_models": sorted(self.unpriced_models)}
