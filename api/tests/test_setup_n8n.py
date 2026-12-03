"""scripts/setup_n8n.py against a fake n8n public API (httpx.MockTransport): credentials, binding, publish, secrets,
and the .env edits."""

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
SA_KEY = "-----BEGIN PRIVATE KEY-----\nSECRET4SECRET4\n-----END PRIVATE KEY-----\n"
SHEET = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
ALL_SECRETS = [*SECRET_VALUES.values(), "abcdefghijklmnop", "SECRET4SECRET4", "rk-SECRET5"]

# Field lists of n8n-nodes-base 3.4.3's credential classes; required = no default (n8n's schema endpoint rule).
SCHEMAS = {
    "httpHeaderAuth": (["name", "value", "useCustomAuth"], []),
    "hubspotAppToken": (["appToken"], []),
    "googleApi": (["region", "email", "privateKey", "inpersonate", "delegatedEmail", "httpNode", "scopes"],
                  ["email", "privateKey"]),
    "slackApi": (["accessToken", "signatureSecret"], ["accessToken", "signatureSecret"]),
    "n8nApi": (["apiKey", "baseUrl"], []),
    "imap": (["user", "password", "host", "port", "secure", "allowUnauthorizedCerts"], []),
}
# What n8n 3.4.3's OpenAPI schema allows on PUT /workflows/{id} (hard-coded here, not taken from the script).
SPEC_NODE_KEYS = {"id", "name", "webhookId", "disabled", "notesInFlow", "notes", "type", "typeVersion",
                  "executeOnce", "alwaysOutputData", "retryOnFail", "maxTries", "waitBetweenTries", "continueOnFail",
                  "onError", "position", "parameters", "credentials", "customTelemetryTags", "extendsCredential"}


