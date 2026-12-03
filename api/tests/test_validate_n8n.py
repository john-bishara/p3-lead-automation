"""scripts/validate_n8n.py: the CI gate that keeps the committed n8n workflows honest."""

from __future__ import annotations

import copy
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from lead_agent.config import PROJECT_ROOT

SCRIPT = PROJECT_ROOT / "scripts" / "validate_n8n.py"
FIX = Path(__file__).parent / "fixtures" / "n8n"

_spec = importlib.util.spec_from_file_location("validate_n8n", SCRIPT)
assert _spec and _spec.loader
vn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(vn)


def load(name: str) -> dict[str, Any]:
    return json.loads((FIX / name).read_text(encoding="utf-8"))


def node(wf: dict[str, Any], name: str) -> dict[str, Any]:
    return next(n for n in wf["nodes"] if n["name"] == name)


def test_good_fixtures_pass() -> None:
    assert vn.validate_workflow(load("good_main.workflow.json")) == []
    assert vn.validate_workflow(load("good_error.workflow.json")) == []


def test_bad_fixture_reports_every_problem() -> None:
    problems = "\n".join(vn.validate_workflow(load("bad_placeholders.workflow.json")))
    assert "NoOp placeholder" in problems and "Connect Slack later" in problems
    assert "disabled" in problems and "'Send'" in problems
    assert "'Score'" in problems and "retryOnFail" in problems
    assert "errorWorkflow" in problems


def test_empty_folder_passes(tmp_path: Path) -> None:
    assert vn.validate_dir(tmp_path) == []


def test_retry_settings_must_be_node_level_and_sane() -> None:
    wf = load("good_main.workflow.json")
    score = node(wf, "Score")
    del score["retryOnFail"]
    assert any("retryOnFail" in p for p in vn.validate_workflow(wf))
    wf = load("good_main.workflow.json")
    node(wf, "Score")["maxTries"] = 1
    assert any("maxTries" in p for p in vn.validate_workflow(wf))
    wf = load("good_main.workflow.json")
    node(wf, "Score")["waitBetweenTries"] = 0
    assert any("waitBetweenTries" in p for p in vn.validate_workflow(wf))


def test_unknown_app_nodes_need_retries_too() -> None:
    wf = load("good_main.workflow.json")
    wf["nodes"].append({"id": "9", "name": "Some new app", "type": "n8n-nodes-base.airtable", "typeVersion": 2,
                        "position": [0, 0], "parameters": {}})
    assert any("'Some new app'" in p for p in vn.validate_workflow(wf))


def test_error_workflow_is_exempt_but_main_is_not() -> None:
    wf = load("good_main.workflow.json")
    wf["settings"] = {"executionOrder": "v1"}
    assert any("errorWorkflow" in p for p in vn.validate_workflow(wf))
    wf["settings"]["errorWorkflow"] = "  "
    assert any("errorWorkflow" in p for p in vn.validate_workflow(wf))


# Fake secrets are assembled at run time so no realistic-looking token is ever committed.
FAKE_SECRETS = [
    "Bearer " + "pat" + "-na1-" + "0" * 8 + "-1111-2222-3333-" + "4" * 12,
    "xox" + "b-" + "1234567890-" + "abcdefABCDEF" * 2,
    "https://hooks.slack.com/" + "services/" + "T000/B000/" + "x" * 24,
    "sk-" + "ant-" + "api03-" + "y" * 40,
    "AI" + "za" + "Sy" + "z" * 33,
    "-----BEGIN " + "PRIVATE KEY-----",
]


@pytest.mark.parametrize("secret", FAKE_SECRETS)
def test_secret_values_anywhere_in_parameters_fail(secret: str) -> None:
    wf = load("good_main.workflow.json")
    node(wf, "Score")["parameters"]["headerParameters"] = {"parameters": [{"name": "X", "value": secret}]}
    assert any("secret" in p.lower() for p in vn.validate_workflow(wf)), secret


@pytest.mark.parametrize("where", ["notes", "credential id", "credential name"])
def test_secret_values_outside_parameters_fail_too(where: str) -> None:
    wf = load("good_main.workflow.json")
    target = node(wf, "Score")
    token = FAKE_SECRETS[1]
    if where == "notes":
        target["notes"] = f"temporary: {token}"
    else:
        target["credentials"] = {"httpHeaderAuth": {"id": "abc", "name": "x"}}
        target["credentials"]["httpHeaderAuth"][where.split()[1]] = token
    assert any("secret" in p.lower() for p in vn.validate_workflow(wf)), where


def test_a_file_that_is_not_a_workflow_object_is_reported_not_crashed(tmp_path: Path) -> None:
    (tmp_path / "list.json").write_text("[1, 2]", encoding="utf-8")
    assert any("not an n8n workflow export" in p for p in vn.validate_dir(tmp_path))


def test_old_export_is_archived_and_not_validated_by_default() -> None:
    archived = PROJECT_ROOT / "docs" / "archive" / "lead_automation.v0-unimported.workflow.json"
    assert archived.exists()
    assert vn.validate_workflow(json.loads(archived.read_text(encoding="utf-8")))  # it would fail: kept as history
    assert vn.DEFAULT_DIR == PROJECT_ROOT / "integrations" / "n8n"
    assert not list(vn.DEFAULT_DIR.glob("*v0*")) and vn.validate_dir(vn.DEFAULT_DIR) == []


def test_literal_values_in_secret_named_fields_fail_but_expressions_pass() -> None:
    wf = load("good_main.workflow.json")
    node(wf, "Score")["parameters"]["apiKey"] = "abc123def456ghi789"
    assert any("apiKey" in p for p in vn.validate_workflow(wf))
    node(wf, "Score")["parameters"]["apiKey"] = "={{ $json.notASecret }}"
    assert vn.validate_workflow(wf) == []


def test_credentials_may_only_reference_by_id_and_name() -> None:
    wf = load("good_main.workflow.json")
    node(wf, "Score")["credentials"]["httpHeaderAuth"]["value"] = "hunter2"
    assert any("credential" in p.lower() for p in vn.validate_workflow(wf))


def test_connections_must_point_at_existing_nodes() -> None:
    wf = load("good_main.workflow.json")
    wf["connections"]["Score"] = {"main": [[{"node": "Ghost", "type": "main", "index": 0}]]}
    assert any("Ghost" in p for p in vn.validate_workflow(wf))


def test_dir_checks_error_workflow_reference(tmp_path: Path) -> None:
    shutil.copy(FIX / "good_main.workflow.json", tmp_path / "main.workflow.json")
    assert any("fixtureErr0001" in p for p in vn.validate_dir(tmp_path))  # referenced error workflow missing
    shutil.copy(FIX / "good_error.workflow.json", tmp_path / "errors.workflow.json")
    assert vn.validate_dir(tmp_path) == []


def test_dir_reports_invalid_json(tmp_path: Path) -> None:
    (tmp_path / "broken.workflow.json").write_text("{not json", encoding="utf-8")
    assert any("broken.workflow.json" in p for p in vn.validate_dir(tmp_path))


def test_cli_exit_codes(tmp_path: Path) -> None:
    ok = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path)], capture_output=True, text=True)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    bad = copy.deepcopy(load("bad_placeholders.workflow.json"))
    (tmp_path / "bad.workflow.json").write_text(json.dumps(bad), encoding="utf-8")
    res = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path)], capture_output=True, text=True)
    assert res.returncode == 1 and "NoOp" in res.stdout


def test_committed_workflows_pass() -> None:
    assert vn.validate_dir(PROJECT_ROOT / "integrations" / "n8n") == []
