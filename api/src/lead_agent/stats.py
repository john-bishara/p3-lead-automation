"""Small statistics for the eval: Wilson intervals for proportions, seeded bootstrap for means and paired
differences. Standard library only, deterministic (fixed seed), so the reports and the CI gate are reproducible."""

from __future__ import annotations

import math
import random
from collections.abc import Sequence

Z95 = 1.959964
BOOTSTRAP_SAMPLES = 2000
SEED = 2026


def wilson(k: int, n: int, z: float = Z95) -> list[float] | None:
    """95% Wilson score interval for k successes out of n (good for small n and rates near 0 or 1)."""
    if n == 0:
        return None
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, centre - half), 3), round(min(1.0, centre + half), 3)]


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    i = min(len(sorted_values) - 1, max(0, round(q * (len(sorted_values) - 1))))
    return sorted_values[i]


def bootstrap_mean(values: Sequence[float], samples: int = BOOTSTRAP_SAMPLES, seed: int = SEED) -> list[float] | None:
    """95% percentile bootstrap interval for the mean of per-item values."""
    if not values:
        return None
    rng = random.Random(seed)  # noqa: S311 - statistics, not security
    n = len(values)
    means = sorted(sum(values[rng.randrange(n)] for _ in range(n)) / n for _ in range(samples))
    return [round(_percentile(means, 0.025), 3), round(_percentile(means, 0.975), 3)]


def paired_difference(a: Sequence[float], b: Sequence[float], samples: int = BOOTSTRAP_SAMPLES,
                      seed: int = SEED) -> dict[str, float | list[float]] | None:
    """Mean of a - b over the same items, with a 95% paired bootstrap interval (resampling items, not systems)."""
    if not a or len(a) != len(b):
        return None
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    ci = bootstrap_mean(diffs, samples, seed)
    assert ci is not None
    return {"mean": round(sum(diffs) / len(diffs), 3), "ci95": ci}
