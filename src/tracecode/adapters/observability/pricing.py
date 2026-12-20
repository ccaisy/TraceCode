"""Default price table (USD per million tokens) for cost estimates.

Estimates only - override or extend in settings.json:

    {"pricing": {"deepseek-flash": {"input": 0.3, "output": 1.2, "cache_read": 0.006}}}

Sources (checked 2026-11-29):
- Anthropic: first-party API list prices. Cache writes use the 5-minute TTL
  rate (1.25x input), which is what `cache_control: ephemeral` writes.
- DeepSeek: peak-hour rates as reported by third-party guides (DeepSeek's own
  pricing page could not be fetched); off-peak is half. DeepSeek does not bill
  cache writes separately, so cache_write = input (a miss).
"""

from __future__ import annotations

from ...domain import ModelPrice

DEFAULT_PRICES: dict[str, ModelPrice] = {
    # Anthropic
    "claude-fable-5-2": ModelPrice(input=8.00, output=40.00, cache_read=0.20, cache_write=10.00),
    "claude-opus-5-5": ModelPrice(input=4.00, output=20.00, cache_read=0.20, cache_write=5.00),
    "claude-sonnet-5-5": ModelPrice(input=2.00, output=10.00, cache_read=0.10, cache_write=2.50),
    "claude-haiku-5-5": ModelPrice(input=0.10, output=0.50, cache_read=0.01, cache_write=0.125),
    # DeepSeek (peak)
    "deepseek-flash": ModelPrice(input=0.30, output=1.20, cache_read=0.006, cache_write=0.30),
    "deepseek-v4-pro": ModelPrice(input=1.32, output=3.96, cache_read=0.044, cache_write=1.32),
    # Offline tests
    "fake-model": ModelPrice(input=0.0, output=0.0, cache_read=0.0, cache_write=0.0),
}


def parse_prices(data: object, source: str = "settings") -> dict[str, ModelPrice]:
    """`{"model": {"input": x, "output": y, "cache_read": z, "cache_write": w}}`;
    cache_read defaults to input, cache_write to input."""
    if not isinstance(data, dict):
        raise ValueError(f"{source}: 'pricing' must be an object")
    out: dict[str, ModelPrice] = {}
    for model, entry in data.items():
        if not isinstance(entry, dict) or not {"input", "output"} <= entry.keys():
            raise ValueError(f"{source}: pricing.{model} needs at least 'input' and 'output'")
        unknown = set(entry) - {"input", "output", "cache_read", "cache_write"}
        if unknown:
            raise ValueError(f"{source}: pricing.{model} has unknown keys {sorted(unknown)}")
        try:
            values = {k: float(v) for k, v in entry.items()}
        except (TypeError, ValueError) as e:
            raise ValueError(f"{source}: pricing.{model} values must be numbers") from e
        out[model] = ModelPrice(
            input=values["input"],
            output=values["output"],
            cache_read=values.get("cache_read", values["input"]),
            cache_write=values.get("cache_write", values["input"]),
        )
    return out
