"""The committed n8n workflows: the shape the SPEC asks for, the approval gate, and the Code-node JavaScript run
for real in Node.js with n8n's variables stubbed. (Importing into n8n itself is a manual step: docs/N8N-IMPORT.md.)"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from lead_agent.config import PROJECT_ROOT

N8N = PROJECT_ROOT / "integrations" / "n8n"


def load(name: str) -> dict[str, Any]:
    return json.loads((N8N / name).read_text(encoding="utf-8"))


MAIN = load("lead_automation.workflow.json")
ERRORS = load("lead_automation_errors.workflow.json")


def nodes(wf: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {n["name"]: n for n in wf["nodes"]}


def by_type(wf: dict[str, Any], t: str) -> list[dict[str, Any]]:
    return [n for n in wf["nodes"] if n["type"] == f"n8n-nodes-base.{t}"]


def edges(wf: dict[str, Any]) -> list[tuple[str, int, str]]:
    return [(src, i, e["node"]) for src, c in wf["connections"].items() for i, br in enumerate(c["main"]) for e in br]


def test_main_has_every_required_step() -> None:
    types = {n["type"].removeprefix("n8n-nodes-base.") for n in MAIN["nodes"]}
    assert {"webhook", "emailReadImap", "code", "removeDuplicates", "httpRequest", "switch", "hubspot",
            "googleSheets", "slack", "wait"} <= types
    score = nodes(MAIN)["Score lead (API)"]
    assert score["parameters"]["url"] == "http://api:8004/api/score"
    outs = [r["outputKey"] for r in nodes(MAIN)["Route by result"]["parameters"]["rules"]["values"]]
    assert outs == ["hot", "warm or cold", "review"]


def test_every_api_call_goes_to_this_repo_or_hubspot_and_uses_a_credential() -> None:
    for n in by_type(MAIN, "httpRequest") + by_type(ERRORS, "httpRequest"):
        url = n["parameters"]["url"].lstrip("=").replace("{{ '", "").strip()
        assert url.startswith(("http://api:8004/api/", "https://api.hubapi.com/")), n["name"]
        assert n["parameters"]["authentication"] in ("genericCredentialType", "predefinedCredentialType")
        assert n.get("credentials"), n["name"]


def test_reply_is_never_sent_and_approval_only_follows_a_click() -> None:
    assert not by_type(MAIN, "emailSend") and not by_type(MAIN, "gmail")
    into_approve = [(src, i) for src, i, dst in edges(MAIN) if dst == "Approve draft (API)"]
    assert into_approve == [("Approved by a person?", 0)]
    assert ("Wait for approval click", 0, "Approved by a person?") in edges(MAIN)
    gate = json.dumps(nodes(MAIN)["Approved by a person?"]["parameters"])
    assert "$json.query" in gate and "token" in gate


def test_wait_limit_matches_the_token_ttl_and_link_is_signed() -> None:
    wait = nodes(MAIN)["Wait for approval click"]["parameters"]
    assert wait["resume"] == "webhook" and wait["limitWaitTime"] is True
    assert (wait["resumeAmount"], wait["resumeUnit"]) == (24, "hours")
    token_req = nodes(MAIN)["Request approval token (API)"]["parameters"]["jsonBody"]
    assert "ttl_minutes: 1440" in token_req
    msg = nodes(MAIN)["Slack: hot lead + approval link"]["parameters"]
    # n8n signs resume URLs with ?signature=; the token is appended with & (or ? if there is no query string)
    assert "$execution.resumeUrl.includes('?') ? '&' : '?'" in msg["text"]
    assert "encodeURIComponent($('Request approval token (API)').item.json.token)" in msg["text"]
    assert msg["otherOptions"]["unfurl_links"] is False  # a link-preview bot must not "click" it


def test_only_a_pending_draft_gets_an_approval_token() -> None:
    gate = json.dumps(nodes(MAIN)["Hot lead with a draft?"]["parameters"])
    assert "draft.status === 'pending_approval'" in gate


def test_score_calls_carry_the_execution_id_so_a_retry_is_not_a_duplicate() -> None:
    assert "request_id: $execution.id + ':' + $itemIndex" in nodes(MAIN)["Score lead (API)"]["parameters"]["jsonBody"]


def test_sheet_cells_are_written_raw_so_lead_text_never_runs_as_a_formula() -> None:
    assert nodes(MAIN)["Google Sheets: add or update lead row"]["parameters"]["options"]["cellFormat"] == "RAW"


def test_lead_text_in_slack_is_escaped_so_it_cannot_forge_links_or_mentions() -> None:
    escape = ".replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')"
    for wf, name, needles in [
        (MAIN, "Slack: hot lead + approval link", ["fields.name", "fields.need", "draft.body", "draft.subject"]),
        (MAIN, "Slack: needs human review", ["fields.name", "review_reasons"]),
        (MAIN, "Slack: reply approved", ["fields.name"]),
        (ERRORS, "Slack: workflow failed", [".error"]),
    ]:
        text = nodes(wf)[name]["parameters"]["text"]
        for part in text.split("{{")[1:]:
            expr = part.split("}}")[0]
            if any(n in expr for n in needles):
                assert escape in expr, (name, expr)


def test_main_points_at_the_error_workflow_which_writes_dead_letters() -> None:
    assert MAIN["settings"]["errorWorkflow"] == ERRORS["id"]
    assert by_type(ERRORS, "errorTrigger")
    assert any(n["parameters"]["url"].endswith("/api/dead-letters/n8n") for n in by_type(ERRORS, "httpRequest"))
    assert by_type(ERRORS, "slack")


# ------------------------------------------------------------------------------------ Code nodes in Node.js
NODE = shutil.which("node")


def run_code(wf: dict[str, Any], node_name: str, json_in: dict[str, Any], refs: dict[str, Any] | None = None,
             tmp: Path | None = None) -> Any:
    js = nodes(wf)[node_name]["parameters"]["jsCode"]
    harness = (f"const $json = {json.dumps(json_in)};\nconst $execution = {{ id: 'exec-42' }};\n"
               f"const __refs = {json.dumps(refs or {})};\n"
               "const $ = (n) => ({ item: { json: __refs[n] } });\n"
               f"const __out = (() => {{\n{js}\n}})();\nconsole.log(JSON.stringify(__out));\n")
    assert tmp is not None
    f = tmp / "harness.cjs"
    f.write_text(harness, encoding="utf-8")
    res = subprocess.run([str(NODE), str(f)], capture_output=True, text=True, encoding="utf-8", timeout=30)
    if res.returncode != 0:
        raise RuntimeError(res.stderr)
    return json.loads(res.stdout)["json"]


pytestmark_node = pytest.mark.skipif(NODE is None, reason="node not installed")


@pytestmark_node
def test_normalise_web_form_and_duplicate_key(tmp_path: Path) -> None:
    form = {"name": "Lena", "email": "Lena@Example.com ", "message": "Need  a heat pump"}
    out = run_code(MAIN, "Normalise lead", {"body": form, "headers": {}}, tmp=tmp_path)
    stamped = out["form"].pop("received_at")  # stamped once, so retries and replays are the same submission
    assert stamped.endswith("Z") and "T" in stamped
    assert out["channel"] == "form" and out["form"] == form and out["replay"] is False
    assert out["dedupe_key"] == "form:lena@example.com:need a heat pump"
    kept = run_code(MAIN, "Normalise lead", {"body": {**form, "received_at": "2026-12-01T10:00:00+01:00"}},
                    tmp=tmp_path)
    assert kept["form"]["received_at"] == "2026-12-01T10:00:00+01:00"


@pytestmark_node
def test_normalise_replay_envelope_gets_a_unique_key(tmp_path: Path) -> None:
    env = {"channel": "form", "form": {"email": "a@example.com", "message": "x"}, "replay": True}
    out = run_code(MAIN, "Normalise lead", {"body": env}, tmp=tmp_path)
    assert out["replay"] is True and out["dedupe_key"] == "replay:exec-42"


@pytestmark_node
def test_normalise_email_rebuilds_a_parseable_message(tmp_path: Path) -> None:
    from lead_agent.channels import parse_eml

    imap = {"from": {"value": [{"address": "max@example.org", "name": "Max\r\nBcc: evil@example.org"}]},
            "subject": "Wärmepumpe", "messageId": "<m1@example.org>", "date": "2026-11-20T09:00:00Z",
            "text": "Hallo, wir brauchen eine Wärmepumpe.\nMax"}
    out = run_code(MAIN, "Normalise lead", imap, tmp=tmp_path)
    assert out["channel"] == "email" and "Bcc:" not in out["raw_email"].split("\n\n")[0].replace("Max Bcc", "")
    msg = parse_eml(out["raw_email"])
    assert msg.sender_email == "max@example.org" and "Wärmepumpe" in msg.text and msg.external_id
    assert msg.received_at.startswith("2026-11-20")


@pytestmark_node
def test_normalise_rejects_an_empty_form(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="empty"):
        run_code(MAIN, "Normalise lead", {"body": None}, tmp=tmp_path)


@pytestmark_node
def test_error_handler_extracts_lead_and_replayable_input(tmp_path: Path) -> None:
    trigger = {"execution": {"id": "7", "url": "http://localhost:5678/x", "lastNodeExecuted": "HubSpot: x",
                             "error": {"message": "401 Unauthorized"}}, "workflow": {"name": "Lead automation"}}
    run_data = {"data": {"resultData": {"runData": {
        "Normalise lead": [{"data": {"main": [[{"json": {"channel": "form", "form": {"email": "a@example.com"}}}]]}}],
        "Score lead (API)": [{"data": {"main": [[{"json": {"lead_id": "lead-1"}}]]}}]}}}}
    out = run_code(ERRORS, "Find lead and input", run_data, {"Error Trigger": trigger}, tmp=tmp_path)
    assert out["node"] == "HubSpot: x" and out["lead_id"] == "lead-1" and out["error"] == "401 Unauthorized"
    assert out["payload"] == {"channel": "form", "form": {"email": "a@example.com"}, "replay": True}
    # execution could not be fetched: still a useful alert
    out = run_code(ERRORS, "Find lead and input", {}, {"Error Trigger": trigger}, tmp=tmp_path)
    assert out["lead_id"] is None and out["payload"] is None and out["execution_id"] == "7"



# ------------------------------------------------------------------------- every expression must parse in JS
COMPILE_JS = r"""
const exprs = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const bad = [];
for (const [where, expr] of exprs) {
  try { new Function('$', '$json', '$execution', '$now', '$itemIndex', 'return (' + expr + ');'); }
  catch (e) { bad.push(where + ': ' + e.message + ' :: ' + expr.slice(0, 120)); }
}
process.stdout.write(JSON.stringify(bad));
"""


def expressions(wf: dict[str, Any]) -> list[tuple[str, str]]:
    """Every {{ ... }} inside every n8n expression string (a parameter value starting with '=')."""
    found: list[tuple[str, str]] = []

    def walk(value: Any, where: str) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, f"{where}.{k}")
        elif isinstance(value, list):
            for i, v in enumerate(value):
                walk(v, f"{where}[{i}]")
        elif isinstance(value, str) and value.startswith("="):
            for part in value.split("{{")[1:]:
                found.append((where, part.split("}}")[0].strip()))

    for n in wf["nodes"]:
        walk(n.get("parameters", {}), n["name"])
    return found


@pytestmark_node
def test_every_expression_in_both_workflows_compiles_as_javascript(tmp_path: Path) -> None:
    exprs = expressions(MAIN) + expressions(ERRORS)
    assert len(exprs) > 30
    src, data = tmp_path / "compile.cjs", tmp_path / "exprs.json"
    src.write_text(COMPILE_JS, encoding="utf-8")
    data.write_text(json.dumps(exprs), encoding="utf-8")
    out = subprocess.run([NODE or "node", str(src), str(data)], capture_output=True, text=True, encoding="utf-8",
                         timeout=60, check=True)
    assert json.loads(out.stdout) == []


def test_a_retry_or_replay_updates_the_sheet_row_instead_of_adding_one() -> None:
    """Round-2 critique: 'append' with node retries (and a dead-letter replay) could add the same lead twice."""
    p = nodes(MAIN)["Google Sheets: add or update lead row"]["parameters"]
    assert p["operation"] == "appendOrUpdate" and p["columns"]["matchingColumns"] == ["lead_id"]


def test_the_note_is_created_only_when_no_note_for_this_lead_exists() -> None:
    e = edges(MAIN)
    assert ("HubSpot: create or update contact", 0, "HubSpot: find note for this lead") in e
    assert ("HubSpot: find note for this lead", 0, "Note already written?") in e
    assert ("Note already written?", 0, "Build sheet row") in e  # true: skip the create
    assert ("Note already written?", 1, "HubSpot: add note to contact") in e
    assert [s for s, _, d in e if d == "HubSpot: add note to contact"] == ["Note already written?"]
    find = nodes(MAIN)["HubSpot: find note for this lead"]["parameters"]
    assert find["url"].endswith("/crm/v3/objects/notes/search") and "CONTAINS_TOKEN" in find["jsonBody"]
    # the note body carries the same lead id the search looks for
    assert "'. Lead id ' + $('Score lead (API)').item.json.lead_id" in \
        nodes(MAIN)["HubSpot: add note to contact"]["parameters"]["jsonBody"]
