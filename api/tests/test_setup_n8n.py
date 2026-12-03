"""scripts/setup_n8n.py against a fake n8n public API (httpx.MockTransport): credentials, binding, publish, secrets."""

from __future__ import annotations

import copy
import importlib.util
import json
from argparse import Namespace
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("setup_n8n", ROOT / "scripts" / "setup_n8n.py")
assert _spec and _spec.loader
setup = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(setup)

WF_DIR = ROOT / "integrations" / "n8n"
SECRET_VALUES = {"n8n_api": "n8n-key-SECRET1", "hubspot": "hub-SECRET2", "slack": "xoxb-SECRET3",
                 "imap": "abcd efgh ijkl mnop"}
SA_KEY = "-----BEGIN PRIVATE KEY-----\nSECRET4\n-----END PRIVATE KEY-----\n"


class FakeN8n:
    """Holds credentials and the two imported workflows; enforces the PUT body rules of n8n 3.4.3."""

    def __init__(self, existing: list[dict[str, str]] | None = None, fail_first: int = 0) -> None:
        self.creds: dict[str, dict[str, Any]] = {c["name"]: dict(c) for c in existing or []}
        self.wfs = {}
        for f in ("lead_automation", "lead_automation_errors"):
            wf = json.loads((WF_DIR / f"{f}.workflow.json").read_text(encoding="utf-8"))
            self.wfs[wf["id"]] = {**wf, "activeVersionId": None}
        self.calls: list[tuple[str, str]] = []
        self.fail_first = fail_first
        self.published: list[str] = []

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("X-N8N-API-KEY") != SECRET_VALUES["n8n_api"]:
            return httpx.Response(401, json={"message": "unauthorized"})
        if self.fail_first:
            self.fail_first -= 1
            return httpx.Response(503, text="busy")
        path, method = req.url.path.removeprefix("/api/v1"), req.method
        self.calls.append((method, path))
        body = json.loads(req.content) if req.content else None
        if path == "/credentials" and method == "GET":
            return httpx.Response(200, json={"data": [{k: c[k] for k in ("id", "name", "type")}
                                                      for c in self.creds.values()], "nextCursor": None})
        if path == "/credentials" and method == "POST":
            assert set(body) == {"name", "type", "data"}
            cid = f"cred{len(self.creds) + 1}"
            self.creds[body["name"]] = {"id": cid, **body}
            return httpx.Response(200, json={"id": cid, "name": body["name"], "type": body["type"]})
        parts = path.split("/")
        if parts[1] == "workflows" and parts[2] in self.wfs:
            wf = self.wfs[parts[2]]
            if len(parts) == 3 and method == "GET":
                return httpx.Response(200, json=copy.deepcopy(wf))
            if len(parts) == 3 and method == "PUT":
                assert set(body) == {"name", "nodes", "connections", "settings"}
                for n in body["nodes"]:
                    assert set(n) <= setup.NODE_KEYS, set(n) - setup.NODE_KEYS
                    for ref in (n.get("credentials") or {}).values():
                        assert ref["id"] in {c["id"] for c in self.creds.values()}, (n["name"], ref)
                assert set(body["settings"]) <= setup.SETTINGS_KEYS
                wf.update(body)
                return httpx.Response(200, json=wf)
            if parts[3:] == ["publish"] and method == "POST":
                if parts[2] == setup.MAIN_ID:
                    assert setup.ERRORS_ID in self.published, "error workflow must be published first"
                self.published.append(parts[2])
                wf["activeVersionId"] = "v1"
                return httpx.Response(200, json={"id": parts[2]})
        return httpx.Response(404, json={"message": f"no route {method} {path}"})


@pytest.fixture
def sa_file(tmp_path: Path) -> Path:
    p = tmp_path / "sa.json"
    p.write_text(json.dumps({"type": "service_account", "client_email": "bot@proj.iam.gserviceaccount.com",
                             "private_key": SA_KEY}), encoding="utf-8")
    return p


def _asker(values: dict[str, str]) -> Any:
    order = iter([values["n8n_api"], values["hubspot"], values["slack"], values["imap"]])
    return lambda _prompt: next(order)


def _run(tmp_path: Path, sa_file: Path, fake: FakeN8n, values: dict[str, str] = SECRET_VALUES,
         env: str | None = "LEAD_AGENT_REVIEWER_KEY=rk-SECRET5\n", restarted: list[bool] | None = None) -> int:
    env_file = tmp_path / ".env"
    if env is not None:
        env_file.write_text(env, encoding="utf-8")
    args = Namespace(sa_key=str(sa_file), sheet_id="SHEET123", n8n_url="http://n8n.test", env_file=str(env_file),
                     dry_run=False)
    client = httpx.Client(base_url="http://n8n.test/api/v1", transport=httpx.MockTransport(fake.handle))

    def restart() -> bool:
        (restarted if restarted is not None else []).append(True)
        return True

    return setup.run(args, ask=_asker(values), ask_plain=lambda _p: "leads.test@example.com", client=client,
                     restart=restart)


