"""Token prices and cost estimation (pure)."""

from __future__ import annotations

from dataclasses import dataclass

from .policy import Usage

_PER = 1_000_000


@dataclass(frozen=True, slots=True)
class ModelPrice:
    """USD per million tokens. `input` is the uncached rate; a cache write the
    provider does not bill separately should be priced at `input`."""

    input: float
    output: float
    cache_read: float
    cache_write: float

    def cost(self, usage: Usage) -> float:
        return (
            usage.uncached_input_tokens * self.input
            + usage.cache_read_tokens * self.cache_read
            + usage.cache_write_tokens * self.cache_write
            + usage.output_tokens * self.output
        ) / _PER

    def cost_without_cache(self, usage: Usage) -> float:
        """What the same tokens would cost if every input token were uncached."""
        return (usage.input_tokens * self.input + usage.output_tokens * self.output) / _PER
