"""ESTIMATED model cost = tokens x list price. Not a bill: the developer's Claude Code subscription is flat-rate.

List prices for claude-haiku-5-5 (USD per million tokens, prompts up to 100K tokens), from Anthropic's published
model table as cached on 2026-11-03: input 0.10, output 0.50. Cache writes are priced at 2x input (1-hour cache, which
the Claude Code CLI uses) and cache reads at 0.1x input. These multipliers reproduce the `total_cost_usd` the CLI
itself reported for a smoke-test call (2026-12-02), so the estimate matches the CLI's own list-price figure."""

from __future__ import annotations

MODEL = "claude-haiku-5-5"
PRICE_PER_MTOK = {
    "input_tokens": 0.10,
    "cache_creation_input_tokens": 0.20,
    "cache_read_input_tokens": 0.01,
    "output_tokens": 0.50,
}


def estimate_usd(usage: dict[str, int]) -> float:
    return sum(int(usage.get(k, 0)) * price for k, price in PRICE_PER_MTOK.items()) / 1_000_000


def chars_to_tokens(chars: int) -> int:
    """Rough token estimate for the offline stand-in (about 4 characters per token)."""
    return max(1, chars // 4)