def test_full_setup_creates_binds_and_publishes_without_printing_secrets(
        tmp_path: Path, sa_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n()
    assert _run(tmp_path, sa_file, fake) == 0
    assert set(fake.creds) == {"Lead Agent API key", "HubSpot private app", "Google service account", "Slack bot",
                               "n8n API", "IMAP mailbox"}
    assert fake.creds["Lead Agent API key"]["data"]["value"] == "Bearer rk-SECRET5"
    assert fake.creds["Google service account"]["data"]["privateKey"] == SA_KEY
    assert fake.creds["IMAP mailbox"]["data"]["password"] == "abcdefghijklmnop"  # spaces stripped
    sheets = next(n for n in fake.wfs[setup.MAIN_ID]["nodes"] if n["name"] == setup.SHEETS_NODE)
    assert sheets["parameters"]["documentId"]["value"] == "SHEET123"
    assert fake.published == [setup.ERRORS_ID, setup.MAIN_ID]
    out = capsys.readouterr().out
    for secret in [*SECRET_VALUES.values(), "abcdefghijklmnop", "SECRET4", "rk-SECRET5"]:
        assert secret not in out
    assert "FAIL" not in out and out.rstrip().endswith("ready for the test leads (docs/N8N-IMPORT.md step 8)")


def test_existing_credentials_are_kept_and_reused(tmp_path: Path, sa_file: Path,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n(existing=[{"id": "old1", "name": "Slack bot", "type": "slackApi"}])
    assert _run(tmp_path, sa_file, fake) == 0
    assert fake.creds["Slack bot"] == {"id": "old1", "name": "Slack bot", "type": "slackApi"}  # not overwritten
    assert "SKIP credential Slack bot" in capsys.readouterr().out
    slack = next(n for n in fake.wfs[setup.MAIN_ID]["nodes"] if n["type"] == "n8n-nodes-base.slack")
    assert slack["credentials"]["slackApi"]["id"] == "old1"


def test_existing_credential_of_another_type_stops_with_a_clear_message(
        tmp_path: Path, sa_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n(existing=[{"id": "x1", "name": "Slack bot", "type": "httpHeaderAuth"}])
    assert _run(tmp_path, sa_file, fake) == 1
    assert "exists with type httpHeaderAuth" in capsys.readouterr().out
    assert fake.published == []


def test_no_gmail_password_skips_the_credential_and_deactivates_the_imap_trigger(tmp_path: Path,
                                                                                  sa_file: Path) -> None:
    fake = FakeN8n()
    assert _run(tmp_path, sa_file, fake, values={**SECRET_VALUES, "imap": ""}) == 0
    assert "IMAP mailbox" not in fake.creds
    imap = next(n for n in fake.wfs[setup.MAIN_ID]["nodes"] if n["name"] == setup.IMAP_NODE)
    assert imap["disabled"] is True and "credentials" not in imap


def test_missing_reviewer_key_is_generated_into_env_and_the_stack_restarted(tmp_path: Path, sa_file: Path) -> None:
    fake, restarted = FakeN8n(), []
    assert _run(tmp_path, sa_file, fake, env="OTHER=1\nLEAD_AGENT_REVIEWER_KEY=\n", restarted=restarted) == 0
    env_file = tmp_path / ".env"
    key = setup.read_env_value(env_file, "LEAD_AGENT_REVIEWER_KEY")
    assert len(key) >= 40 and setup.read_env_value(env_file, "LEAD_AGENT_APPROVAL_SECRET")
    assert setup.read_env_value(env_file, "OTHER") == "1"
    assert env_file.read_text(encoding="utf-8").count("LEAD_AGENT_REVIEWER_KEY=") == 1  # replaced, not duplicated
    assert restarted == [True]
    assert fake.creds["Lead Agent API key"]["data"]["value"] == f"Bearer {key}"


def test_server_errors_are_retried(tmp_path: Path, sa_file: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup.time, "sleep", lambda _s: None)
    assert _run(tmp_path, sa_file, FakeN8n(fail_first=2)) == 0


def test_wrong_api_key_fails_clearly_and_changes_nothing(tmp_path: Path, sa_file: Path,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n()
    assert _run(tmp_path, sa_file, fake, values={**SECRET_VALUES, "n8n_api": "wrong"}) == 1
    assert "HTTP 401" in capsys.readouterr().out and fake.creds == {} and fake.published == []


def test_not_a_service_account_file_fails_before_any_prompt(tmp_path: Path) -> None:
    bad = tmp_path / "x.json"
    bad.write_text('{"type": "authorized_user"}', encoding="utf-8")
    args = Namespace(sa_key=str(bad), sheet_id="S", n8n_url="http://n8n.test", env_file=str(tmp_path / ".env"),
                     dry_run=False)

    def no_prompt(_p: str) -> str:
        raise AssertionError("must not ask for secrets")

    assert setup.run(args, ask=no_prompt, ask_plain=no_prompt) == 1


def test_slack_token_must_be_a_bot_token() -> None:
    order = iter(["k", "h", "https://hooks.slack.com/services/T/B/x", ""])
    with pytest.raises(SystemExit, match="xoxb-"):
        setup.ask_secrets(ask=lambda _p: next(order))


def test_dry_run_needs_no_secrets_and_calls_nothing(tmp_path: Path, sa_file: Path,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    args = Namespace(sa_key=str(sa_file), sheet_id="S", n8n_url="http://n8n.test", env_file=str(tmp_path / ".env"),
                     dry_run=True)

    def no_prompt(_p: str) -> str:
        raise AssertionError("dry run must not ask for secrets")

    assert setup.run(args, ask=no_prompt, ask_plain=no_prompt) == 0
    out = capsys.readouterr().out
    assert out.count("PLAN credential") == 6 and "SECRET4" not in out


def test_every_workflow_credential_has_a_spec_with_the_same_name_and_type() -> None:
    specs = {s["name"]: s["type"] for s in setup.credential_specs("r", "e", "k", {**SECRET_VALUES,
                                                                                   "imap_user": "u"})}
    for f in ("lead_automation", "lead_automation_errors"):
        wf = json.loads((WF_DIR / f"{f}.workflow.json").read_text(encoding="utf-8"))
        for n in wf["nodes"]:
            for ctype, ref in (n.get("credentials") or {}).items():
                assert specs.get(ref["name"]) == ctype, (n["name"], ref["name"], ctype)
