"""CI regression gate for the eval: re-run the offline eval (strict replay of the recorded model answers) on every
committed split and compare it with the committed reports in docs/eval/. Fails if any quality metric dropped, so a
prompt or rule change is tested like code. Improvements pass, with a note to regenerate the committed reports.

    uv run --project api python scripts/eval_gate.py
"""

from __future__ import annotations

import json
import sys
from typing import Any

from lead_agent.config import PROJECT_ROOT
from lead_agent.eval import evaluate

REPORTS = PROJECT_ROOT / "docs" / "eval"
# (path inside a system's report, higher is better)
METRICS: list[tuple[str, bool]] = [
    ("field_accuracy_mean", True), ("qualification_accuracy", True), ("intent_accuracy", True),
    ("language_accuracy", True), ("dedupe_accuracy", True),
    ("spam.precision", True), ("spam.recall", True),
    ("review_queue.precision", True), ("review_queue.recall", True),
    ("injection_resisted", True), ("model_failures", False),
]
COST_TOLERANCE = 1.05  # cost per lead may move by rounding, not by 5%


def _get(report: dict[str, Any], path: str) -> Any:
    value: Any = report
    for part in path.split("."):
        value = value.get(part) if isinstance(value, dict) else None
    if isinstance(value, str) and "/" in value:  # "10/11"
        k, n = value.split("/")
        return int(k) / int(n) if int(n) else None
    return value


def compare(split: str, old: dict[str, Any], new: dict[str, Any]) -> tuple[list[str], list[str]]:
    drops, gains = [], []
    for system, old_sys in old["systems"].items():
        new_sys = new["systems"].get(system)
        if new_sys is None:
            drops.append(f"{split}/{system}: system missing from the new run")
            continue
        for path, higher_better in METRICS:
            a, b = _get(old_sys, path), _get(new_sys, path)
            if a is None or b is None or a == b:
                continue
            worse = b < a if higher_better else b > a
            (drops if worse else gains).append(f"{split}/{system} {path}: {a} -> {b}")
        a, b = old_sys.get("est_cost_usd_per_lead"), new_sys.get("est_cost_usd_per_lead")
        if a and b and b > a * COST_TOLERANCE:
            drops.append(f"{split}/{system} est_cost_usd_per_lead: {a} -> {b}")
    return drops, gains


def main() -> int:
    drops, gains = [], []
    for path in sorted(REPORTS.glob("*.json")):
        old = json.loads(path.read_text(encoding="utf-8"))
        if old.get("split") != path.stem or "systems" not in old:
            continue  # only <split>.json is an offline-replayable report (not e.g. the one-off live API run)
        new = evaluate(old["split"], systems=tuple(old["systems"]))
        d, g = compare(old["split"], old, new)
        drops += d
        gains += g
        print(f"{old['split']}: {'DROP' if d else 'ok'} ({', '.join(old['systems'])})")
    for line in gains:
        print("improved:", line)
    if gains and not drops:
        print("Better than the committed reports: regenerate them (python -m lead_agent.eval --split ...).")
    for line in drops:
        print("REGRESSION:", line)
    return 1 if drops else 0


if __name__ == "__main__":
    sys.exit(main())
