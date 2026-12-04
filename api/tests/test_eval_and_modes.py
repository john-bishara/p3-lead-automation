"""Evaluation harness (offline, strict replay), committed reports, and the optional live / docker checks."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from lead_agent.config import PROJECT_ROOT, load_settings
from lead_agent.eval import evaluate

REPORTS = PROJECT_ROOT / "docs" / "eval"
STABLE = ("field_accuracy", "field_accuracy_mean", "qualification_accuracy", "review_queue", "injection_resisted",
          "spam", "dedupe_accuracy", "est_cost_usd_per_lead", "model_failures", "tokens")


@pytest.mark.parametrize("split", ["dev", "heldout"])
def test_committed_report_matches_a_fresh_offline_run(split: str) -> None:
    path = REPORTS / f"{split}.json"
    if not path.exists():
        pytest.skip(f"{path.name} not generated yet")
    committed = json.loads(path.read_text(encoding="utf-8"))
    fresh = evaluate(split)
    for system in ("agent", "rules"):
        for key in STABLE:
            assert fresh["systems"][system][key] == committed["systems"][system][key], (system, key)


@pytest.mark.parametrize("split", ["dev", "heldout", "heldout-live-api", "heldout-live-api-rerun", "gen-live-api"])
def test_reported_tokens_reproduce_the_reported_cost(split: str) -> None:
    """One cost method: the token totals (extraction AND reply-draft calls) x list price = the dollar total."""
    from lead_agent.cost import estimate_usd

    agent = json.loads((REPORTS / f"{split}.json").read_text(encoding="utf-8"))["systems"]["agent"]
    assert round(estimate_usd(agent["tokens"]), 5) == round(agent["est_cost_usd_total"], 5)


def test_eval_is_strict_a_missing_recording_is_a_counted_failure(tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures"
    shutil.copytree(PROJECT_ROOT / "fixtures" / "dataset", fixtures / "dataset")
    shutil.copytree(PROJECT_ROOT / "fixtures" / "crm_seed", fixtures / "crm_seed")
    report = evaluate("dev", replace(load_settings(), fixtures_dir=fixtures))
    agent = report["systems"]["agent"]
    assert agent["model_failures"] == agent["messages"] == 40
    assert agent["auto_processed_share"] == 0.0  # everything failed closed to human review, nothing guessed
    assert agent["review_queue"]["fn"] == 0


@pytest.mark.live
def test_live_claude_cli_extraction() -> None:
    """Real model call through the local Claude Code CLI (developer subscription). Opt in: LEAD_AGENT_LIVE=1."""
    if os.environ.get("LEAD_AGENT_LIVE") != "1" or not shutil.which("claude"):
        pytest.skip("set LEAD_AGENT_LIVE=1 and install the Claude Code CLI to run")
    from conftest import dev_item

    from lead_agent.dataset import to_inbound
    from lead_agent.extract_llm import model_extract
    from lead_agent.llm import ClaudeCodeCLILLM

    s = load_settings()
    ex = model_extract(to_inbound(dev_item("dev-035")), ClaudeCodeCLILLM(s.model, s.cli_timeout_s), "live-test")
    assert not ex.issues and ex.fields.need == "heat_pump" and ex.usage.get("output_tokens", 0) > 0


@pytest.mark.docker
def test_compose_builds() -> None:
    if not shutil.which("docker"):
        pytest.skip("docker not installed")
    if subprocess.run(["docker", "info"], capture_output=True, check=False).returncode != 0:
        pytest.skip("docker engine not running")
    r = subprocess.run(["docker", "compose", "build"], cwd=PROJECT_ROOT, capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr[-2000:]


def test_the_rules_cross_check_flags_a_lead_but_does_not_route_it() -> None:
    """The old gate (self-reported confidence < 0.6) never fired. Its replacement is a measured cross-check: the rules
    baseline scores the same message; a different tier is shown on the lead, not used for routing (the cross-check flags a lead but does not change its route)."""
    from lead_agent.eval import run_system

    s = load_settings()
    results = {item["id"]: res for item, res in run_system(s, "dev", "agent")}
    r = results["dev-008"]  # dev only: the agent says hot, the rules say warm
    assert r.tier == "hot" and r.rules_tier == "warm" and r.status == "crm_written"
    assert not any("confidence" in reason for res in results.values() for reason in res.review_reasons)
