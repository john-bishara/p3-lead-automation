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
    drops, _ = gate.compare("x", _report(0.99, "4/5"), _report(0.98, "4/5"))
    assert drops == ["x/agent field_accuracy_mean: 0.99 -> 0.98"]
    drops, _ = gate.compare("x", _report(0.99, "4/5"), _report(0.99, "3/5"))
    assert drops and "injection_resisted" in drops[0]
    drops, _ = gate.compare("x", _report(0.99, "4/5"), _report(0.99, "4/5", failures=1))
    assert drops and "model_failures" in drops[0]
    drops, gains = gate.compare("x", _report(0.98, "4/5"), _report(0.99, "5/5"))
    assert drops == [] and len(gains) == 2


def test_the_gate_fails_when_a_metric_or_a_system_disappears() -> None:
    gate = _gate()
    old = _report(0.99, "4/5")
    gone = _report(0.99, "4/5")
    del gone["systems"]["agent"]["spam"]
    drops, _ = gate.compare("x", old, gone)
    assert any("spam.precision" in d and "missing" in d for d in drops)
    nulled = _report(0.99, "4/5")
    nulled["systems"]["agent"]["field_accuracy_mean"] = None
    nulled["systems"]["agent"]["est_cost_usd_per_lead"] = None
    drops, _ = gate.compare("x", old, nulled)
    assert any("field_accuracy_mean" in d for d in drops) and any("cost" in d for d in drops)
    drops, _ = gate.compare("dev", old, old)  # dev expects agent AND rules: the baseline lacks rules
    assert any("dev/rules: system missing" in d for d in drops)


def test_the_gate_fails_without_a_baseline(monkeypatch: Any, tmp_path: Any) -> None:
    gate = _gate()
    monkeypatch.setattr(gate, "REPORTS", tmp_path)  # no reports at all
    monkeypatch.setattr(gate, "evaluate", lambda *a, **k: {"systems": {}})
    assert gate.main([]) == 1


def test_the_sweep_agrees_with_the_report_it_belongs_to() -> None:
    import json

    for split in ("dev", "heldout"):
        report = json.loads((PROJECT_ROOT / "docs" / "eval" / f"{split}.json").read_text(encoding="utf-8"))
        agent = report["systems"]["agent"]
        base = next(r for r in agent["review_sweep"] if r["confidence_below"] == 0.0 and not r["or_rules_disagree"])
        assert base["missed_reviews"] == agent["review_queue"]["fn"]  # no gate = today's routing
        everyone = next(r for r in agent["review_sweep"] if r["confidence_below"] > 1)
        assert everyone["auto_share"] == 0 and everyone["missed_reviews"] == 0
        for row in agent["review_sweep"]:
            assert row["auto_share"] + row["review_share"] <= 1.0


def test_sweep_on_hand_made_records() -> None:
    from lead_agent.eval import sweep

    def rec(i: int, auto: bool, conf: float, review_gold: bool = False, qual: bool | None = True,
            disagrees: bool = False) -> dict[str, Any]:
        return {"id": str(i), "lead": True, "auto": auto, "review_pred": not auto, "review_gold": review_gold,
                "confidence": conf, "disagrees": disagrees, "qual_right": qual, "fields_all_right": qual is not False}

    rows = sweep([rec(1, True, 0.95), rec(2, True, 0.7, review_gold=True, qual=False), rec(3, False, 0.9),
                  rec(4, True, 0.9, disagrees=True)])
    none = next(r for r in rows if r["confidence_below"] == 0.0 and not r["or_rules_disagree"])
    assert (none["auto_share"], none["missed_reviews"], none["crm_tier_errors"]) == (0.75, 1, 1)
    gate8 = next(r for r in rows if r["confidence_below"] == 0.8 and not r["or_rules_disagree"])
    assert (gate8["auto_share"], gate8["missed_reviews"], gate8["crm_tier_errors"]) == (0.5, 0, 0)
    flag = next(r for r in rows if r["confidence_below"] == 0.0 and r["or_rules_disagree"])
    assert flag["auto_share"] == 0.5


def test_every_split_matches_the_labelling_guideline() -> None:
    spec = importlib.util.spec_from_file_location("check_eval_set", PROJECT_ROOT / "scripts" / "check_eval_set.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for split in ("dev", "heldout", "gen"):
        assert mod.problems(split) == [], split


def test_the_gate_baseline_reads_the_base_ref_and_refuses_a_bad_one() -> None:
    import pytest

    gate = _gate()
    head = gate.baseline("dev", "HEAD")
    assert head[1] == "HEAD" and head[0] is not None and "agent" in head[0]["systems"]
    with pytest.raises(SystemExit):
        gate.baseline("dev", "no-such-ref-xyz")
    assert gate.baseline("no-such-split", "HEAD") == (None, "working tree")  # ref exists, file does not
