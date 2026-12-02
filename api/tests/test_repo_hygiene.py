"""Tracked files: synthetic data only, no secrets, no local paths; n8n export and compose stay consistent."""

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
    bad = [p.name for p in tracked() if p.name != "test_repo_hygiene.py"
           and pat.search(p.read_text(encoding="utf-8", errors="ignore"))]
    assert not bad, bad


def test_recordings_keep_only_answer_usage_and_hash() -> None:
    allowed = {"raw", "model", "source", "usage", "latency_ms", "prompt_sha256", "recorded_at"}
    files = list((PROJECT_ROOT / "fixtures" / "llm_recordings").rglob("*.json"))
    assert files
    for f in files:
        for task, rec in json.loads(f.read_text(encoding="utf-8")).items():
            assert task in ("extract", "draft") and set(rec) <= allowed, f.name


def test_n8n_workflow_never_sends_without_approval() -> None:
    wf = json.loads((PROJECT_ROOT / "integrations" / "n8n" / "lead_automation.workflow.json").read_text(encoding="utf-8"))
    nodes = {n["name"]: n for n in wf["nodes"]}
    senders = [n for n in wf["nodes"] if n["type"] == "n8n-nodes-base.emailSend"]
    assert senders and all(n.get("disabled") for n in senders)
    # the only path into the send node is the "approved" branch of the approval check
    into_send = [(src, i) for src, c in wf["connections"].items() for i, branch in enumerate(c["main"])
                 for edge in branch if nodes[edge["node"]]["type"] == "n8n-nodes-base.emailSend"]
    assert into_send == [("Approved by a person?", 0)]
    for n in wf["nodes"]:
        url = str(n.get("parameters", {}).get("url", ""))
        assert not url or url.lstrip("=").startswith("http://api:8004/")
    for src in wf["connections"]:
        assert src in nodes


def test_ports_do_not_collide_with_sibling_projects() -> None:
    compose = (PROJECT_ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "127.0.0.1:8004:8004" in compose and "127.0.0.1:3004:3004" in compose
    pkg = json.loads((PROJECT_ROOT / "ui" / "package.json").read_text(encoding="utf-8"))
    assert "-p 3004" in pkg["scripts"]["dev"]
