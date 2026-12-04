"""The committed n8n workflows: the shape the SPEC asks for, the approval gate, and the Code-node JavaScript run
for real in Node.js with n8n's variables stubbed. (Importing into n8n itself is a manual step: docs/N8N-IMPORT.md.)"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import sys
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


# ---------------------------------------------------------- reusable error-alert template (n8n/, not published)
TEMPLATE = PROJECT_ROOT / "n8n" / "error-workflow-alert-replay.json"
VALIDATOR = PROJECT_ROOT / "scripts" / "validate_n8n.py"
URL_FALLBACK = "no execution link (the failure happened in the trigger)"


def template() -> dict[str, Any]:
    assert TEMPLATE.exists(), f"missing {TEMPLATE.relative_to(PROJECT_ROOT)}"
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def test_error_template_validates() -> None:
    spec = importlib.util.spec_from_file_location("validate_n8n", VALIDATOR)
    assert spec and spec.loader
    vn = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vn)
    assert vn.validate_workflow(template()) == []
    # the CLI exits 0 for a missing folder, so also check it really found and checked the one file
    res = subprocess.run([sys.executable, str(VALIDATOR), str(TEMPLATE.parent)], capture_output=True, text=True,
                         encoding="utf-8", timeout=60)
    assert res.returncode == 0, res.stdout
    assert "1 workflow file(s), 0 problem(s)" in res.stdout


def test_error_template_has_no_credential_ids() -> None:
    with_creds = [n for n in template()["nodes"] if n.get("credentials")]
    assert len(with_creds) >= 2  # Slack and the email fallback
    for n in with_creds:
        for cred_type, ref in n["credentials"].items():
            assert "id" not in ref, (n["name"], cred_type)
            assert re.fullmatch(r"<your .+ credential>", ref["name"]), (n["name"], ref)


def test_error_template_is_not_its_own_error_workflow() -> None:
    assert "errorWorkflow" not in (template().get("settings") or {})


def test_error_template_starts_with_error_trigger() -> None:
    wf = template()
    triggers = by_type(wf, "errorTrigger")
    assert len(triggers) == 1
    assert triggers[0]["name"] not in {dst for _, _, dst in edges(wf)}  # nothing feeds the trigger
    slack = by_type(wf, "slack")[0]["name"]
    assert ("Error Trigger", 0, "Alert fields") in edges(wf) and ("Alert fields", 0, slack) in edges(wf)
    assert not by_type(wf, "respondToWebhook") and not by_type(wf, "webhook")


def test_error_template_slack_failure_falls_back_to_email() -> None:
    wf = template()
    slack, email = by_type(wf, "slack"), by_type(wf, "emailSend")
    assert len(slack) == 1 and len(email) == 1
    assert slack[0]["onError"] == "continueErrorOutput"
    assert (slack[0]["name"], 1, email[0]["name"]) in edges(wf)  # output 1 = the Slack node's error output
    for n in slack + email:
        assert (n["retryOnFail"], n["maxTries"], n["waitBetweenTries"]) == (True, 3, 2000), n["name"]
    escape = ".replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')"
    assert escape in slack[0]["parameters"]["text"]  # an error message cannot forge Slack links or mentions
    addresses = [email[0]["parameters"]["fromEmail"], email[0]["parameters"]["toEmail"]]
    assert all(a.endswith("@example.invalid") and "CHANGE-ME" in a for a in addresses), addresses


EVAL_SET = r"""
const [assignments, inputs] = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
const out = inputs.map(($json) => Object.fromEntries(assignments.map((a) => {
  const expr = a.value.replace(/^=\{\{/, '').replace(/\}\}$/, '');
  return [a.name, new Function('$json', 'return (' + expr + ');')($json)];
})));
process.stdout.write(JSON.stringify(out));
"""


@pytestmark_node
def test_error_template_fields_work_with_and_without_execution_data(tmp_path: Path) -> None:
    sets = by_type(template(), "set")
    assert len(sets) == 1
    assignments = sets[0]["parameters"]["assignments"]["assignments"]
    full = {"execution": {"id": "231", "url": "https://n8n.example.com/workflow/1/executions/231", "mode": "trigger",
                          "lastNodeExecuted": "HTTP Request", "error": {"message": "429 Too Many Requests"}},
            "workflow": {"id": "1", "name": "Orders sync"}}
    in_trigger = {"trigger": {"mode": "trigger", "error": {"message": "401 Unauthorized"}},
                  "workflow": {"id": "1", "name": "Orders sync"}}  # n8n sends no execution{} for trigger failures
    src, data = tmp_path / "eval_set.cjs", tmp_path / "set.json"
    src.write_text(EVAL_SET, encoding="utf-8")
    data.write_text(json.dumps([assignments, [full, in_trigger]]), encoding="utf-8")
    res = subprocess.run([NODE or "node", str(src), str(data)], capture_output=True, text=True, encoding="utf-8",
                         timeout=60, check=True)
    a, b = json.loads(res.stdout)
    assert a == {"execution_url": full["execution"]["url"], "execution_id": "231", "execution_mode": "trigger",
                 "workflow_name": "Orders sync", "failed_node": "HTTP Request", "error_message": "429 Too Many Requests"}
    assert b["execution_url"] == URL_FALLBACK and b["error_message"] == "401 Unauthorized"
    assert b["workflow_name"] == "Orders sync" and b["execution_id"] == "none"


@pytestmark_node
def test_every_expression_in_the_error_template_compiles_as_javascript(tmp_path: Path) -> None:
    exprs = expressions(template())
    assert len(exprs) >= 8
    src, data = tmp_path / "compile.cjs", tmp_path / "exprs.json"
    src.write_text(COMPILE_JS, encoding="utf-8")
    data.write_text(json.dumps(exprs), encoding="utf-8")
    out = subprocess.run([NODE or "node", str(src), str(data)], capture_output=True, text=True, encoding="utf-8",
                         timeout=60, check=True)
    assert json.loads(out.stdout) == []


EVAL_EMAIL = r"""
const [exprs, fields] = JSON.parse(require('fs').readFileSync(process.argv[2], 'utf8'));
// only first() exists: an expression that needs paired-item lineage ($('Alert fields').item) throws here
const $ = (n) => { if (n !== 'Alert fields') throw new Error('unknown node ' + n); return { first: () => ({ json: fields }) }; };
const $json = { error: { message: 'Slack 404 channel_not_found' } };  // what the Slack error output carries
process.stdout.write(JSON.stringify(exprs.map((e) => new Function('$', '$json', 'return (' + e + ');')($, $json))));
"""


def test_email_fallback_does_not_need_paired_item_lineage() -> None:
    """After the Slack node fails, its error output may not carry paired-item data, so .item could throw."""
    email = json.dumps(by_type(template(), "emailSend")[0]["parameters"])
    assert "$('Alert fields').item" not in email
    assert "$('Alert fields').first().json." in email


@pytestmark_node
def test_email_fallback_expressions_run_with_only_the_alert_fields(tmp_path: Path) -> None:
    email = by_type(template(), "emailSend")[0]
    exprs = [e for where, e in expressions(template()) if where.startswith(email["name"])]
    assert len(exprs) >= 7  # subject + six fields in the body
    fields = {"workflow_name": "Orders sync", "failed_node": "HTTP Request", "execution_mode": "trigger",
              "execution_id": "231", "error_message": "429 Too Many Requests", "execution_url": URL_FALLBACK}
    src, data = tmp_path / "eval_email.cjs", tmp_path / "email.json"
    src.write_text(EVAL_EMAIL, encoding="utf-8")
    data.write_text(json.dumps([exprs, fields]), encoding="utf-8")
    res = subprocess.run([NODE or "node", str(src), str(data)], capture_output=True, text=True, encoding="utf-8",
                         timeout=60)
    assert res.returncode == 0, res.stderr
    assert set(json.loads(res.stdout)) == set(fields.values())
