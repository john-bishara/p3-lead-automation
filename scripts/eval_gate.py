"""CI regression gate for the eval: re-run the offline eval (strict replay of the recorded model answers) on every
split and compare it with a baseline report. Fails if any quality metric dropped or disappeared, if a split or a
system is missing, or if nothing was compared.

    uv run --project api python scripts/eval_gate.py                     # baseline = docs/eval/<split>.json here
    uv run --project api python scripts/eval_gate.py --base origin/master # baseline = the reports on that git ref

With --base, a regression cannot hide by committing regenerated reports in the same change. A split that the base
ref does not have yet (a new split) falls back to the report in the working tree.

Note: the replay checks each prompt's hash, so a changed prompt shows up here as model failures (blocked) until
its answers are re-recorded; the gate then compares the re-recorded numbers.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from typing import Any

from lead_agent.config import PROJECT_ROOT
from lead_agent.eval import evaluate

REPORTS = PROJECT_ROOT / "docs" / "eval"
EXPECTED = {"dev": ("agent", "rules"), "heldout": ("agent", "rules"), "gen": ("rules",)}
FIELDS = ("name", "company", "email", "phone", "need", "budget_eur", "timeline", "urgency")
# (path inside a system's report, higher is better)
METRICS: list[tuple[str, bool]] = [
    ("field_accuracy_mean", True), *[(f"field_accuracy.{f}", True) for f in FIELDS],
    ("qualification_accuracy", True), ("intent_accuracy", True), ("language_accuracy", True),
    ("dedupe_accuracy", True),
    ("spam.precision", True), ("spam.recall", True), ("spam.tp", True), ("spam.fn", False), ("spam.fp", False),
    ("review_queue.precision", True), ("review_queue.recall", True),
    ("review_queue.tp", True), ("review_queue.fn", False), ("review_queue.fp", False),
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
    for system in EXPECTED.get(split, tuple(old["systems"])):
        old_sys, new_sys = old["systems"].get(system), new["systems"].get(system)
        if old_sys is None or new_sys is None:
            drops.append(f"{split}/{system}: system missing from the {'baseline' if old_sys is None else 'new run'}")
            continue
        for path, higher_better in METRICS:
            a, b = _get(old_sys, path), _get(new_sys, path)
            if a is None:
                continue  # not in the baseline (e.g. no qualification labels): nothing to keep
            if b is None:
                drops.append(f"{split}/{system} {path}: {a} -> missing")
                continue
            if a == b:
                continue
            worse = b < a if higher_better else b > a
            (drops if worse else gains).append(f"{split}/{system} {path}: {a} -> {b}")
        a, b = old_sys.get("est_cost_usd_per_lead"), new_sys.get("est_cost_usd_per_lead")
        if a is not None and (b is None or b > a * COST_TOLERANCE):
            drops.append(f"{split}/{system} est_cost_usd_per_lead: {a} -> {b}")
    return drops, gains


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=PROJECT_ROOT, capture_output=True,
                          text=True, encoding="utf-8", check=False)


def baseline(split: str, base: str | None) -> tuple[dict[str, Any] | None, str]:
    """The baseline report. With a base ref, it must resolve (else SystemExit); only a split that the ref does not
    have yet falls back to the working tree."""
    rel = f"docs/eval/{split}.json"
    if base:
        if _git("rev-parse", "--verify", "--quiet", f"{base}^{{commit}}").returncode != 0:
            raise SystemExit(f"eval gate: base ref {base!r} does not resolve (fetch it first)")
        if _git("cat-file", "-e", f"{base}:{rel}").returncode == 0:
            got = _git("show", f"{base}:{rel}")
            if got.returncode != 0:
                raise SystemExit(f"eval gate: cannot read {rel} at {base}: {got.stderr.strip()}")
            return json.loads(got.stdout), base
    path = REPORTS / f"{split}.json"
    return (json.loads(path.read_text(encoding="utf-8")) if path.exists() else None), "working tree"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default=None, help="git ref whose docs/eval reports are the baseline")
    args = ap.parse_args(argv)
    drops, gains, compared = [], [], 0
    for split, systems in EXPECTED.items():
        old, source = baseline(split, args.base)
        if old is None:
            drops.append(f"{split}: no baseline report (docs/eval/{split}.json)")
            continue
        new = evaluate(split, systems=systems)
        d, g = compare(split, old, new)
        drops += d
        gains += g
        compared += 1
        print(f"{split}: {'DROP' if d else 'ok'} ({', '.join(systems)}; baseline: {source})")
    if compared == 0:
        drops.append("nothing was compared")
    for line in gains:
        print("improved:", line)
    if gains and not drops:
        print("Better than the baseline: regenerate the reports (python -m lead_agent.eval --split ...).")
    for line in drops:
        print("REGRESSION:", line)
    return 1 if drops else 0


if __name__ == "__main__":
    sys.exit(main())