class FakeN8n:
    """Credentials, the two imported workflows, the schema endpoint and Idempotency-Key replay of n8n 3.4.3."""

    def __init__(self, existing: list[dict[str, str]] | None = None, fail_first: int = 0,
                 store_then_503: int = 0, echo_400: str = "") -> None:
        self.creds: dict[str, dict[str, Any]] = {c["name"]: dict(c) for c in existing or []}
        self.wfs = {}
        for f in ("lead_automation", "lead_automation_errors"):
            wf = json.loads((WF_DIR / f"{f}.workflow.json").read_text(encoding="utf-8"))
            self.wfs[wf["id"]] = {**wf, "activeVersionId": None}
        self.fail_first, self.store_then_503, self.echo_400 = fail_first, store_then_503, echo_400
        self.published: list[str] = []
        self.posts = 0
        self.idem: dict[str, dict[str, Any]] = {}

    def handle(self, req: httpx.Request) -> httpx.Response:
        if req.headers.get("X-N8N-API-KEY") != SECRET_VALUES["n8n_api"]:
            return httpx.Response(401, json={"message": "unauthorized"})
        if self.fail_first:
            self.fail_first -= 1
            return httpx.Response(503, text="busy")
        path, method = req.url.path.removeprefix("/api/v1"), req.method
        body = json.loads(req.content) if req.content else None
        if path == "/credentials" and method == "GET":
            return httpx.Response(200, json={"data": [{k: c[k] for k in ("id", "name", "type")}
                                                      for c in self.creds.values()], "nextCursor": None})
        if path.startswith("/credentials/schema/"):
            props, required = SCHEMAS[path.rsplit("/", 1)[1]]
            return httpx.Response(200, json={"type": "object", "additionalProperties": False,
                                             "properties": {p: {"type": "string"} for p in props},
                                             "required": required})
        if path == "/credentials" and method == "POST":
            return self._post_credential(req, body)
        parts = path.split("/")
        if parts[1] == "workflows" and parts[2] in self.wfs:
            wf = self.wfs[parts[2]]
            if len(parts) == 3 and method == "GET":
                return httpx.Response(200, json=copy.deepcopy(wf))
            if len(parts) == 3 and method == "PUT":
                assert set(body) == {"name", "nodes", "connections", "settings"}
                for n in body["nodes"]:
                    assert set(n) <= SPEC_NODE_KEYS, set(n) - SPEC_NODE_KEYS
                    for ref in (n.get("credentials") or {}).values():
                        assert ref["id"] in {c["id"] for c in self.creds.values()}, (n["name"], ref)
                wf.update(copy.deepcopy(body))
                return httpx.Response(200, json=wf)
            if parts[3:] == ["publish"] and method == "POST":
                if parts[2] == setup.MAIN_ID:
                    assert setup.ERRORS_ID in self.published, "error workflow must be published first"
                self.published.append(parts[2])
                wf["activeVersionId"] = "v1"
                return httpx.Response(200, json={"id": parts[2]})
        return httpx.Response(404, json={"message": f"no route {method} {path}"})

    def _post_credential(self, req: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        assert set(body) == {"name", "type", "data"}
        if self.echo_400 in ("any", body["type"]):  # a validation error that quotes the posted data
            return httpx.Response(400, json={"message": f"invalid data: {json.dumps(body['data'])}"})
        key = req.headers.get("Idempotency-Key", "")
        assert 1 <= len(key) <= 128
        if key in self.idem:
            return httpx.Response(200, json=self.idem[key])
        self.posts += 1
        cid = f"cred{self.posts}"
        self.creds[body["name"]] = {"id": cid, **body}
        reply = {"id": cid, "name": body["name"], "type": body["type"]}
        self.idem[key] = reply
        if self.store_then_503:  # stored, but the answer is lost: the retry must not create a second one
            self.store_then_503 -= 1
            return httpx.Response(503, text="gateway timeout")
        return httpx.Response(200, json=reply)


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(setup.time, "sleep", lambda _s: None)


@pytest.fixture
def sa_file(tmp_path: Path) -> Path:
    p = tmp_path / "sa.json"
    p.write_text(json.dumps({"type": "service_account", "client_email": "bot@proj.example",
                             "private_key": SA_KEY}), encoding="utf-8")
    return p


def _asker(values: dict[str, str]) -> Any:
    order = iter([values["n8n_api"], values["hubspot"], values["slack"], values["imap"]])
    return lambda _prompt: next(order)


GOOD_ENV = "LEAD_AGENT_REVIEWER_KEY=rk-SECRET5\nLEAD_AGENT_APPROVAL_SECRET=as-SECRET6\n"


def _run(tmp_path: Path, sa_file: Path, fake: FakeN8n, values: dict[str, str] = SECRET_VALUES,
         env: str | None = GOOD_ENV, restarted: list[bool] | None = None, sheet: str = SHEET,
         restart_ok: bool = True) -> int:
    env_file = tmp_path / ".env"
    if env is not None:
        env_file.write_bytes(env.encode("utf-8"))  # exact bytes (write_text would change the line endings)
    args = Namespace(sa_key=str(sa_file), sheet_id=sheet, n8n_url="http://n8n.test", env_file=str(env_file),
                     dry_run=False)
    client =httpx.Client(base_url="http://n8n.test/api/v1", transport=httpx.MockTransport(fake.handle))

    def restart() -> bool:
        if restarted is not None:
            restarted.append(True)
        return restart_ok

    return setup.run(args, ask=_asker(values), ask_plain=lambda _p: "leads.test@example.com", client=client,
                     restart=restart)


def _node(fake: FakeN8n, name: str) -> dict[str, Any]:
    return next(n for n in fake.wfs[setup.MAIN_ID]["nodes"] if n["name"] == name)


def test_full_setup_creates_binds_and_publishes_without_printing_secrets(
        tmp_path: Path, sa_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n()
    assert _run(tmp_path, sa_file, fake) == 0
    assert set(fake.creds) == {"Lead Agent API key", "HubSpot private app", "Google service account", "Slack bot",
                               "n8n API", "IMAP mailbox"}
    assert fake.creds["Lead Agent API key"]["data"]["value"] == "Bearer rk-SECRET5"
    assert fake.creds["Google service account"]["data"]["privateKey"] == SA_KEY
    assert fake.creds["IMAP mailbox"]["data"]["password"] == "abcdefghijklmnop"  # spaces stripped
    assert _node(fake, setup.SHEETS_NODE)["parameters"]["documentId"]["value"] == SHEET
    assert _node(fake, setup.IMAP_NODE)["disabled"] is False
    assert fake.published == [setup.ERRORS_ID, setup.MAIN_ID]
    out = capsys.readouterr().out
    assert not [s for s in ALL_SECRETS if s in out]
    assert "FAIL" not in out and out.rstrip().endswith("ready for the test leads (docs/N8N-IMPORT.md step 8)")


def test_an_error_body_that_echoes_the_secrets_is_scrubbed(tmp_path: Path, sa_file: Path,
                                                           capsys: pytest.CaptureFixture[str]) -> None:
    assert _run(tmp_path, sa_file, FakeN8n(echo_400="any")) == 1
    out = capsys.readouterr().out
    assert "HTTP 400" in out and "***" in out
    assert not [s for s in ALL_SECRETS if s in out]


def test_a_long_secret_across_the_cut_of_an_error_body_is_not_printed_in_part(
        tmp_path: Path, sa_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lines = [("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/AB" + str(i))[-64:] for i in range(20)]
    pem = "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"
    sa_file.write_text(json.dumps({"type": "service_account", "client_email": "bot@proj.example",
                                   "private_key": pem}), encoding="utf-8")
    assert _run(tmp_path, sa_file, FakeN8n(echo_400="googleApi")) == 1
    out = capsys.readouterr().out
    assert "HTTP 400" in out
    assert not [line[i:i + 8] for line in lines for i in range(len(line) - 7) if line[i:i + 8] in out]


def test_a_lost_answer_after_the_credential_was_stored_does_not_create_a_duplicate(tmp_path: Path,
                                                                                   sa_file: Path) -> None:
    fake = FakeN8n(store_then_503=1)
    assert _run(tmp_path, sa_file, fake) == 0
    assert fake.posts == 6  # one per credential, although the first answer was lost and the POST retried


def test_existing_credentials_are_kept_and_reused(tmp_path: Path, sa_file: Path,
                                                  capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n(existing=[{"id": "old1", "name": "Slack bot", "type": "slackApi"}])
    assert _run(tmp_path, sa_file, fake) == 0
    assert fake.creds["Slack bot"] == {"id": "old1", "name": "Slack bot", "type": "slackApi"}  # not overwritten
    assert "SKIP credential Slack bot: already exists, kept (delete it in n8n to replace it)" in capsys.readouterr().out
    slack = next(n for n in fake.wfs[setup.MAIN_ID]["nodes"] if n["type"] == "n8n-nodes-base.slack")
    assert slack["credentials"]["slackApi"]["id"] == "old1"


def test_existing_credential_of_another_type_stops_with_a_clear_message(
        tmp_path: Path, sa_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n(existing=[{"id": "x1", "name": "Slack bot", "type": "httpHeaderAuth"}])
    assert _run(tmp_path, sa_file, fake) == 1
    assert "exists with type httpHeaderAuth" in capsys.readouterr().out
    assert fake.published == []


def test_a_kept_api_key_credential_is_refused_when_the_reviewer_key_was_just_generated(
        tmp_path: Path, sa_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n(existing=[{"id": "k1", "name": "Lead Agent API key", "type": "httpHeaderAuth"}])
    assert _run(tmp_path, sa_file, fake, env="") == 1
    assert "out of date; delete it in n8n" in capsys.readouterr().out


def test_mailbox_skipped_first_then_added_on_a_later_run(tmp_path: Path, sa_file: Path) -> None:
    fake = FakeN8n()
    assert _run(tmp_path, sa_file, fake, values={**SECRET_VALUES, "imap": ""}) == 0
    imap = _node(fake, setup.IMAP_NODE)
    assert "IMAP mailbox" not in fake.creds and imap["disabled"] is True and "credentials" not in imap
    assert _run(tmp_path, sa_file, fake) == 0  # second run, now with the app password
    imap = _node(fake, setup.IMAP_NODE)
    assert imap["disabled"] is False
    assert imap["credentials"]["imap"]["id"] == fake.creds["IMAP mailbox"]["id"]


def test_missing_env_keys_are_generated_and_the_stack_restarted(tmp_path: Path, sa_file: Path) -> None:
    fake, restarted = FakeN8n(), []
    env = "# my settings\r\nOTHER=1\r\n\r\nexport LEAD_AGENT_REVIEWER_KEY=\r\nLEAD_AGENT_REVIEWER_KEY=\r\n"
    assert _run(tmp_path, sa_file, fake, env=env, restarted=restarted) == 0
    env_file = tmp_path / ".env"
    raw = env_file.read_bytes().decode("utf-8")
    key = setup.read_env_value(env_file, "LEAD_AGENT_REVIEWER_KEY")
    assert len(key) >= 40 and setup.read_env_value(env_file, "LEAD_AGENT_APPROVAL_SECRET")
    lines = raw.split("\r\n")
    assert lines[:3] == ["# my settings", "OTHER=1", ""]  # other lines and CRLF endings kept
    assert lines[3] == f"export LEAD_AGENT_REVIEWER_KEY={key}" and lines[4] == f"LEAD_AGENT_REVIEWER_KEY={key}"
    assert "\n" not in raw.replace("\r\n", "")
    assert restarted == [True]
    assert fake.creds["Lead Agent API key"]["data"]["value"] == f"Bearer {key}"


def test_only_the_missing_approval_secret_is_generated(tmp_path: Path, sa_file: Path) -> None:
    restarted: list[bool] = []
    assert _run(tmp_path, sa_file, FakeN8n(), env="LEAD_AGENT_REVIEWER_KEY=rk-SECRET5\n", restarted=restarted) == 0
    env_file = tmp_path / ".env"
    assert setup.read_env_value(env_file, "LEAD_AGENT_REVIEWER_KEY") == "rk-SECRET5"
    assert len(setup.read_env_value(env_file, "LEAD_AGENT_APPROVAL_SECRET")) >= 40
    assert restarted == [True]


def test_a_bom_in_env_is_read_and_a_utf16_env_fails_clearly(tmp_path: Path) -> None:
    f = tmp_path / ".env"
    f.write_bytes("﻿LEAD_AGENT_REVIEWER_KEY=abc\n".encode())
    assert setup.read_env_value(f, "LEAD_AGENT_REVIEWER_KEY") == "abc"
    f.write_bytes("LEAD_AGENT_REVIEWER_KEY=abc\n".encode("utf-16"))
    with pytest.raises(SystemExit, match="not UTF-8"):
        setup.read_env_value(f, "LEAD_AGENT_REVIEWER_KEY")


def test_a_failed_restart_stops_before_asking_for_secrets(tmp_path: Path, sa_file: Path,
                                                          capsys: pytest.CaptureFixture[str]) -> None:
    args = Namespace(sa_key=str(sa_file), sheet_id=SHEET, n8n_url="http://n8n.test",
                     env_file=str(tmp_path / ".env"), dry_run=False)

    def no_prompt(_p: str) -> str:
        raise AssertionError("must not ask for secrets")

    assert setup.run(args, ask=no_prompt, ask_plain=no_prompt, restart=lambda: False) == 1
    assert "FAIL restart stack" in capsys.readouterr().out


def test_restart_stack_reports_a_missing_docker_instead_of_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: Any, **_k: Any) -> Any:
        raise FileNotFoundError("docker")

    monkeypatch.setattr(setup.subprocess, "run", boom)
    assert setup.restart_stack() is False


def test_server_errors_are_retried(tmp_path: Path, sa_file: Path) -> None:
    assert _run(tmp_path, sa_file, FakeN8n(fail_first=2)) == 0


def test_wrong_api_key_fails_clearly_and_changes_nothing(tmp_path: Path, sa_file: Path,
                                                         capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n()
    assert _run(tmp_path, sa_file, fake, values={**SECRET_VALUES, "n8n_api": "wrong-key-xyz"}) == 1
    out = capsys.readouterr().out
    assert "HTTP 401" in out and "wrong-key-xyz" not in out and fake.creds == {} and fake.published == []


def test_missing_workflow_points_at_the_import_step(tmp_path: Path, sa_file: Path,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeN8n()
    del fake.wfs[setup.MAIN_ID]
    assert _run(tmp_path, sa_file, fake) == 1
    assert "import with the command in step 3" in capsys.readouterr().out


@pytest.mark.parametrize(("value", "expected"), [
    (SHEET, SHEET),
    (f"https://docs.google.com/spreadsheets/d/{SHEET}/edit#gid=0", SHEET),
    ("REPLACE_WITH_YOUR_SHEET_ID", None),
    ("short", None),
])
def test_sheet_id_accepts_the_id_or_the_url(value: str, expected: str | None) -> None:
    assert setup.sheet_id_from(value) == expected


def test_not_a_service_account_file_fails_before_any_prompt(tmp_path: Path) -> None:
    bad = tmp_path / "x.json"
    bad.write_text('{"type": "authorized_user"}', encoding="utf-8")
    args = Namespace(sa_key=str(bad), sheet_id=SHEET, n8n_url="http://n8n.test", env_file=str(tmp_path / ".env"),
                     dry_run=False)

    def no_prompt(_p: str) -> str:
        raise AssertionError("must not ask for secrets")

    assert setup.run(args, ask=no_prompt, ask_plain=no_prompt) == 1


def test_slack_token_must_be_a_bot_token_and_a_gmail_password_needs_an_address() -> None:
    order = iter(["k", "h", "https://hooks.slack.com/services/T/B/x", ""])
    with pytest.raises(SystemExit, match="xoxb-"):
        setup.ask_secrets(ask=lambda _p: next(order))
    order = iter(["k", "h", "xoxb-1", "pw"])
    with pytest.raises(SystemExit, match="Gmail address"):
        setup.ask_secrets(ask=lambda _p: next(order), ask_plain=lambda _p: "")


def test_dry_run_needs_no_secrets_and_calls_nothing(tmp_path: Path, sa_file: Path,
                                                    capsys: pytest.CaptureFixture[str]) -> None:
    args = Namespace(sa_key=str(sa_file), sheet_id=SHEET, n8n_url="http://n8n.test",
                     env_file=str(tmp_path / ".env"), dry_run=True)

    def no_prompt(_p: str) -> str:
        raise AssertionError("dry run must not ask for secrets")

    assert setup.run(args, ask=no_prompt, ask_plain=no_prompt) == 0
    out = capsys.readouterr().out
    assert out.count("PLAN credential") == 6 and "SECRET4" not in out


def test_every_spec_fits_n8n_schema_and_every_workflow_credential_has_a_spec() -> None:
    specs = setup.credential_specs("r", "e", "k", {**SECRET_VALUES, "imap_user": "u"})
    for s in specs:
        props, required = SCHEMAS[s["type"]]
        assert set(required) <= set(s["data"]) <= set(props), s["name"]
    by_name = {s["name"]: s["type"] for s in specs}
    for f in ("lead_automation", "lead_automation_errors"):
        wf = json.loads((WF_DIR / f"{f}.workflow.json").read_text(encoding="utf-8"))
        for n in wf["nodes"]:
            for ctype, ref in (n.get("credentials") or {}).items():
                assert by_name.get(ref["name"]) == ctype, (n["name"], ref["name"], ctype)
