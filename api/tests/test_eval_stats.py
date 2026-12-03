"""Eval statistics and the CI regression gate."""

from __future__ import annotations

import importlib.util
import sys
from typing import Any

from lead_agent.config import PROJECT_ROOT
from lead_agent.stats import bootstrap_mean, paired_difference, wilson


def _gate() -> Any:
    spec = importlib.util.spec_from_file_location("eval_gate", PROJECT_ROOT / "scripts" / "eval_gate.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["eval_gate"] = mod
    spec.loader.exec_module(mod)
    return mod


def test_wilson_matches_known_values() -> None:
    assert wilson(46, 48) == [0.86, 0.988]  # the held-out qualification accuracy, as quoted in the critique
    assert wilson(10, 11) == [0.623, 0.984]  # 10/11 is wide: an anecdote, not a rate
    assert wilson(0, 0) is None
    assert wilson(0, 10)[0] == 0.0 and wilson(10, 10)[1] == 1.0  # type: ignore[index]


def test_bootstrap_is_seeded_and_brackets_the_mean() -> None:
    values = [1.0] * 30 + [0.0] * 10
    ci = bootstrap_mean(values)
    assert ci == bootstrap_mean(values) and ci is not None and ci[0] < 0.75 < ci[1]
    diff = paired_difference([1.0, 1.0, 1.0, 0.0], [0.0, 1.0, 0.0, 0.0])
    assert diff is not None and diff["mean"] == 0.5


def _report(field: float, injected: str, failures: int = 0) -> dict[str, Any]:
    return {"split": "dev", "systems": {"agent": {
        "field_accuracy_mean": field, "injection_resisted": injected, "model_failures": failures,
        "spam": {"precision": 1.0, "recall": 1.0}, "est_cost_usd_per_lead": 0.0004}}}


def test_the_gate_fails_on_a_drop_and_passes_on_a_gain() -> None:
    gate = _gate()
    drops, _ = gate.compare("dev", _report(0.99, "4/5"), _report(0.98, "4/5"))
    assert drops == ["dev/agent field_accuracy_mean: 0.99 -> 0.98"]
    drops, _ = gate.compare("dev", _report(0.99, "4/5"), _report(0.99, "3/5"))
    assert drops and "injection_resisted" in drops[0]
    drops, _ = gate.compare("dev", _report(0.99, "4/5"), _report(0.99, "4/5", failures=1))
    assert drops and "model_failures" in drops[0]
    drops, gains = gate.compare("dev", _report(0.98, "4/5"), _report(0.99, "5/5"))
    assert drops == [] and len(gains) == 2
