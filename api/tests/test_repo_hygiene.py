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
