"""Tracked files: synthetic data only, no secrets, no local paths; compose ports stay consistent."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from lead_agent.config import PROJECT_ROOT

ALLOWED_EMAIL = re.compile(r"@(example\.(com|org|net)|[\w.-]+\.example|[\w.-]+\.test|[\w.-]+\.invalid)$", re.I)
# The owner's GitHub no-reply address appears only in git config, never in tracked files.
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def tracked() -> list[Path]:
    try:
        out = subprocess.run(["git", "ls-files"], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("not a git checkout")
    return [PROJECT_ROOT / p for p in out.splitlines() if not p.endswith((".ico", ".png", ".gif", ".mp4", ".jpg",
                                                                          "package-lock.json", "uv.lock"))]


def test_only_reserved_email_domains_in_tracked_files() -> None:
    bad = []
    for path in tracked():
        text = path.read_text(encoding="utf-8", errors="ignore")
        for em in EMAIL.findall(text):
            if not ALLOWED_EMAIL.search(em) and not em.endswith(("@anthropic.com", "@users.noreply.github.com")):
                bad.append(f"{path.name}: {em}")
    assert not bad, bad[:10]


def test_no_local_user_paths_or_keys() -> None:
    pat = re.compile(r"[A-Za-z]:\\\\?Users\\\\?|/Users/[a-z]|sk-ant-|ANTHROPIC_API_KEY=\S|hapikey|pat-eu1-|EAAG[A-Za-z0-9]{20}")
    drive = re.compile(r"""(?:^|[\s`'"(=])[A-Za-z]:[\\/]""", re.M)  # any Windows drive path, e.g. a local repo path
    bad = [p.name for p in tracked() if p.name != "test_repo_hygiene.py"
           and (pat.search(text := p.read_text(encoding="utf-8", errors="ignore")) or drive.search(text))]
    assert not bad, bad


def test_recordings_keep_only_answer_usage_and_hash() -> None:
    allowed = {"raw", "model", "source", "usage", "latency_ms", "prompt_sha256", "recorded_at"}
    files = list((PROJECT_ROOT / "fixtures" / "llm_recordings").rglob("*.json"))
    assert files
    for f in files:
        for task, rec in json.loads(f.read_text(encoding="utf-8")).items():
            assert task in ("extract", "draft") and set(rec) <= allowed, f.name


def test_ports_do_not_collide_with_sibling_projects() -> None:
    compose = (PROJECT_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "127.0.0.1:8004:8004" in compose and "127.0.0.1:3004:3004" in compose
    pkg = json.loads((PROJECT_ROOT / "ui" / "package.json").read_text(encoding="utf-8"))
    assert "-p 3004" in pkg["scripts"]["dev"]


def test_n8n_is_an_optional_pinned_localhost_only_compose_profile() -> None:
    compose = (PROJECT_ROOT / "compose.yaml").read_text(encoding="utf-8")
    n8n = compose[compose.index("\n  n8n:"):]
    assert 'profiles: ["n8n"]' in n8n and "image: docker.n8n.io/n8nio/n8n:3.4.3" in n8n
    assert '"127.0.0.1:5678:5678"' in n8n and "./integrations/n8n:/import:ro" in n8n
    assert "LEAD_AGENT_REVIEWER_KEY" in compose[: compose.index("\n  n8n:")]


def test_docs_do_not_contradict_the_n8n_import_result() -> None:
    """The README reports the n8n import test as done (2026-12-03). A doc that still says it is not done costs more
    trust than a missing feature, so the phrases that said so are banned in tracked Markdown."""
    stale = re.compile(r"not (yet )?imported|have not been imported|import test[^.\n]{0,40}not (yet )?(done|run)"
                       r"|is not done yet|not been imported and tested", re.I)
    readme = (PROJECT_ROOT / "README.md").read_text(encoding="utf-8")
    assert "imported and tested" in readme or "import test (2026-12-03)" in readme
    bad = [f"{p.name}: {m.group(0)}" for p in tracked() if p.suffix == ".md"
           for m in [stale.search(p.read_text(encoding="utf-8", errors="ignore"))] if m]
    assert not bad, bad


# --- README claims are pinned to the repo (docs-truth) ---
README = PROJECT_ROOT / "README.md"
LEAD_NUMBER = "0.96 vs 0.69 for rules on 48 qualified leads (of 60 synthetic held-out messages)"
GMAIL_WORDING = "Gmail inbox read via the n8n IMAP trigger; outbound Gmail sender simulated"


def _readme() -> str:
    return README.read_text(encoding="utf-8")


def test_readme_leads_with_reliability() -> None:
    top = "\n".join(_readme().splitlines()[:25]).lower()
    first_score = top.find("score") if "score" in top else len(top)
    for phrase in ("fail silently", "dead letter", "replay"):
        assert phrase in top and top.index(phrase) < first_score, phrase


def test_readme_number_matches_heldout_json() -> None:
    agent = json.loads((PROJECT_ROOT / "docs" / "eval" / "heldout.json").read_text(encoding="utf-8"))["systems"]["agent"]
    assert round(agent["qualification_accuracy"], 2) == 0.96
    assert agent["qualification_n"] == 48
    assert LEAD_NUMBER in _readme()
    assert "n = 48" in _readme()


def test_readme_gmail_wording() -> None:
    assert GMAIL_WORDING in _readme()


def test_readme_links_upwork_cut_and_badge() -> None:
    text = _readme()
    assert "docs/demo/upwork-demo.mp4" in text
    assert (PROJECT_ROOT / "docs" / "demo" / "upwork-demo.mp4").exists()
    workflow = "ci.yml"
    assert (PROJECT_ROOT / ".github" / "workflows" / workflow).exists()
    base = "https://github.com/john-bishara/p3-lead-automation/actions/workflows/" + workflow
    assert f"[![CI]({base}/badge.svg)]({base})" in text


def test_no_dangling_decisions_refs() -> None:
    names = {p.name for p in tracked()}
    if "DECISIONS.md" in names:
        pytest.skip("DECISIONS.md is tracked, so references resolve")
    pat = re.compile(r"DECISIONS\s+\d+")
    bad = [p.name for p in tracked() if p.name != "test_repo_hygiene.py" and p.is_file()
           and pat.search(p.read_text(encoding="utf-8", errors="ignore"))]
    assert not bad, bad


# --- live-run screenshots: a PNG is only allowed once it is logged as checked and redacted ---
LIVE_RUNS = PROJECT_ROOT / "docs" / "media" / "live-runs"
PNG_NAME = re.compile(r"[\w.-]+\.png", re.I)
REDACTED_YES = re.compile(r"redacted:\s*yes\b", re.I)  # "redacted: pending" does not match


def test_live_run_screenshots_listed_in_redaction_log() -> None:
    log = LIVE_RUNS / "REDACTION-LOG.md"
    assert log.exists(), f"missing {log.relative_to(PROJECT_ROOT)}"
    rows = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.lstrip().startswith("|")]
    confirmed = {n for ln in rows if REDACTED_YES.search(ln) for n in PNG_NAME.findall(ln)}
    on_disk = {p.name for p in LIVE_RUNS.glob("*.png")}
    unlogged = sorted(on_disk - confirmed)
    missing = sorted(confirmed - on_disk)
    assert not unlogged, f"PNGs without a 'redacted: yes' row in REDACTION-LOG.md: {unlogged}"
    assert not missing, f"rows marked 'redacted: yes' but the PNG does not exist: {missing}"
