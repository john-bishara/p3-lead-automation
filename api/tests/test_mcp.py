"""MCP server: read-only tools with masked contact data, and an approve tool that needs a human-issued token."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import anyio
from conftest import HOT_FORM
from mcp import Client, StdioServerParameters

from lead_agent.channels import parse_form
from lead_agent.drafts import mint_token
from lead_agent.mcp_server import READ_TOOLS, WRITE_TOOLS, LeadTools, build_server
from lead_agent.runtime import Runtime, ingest


def _hot_lead(rt: Runtime) -> dict[str, Any]:
    return ingest(rt, parse_form(HOT_FORM))


def test_tool_annotations_read_only_except_the_gated_approve(rt: Runtime) -> None:
    server = build_server(LeadTools(rt.store, rt.settings.outbox_dir, rt.settings.approval_secret))
    tools = anyio.run(server.list_tools)
    names = {t.name for t in tools}
    assert names == set(READ_TOOLS) | set(WRITE_TOOLS)
    for t in tools:
        assert t.annotations is not None
        assert t.annotations.read_only_hint is (t.name in READ_TOOLS)
        assert t.annotations.destructive_hint is False


def test_read_tools_mask_contact_details(rt: Runtime) -> None:
    _hot_lead(rt)
    tools = LeadTools(rt.store, rt.settings.outbox_dir, rt.settings.approval_secret)
    dumped = json.dumps([tools.list_leads(), tools.get_metrics(), tools.list_drafts()])
    assert "lena.beispiel@example.com" not in dumped and "l***@example.com" in dumped
    assert "+4915155501111" not in dumped
    assert tools.get_metrics()["hot"] == 1


def test_approve_draft_refuses_without_a_ui_token_and_accepts_one(rt: Runtime) -> None:
    draft_id = _hot_lead(rt)["draft_id"]
    tools = LeadTools(rt.store, rt.settings.outbox_dir, rt.settings.approval_secret)
    refused = tools.approve_draft(draft_id, "x" * 43)
    assert refused == {"ok": False, "error": "invalid approval token"}
    token = mint_token(rt.store, rt.settings.approval_secret, draft_id, "reviewer")  # issued to a reviewer
    ok = tools.approve_draft(draft_id, token)
    assert ok["ok"] is True and ok["sent"] is False
    assert tools.approve_draft(draft_id, token)["ok"] is False


def test_server_runs_over_stdio(tmp_path: Path) -> None:
    env = {**os.environ, "LEAD_AGENT_DATA_DIR": str(tmp_path)}
    params = StdioServerParameters(command=sys.executable, args=["-m", "lead_agent.mcp_server"], env=env)

    async def run() -> tuple[set[str], Any]:
        async with Client(params, read_timeout_seconds=60) as client:
            names = {t.name for t in (await client.list_tools()).tools}
            return names, await client.call_tool("approve_draft", {"draft_id": "dr-x", "approval_token": "nope"})

    names, result = anyio.run(run)
    assert names == set(READ_TOOLS) | set(WRITE_TOOLS)
    payload = result.structured_content or json.loads(result.content[0].text)
    assert payload["ok"] is False
