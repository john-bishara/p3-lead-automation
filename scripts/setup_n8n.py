"""One-shot setup of the imported n8n workflows through n8n's public API (replaces steps 4-7 of docs/N8N-IMPORT.md).

Before running it: `docker compose --profile n8n up --build -d`, import the workflows (step 3), open
http://localhost:5678, create the owner account, then Settings -> n8n API -> Create an API key (all scopes).

    uv run --project api python scripts/setup_n8n.py --sa-key <path to the service-account JSON> --sheet-id <id>

What it does, one PASS / SKIP / FAIL line per step:
1. reads LEAD_AGENT_REVIEWER_KEY from .env; if it is missing, generates it and LEAD_AGENT_APPROVAL_SECRET, writes
   both to .env and restarts the stack so the API and the UI use them
2. asks (hidden input) for the n8n API key, the HubSpot service key, the Slack bot token and the Gmail app password
   (empty = skip the mailbox trigger: its node is deactivated in n8n)
3. creates the 6 credentials the nodes look for by name (an existing credential with the same name is kept)
4. binds every node to those credentials, puts the sheet id on the Google Sheets node, saves both workflows
5. publishes the error workflow, then the main workflow

No secret is printed, logged or written anywhere except .env (git-ignored) and n8n's own credential store.
`--dry-run` checks the inputs and prints the plan without asking for secrets or calling n8n.
"""

from __future__ import annotations

import argparse
import getpass
import json
import secrets
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
MAIN_ID, ERRORS_ID = "LeadAutoMain0001", "LeadAutoErrors01"
SHEETS_NODE, IMAP_NODE = "Google Sheets: append lead row", "Mailbox (IMAP)"
# Fields n8n 3.4.3 accepts on PUT /workflows/{id} (its OpenAPI schema rejects any other key).
NODE_KEYS = {"id", "name", "webhookId", "disabled", "notesInFlow", "notes", "type", "typeVersion", "executeOnce",
             "alwaysOutputData", "retryOnFail", "maxTries", "waitBetweenTries", "continueOnFail", "onError",
             "position", "parameters", "credentials"}
SETTINGS_KEYS = {"saveExecutionProgress", "saveManualExecutions", "saveDataErrorExecution",
                 "saveDataSuccessExecution", "executionTimeout", "errorWorkflow", "timezone", "executionOrder",
                 "binaryMode", "callerPolicy", "callerIds", "timeSavedMode", "timeSavedPerExecution"}

Report = Callable[[str, str, str], None]


def report(status: str, step: str, detail: str = "") -> None:
    print(f"{status:<4} {step}" + (f": {detail}" if detail else ""), flush=True)


# ----------------------------------------------------------------------------------------------- .env

def read_env_value(env_file: Path, name: str) -> str:
    """Plain KEY=VALUE reader for one variable (no dependency); an empty value counts as missing."""
    if not env_file.exists():
        return ""
    value = ""
    for line in env_file.read_text(encoding="utf-8").splitlines():
        key, sep, val = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name:
            value = val.strip().strip('"').strip("'")
    return value


def set_env_values(env_file: Path, values: dict[str, str]) -> None:
    """Replaces `NAME=...` lines for these names (or appends them); every other line is kept as it is."""
    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.exists() else []
    todo = dict(values)
    for i, line in enumerate(lines):
        key = line.strip().removeprefix("export ").partition("=")[0].strip()
        if key in todo:
            lines[i] = f"{key}={todo.pop(key)}"
    lines += [f"{k}={v}" for k, v in todo.items()]
    env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")


def ensure_reviewer_key(env_file: Path, restart: Callable[[], bool], rep: Report = report) -> str | None:
    key = read_env_value(env_file, "LEAD_AGENT_REVIEWER_KEY")
    if key:
        rep("PASS", ".env reviewer key", "found (not shown)")
        return key
    new = {"LEAD_AGENT_REVIEWER_KEY": secrets.token_urlsafe(32)}
    if not read_env_value(env_file, "LEAD_AGENT_APPROVAL_SECRET"):
        new["LEAD_AGENT_APPROVAL_SECRET"] = secrets.token_urlsafe(32)
    set_env_values(env_file, new)
    rep("PASS", ".env keys", f"generated {', '.join(sorted(new))} (not shown)")
    if not restart():
        rep("FAIL", "restart stack", "`docker compose --profile n8n up -d` failed; run it yourself, then re-run")
        return None
    rep("PASS", "restart stack", "API and UI now use the new keys")
    return new["LEAD_AGENT_REVIEWER_KEY"]


def restart_stack() -> bool:
    r = subprocess.run(["docker", "compose", "--profile", "n8n", "up", "-d", "--wait"], cwd=ROOT,
                       capture_output=True, text=True, check=False, timeout=600)
    return r.returncode == 0


# ------------------------------------------------------------------------------------- service account

def read_service_account(path: Path) -> tuple[str, str] | None:
    """(client_email, private_key) from the Google JSON key file, or None if it is not one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    email, key = data.get("client_email"), data.get("private_key")
    if data.get("type") != "service_account" or not email or "PRIVATE KEY" not in str(key):
        return None
    return str(email), str(key)


# ------------------------------------------------------------------------------------------ credentials

def credential_specs(reviewer_key: str, sa_email: str, sa_key: str, s: dict[str, str]) -> list[dict[str, Any]]:
    """The 6 credentials, with the exact names the workflow nodes use and n8n 3.4.3's field names."""
    specs: list[dict[str, Any]] = [
        {"name": "Lead Agent API key", "type": "httpHeaderAuth",
         "data": {"name": "Authorization", "value": f"Bearer {reviewer_key}"}},
        {"name": "HubSpot private app", "type": "hubspotAppToken", "data": {"appToken": s["hubspot"]}},
        {"name": "Google service account", "type": "googleApi",
         "data": {"region": "global", "email": sa_email, "privateKey": sa_key, "inpersonate": False,
                  "httpNode": False}},
        {"name": "Slack bot", "type": "slackApi", "data": {"accessToken": s["slack"], "signatureSecret": ""}},
        {"name": "n8n API", "type": "n8nApi",
         "data": {"apiKey": s["n8n_api"], "baseUrl": "http://localhost:5678/api/v1"}},
    ]
    if s.get("imap"):
        specs.append({"name": "IMAP mailbox", "type": "imap",
                      "data": {"user": s["imap_user"], "password": s["imap"], "host": "imap.gmail.com",
                               "port": 993, "secure": True, "allowUnauthorizedCerts": False}})
    return specs


class N8n:
    """Small client for n8n's public API: timeout on every call, retries with backoff on 429 / 5xx / network."""

    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None, tries: int = 3) -> None:
        self.http = client or httpx.Client(base_url=base_url.rstrip("/") + "/api/v1", timeout=20)
        self.http.headers["X-N8N-API-KEY"] = api_key
        self.tries = tries

    def call(self, method: str, path: str, body: Any = None) -> Any:
        last = ""
        for attempt in range(self.tries):
            try:
                r = self.http.request(method, path, json=body)
            except httpx.HTTPError as e:
                last = f"{type(e).__name__}"
            else:
                if r.status_code < 400:
                    return r.json() if r.content else {}
                last = f"HTTP {r.status_code}: {r.text[:300]}"
                if r.status_code not in (429, 500, 502, 503, 504):
                    break
            time.sleep(0 if attempt == self.tries - 1 else 1.5 * 2**attempt)
        raise RuntimeError(f"{method} {path} failed: {last}")

    def credentials(self) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        cursor = None
        while True:
            page = self.call("GET", "/credentials" + (f"?cursor={cursor}" if cursor else ""))
            for c in page.get("data", []):
                found[c["name"]] = c
            cursor = page.get("nextCursor")
            if not cursor:
                return found


def create_credentials(api: N8n, specs: list[dict[str, Any]], rep: Report = report) -> dict[str, dict[str, str]]:
    existing = api.credentials()
    out: dict[str, dict[str, str]] = {}
    for spec in specs:
        name = spec["name"]
        if name in existing:
            if existing[name]["type"] != spec["type"]:
                raise RuntimeError(f"credential {name!r} exists with type {existing[name]['type']}, "
                                   f"expected {spec['type']}; rename or delete it in n8n, then re-run")
            out[name] = {"id": existing[name]["id"], "type": spec["type"]}
            rep("SKIP", f"credential {name}", "already exists, kept as it is")
            continue
        made = api.call("POST", "/credentials", spec)
        out[name] = {"id": made["id"], "type": spec["type"]}
        rep("PASS", f"credential {name}", f"created ({spec['type']})")
    return out


# ------------------------------------------------------------------------------------------- workflows

def prepared_workflow(wf: dict[str, Any], creds: dict[str, dict[str, str]], sheet_id: str | None,
                      skip_imap: bool) -> tuple[dict[str, Any], list[str]]:
    """The PUT body: nodes bound to the real credential ids, the sheet id set, IMAP deactivated if skipped.
    Returns (body, problems); a problem is a node credential that has no matching credential."""
    problems: list[str] = []
    nodes = []
    for node in wf["nodes"]:
        n = {k: v for k, v in node.items() if k in NODE_KEYS}
        if skip_imap and n["name"] == IMAP_NODE:
            n["disabled"] = True
            n.pop("credentials", None)
        for ctype, ref in (n.get("credentials") or {}).items():
            c = creds.get(ref.get("name", ""))
            if not c or c["type"] != ctype:
                problems.append(f"{n['name']}: no {ctype} credential named {ref.get('name')!r}")
                continue
            ref["id"] = c["id"]
        if sheet_id and n["name"] == SHEETS_NODE:
            n["parameters"]["documentId"] = {"__rl": True, "mode": "id", "value": sheet_id}
        nodes.append(n)
    settings = {k: v for k, v in (wf.get("settings") or {}).items() if k in SETTINGS_KEYS}
    body = {"name": wf["name"], "nodes": nodes, "connections": wf["connections"], "settings": settings}
    return body, problems


def setup_workflows(api: N8n, creds: dict[str, dict[str, str]], sheet_id: str, skip_imap: bool,
                    rep: Report = report) -> bool:
    ok = True
    for wid, sid in ((ERRORS_ID, None), (MAIN_ID, sheet_id)):
        wf = api.call("GET", f"/workflows/{wid}")
        body, problems = prepared_workflow(wf, creds, sid, skip_imap)
        if problems:
            rep("FAIL", f"bind {wf['name']}", "; ".join(problems))
            return False
        api.call("PUT", f"/workflows/{wid}", body)
        extra = " + sheet id" if sid else ""
        extra += " + mailbox trigger deactivated" if (sid and skip_imap) else ""
        rep("PASS", f"save {wf['name']}", f"credentials bound{extra}")
    for wid in (ERRORS_ID, MAIN_ID):  # the error workflow first, so the main one can point at a live handler
        api.call("POST", f"/workflows/{wid}/publish", {})
        live = api.call("GET", f"/workflows/{wid}")
        published = bool(live.get("activeVersionId") or live.get("active"))
        rep("PASS" if published else "FAIL", f"publish {live['name']}", "" if published else "not live after publish")
        ok = ok and published
    return ok


# ------------------------------------------------------------------------------------------------ main

def ask_secrets(ask: Callable[[str], str] = getpass.getpass,
                ask_plain: Callable[[str], str] = input) -> dict[str, str]:
    s = {
        "n8n_api": ask("n8n API key (Settings -> n8n API): ").strip(),
        "hubspot": ask("HubSpot service key: ").strip(),
        "slack": ask("Slack bot token (xoxb-...): ").strip(),
        "imap": ask("Gmail app password (Enter = skip the mailbox trigger for now): ").replace(" ", "").strip(),
    }
    if s["imap"]:
        s["imap_user"] = ask_plain("Gmail address of the test mailbox: ").strip()
    missing = [k for k in ("n8n_api", "hubspot", "slack") if not s[k]]
    if missing:
        raise SystemExit(f"FAIL secrets: empty {', '.join(missing)}")
    if not s["slack"].startswith("xoxb-"):
        raise SystemExit("FAIL secrets: the Slack token must be a bot token starting with xoxb-")
    return s


def run(args: argparse.Namespace, ask: Callable[[str], str] = getpass.getpass,
        ask_plain: Callable[[str], str] = input, client: httpx.Client | None = None,
        restart: Callable[[], bool] = restart_stack) -> int:
    sa = read_service_account(Path(args.sa_key))
    if not sa:
        report("FAIL", "service-account key file", "not a Google service-account JSON key")
        return 1
    report("PASS", "service-account key file", f"{sa[0]} (private key not shown)")
    if args.dry_run:
        has_key = bool(read_env_value(Path(args.env_file), "LEAD_AGENT_REVIEWER_KEY"))
        report("PASS", ".env reviewer key", "found" if has_key else "missing: would be generated, stack restarted")
        for spec in credential_specs("x", sa[0], "x", {"hubspot": "x", "slack": "x", "n8n_api": "x", "imap": "x",
                                                         "imap_user": "x"}):
            report("PLAN", f"credential {spec['name']}", f"{spec['type']} with fields {', '.join(spec['data'])}")
        report("PLAN", "workflows", f"bind credentials, sheet id on {SHEETS_NODE!r}, publish {ERRORS_ID} then "
                                    f"{MAIN_ID}")
        return 0
    reviewer_key = ensure_reviewer_key(Path(args.env_file), restart)
    if not reviewer_key:
        return 1
    s = ask_secrets(ask, ask_plain)
    api = N8n(args.n8n_url, s["n8n_api"], client)
    try:
        api.call("GET", f"/workflows/{MAIN_ID}")
        report("PASS", "n8n API", "key accepted, main workflow found")
        creds = create_credentials(api, credential_specs(reviewer_key, sa[0], sa[1], s))
        ok = setup_workflows(api, creds, args.sheet_id, skip_imap=not s["imap"])
    except RuntimeError as e:
        report("FAIL", "n8n", str(e))
        return 1
    report("PASS" if ok else "FAIL", "setup", "ready for the test leads (docs/N8N-IMPORT.md step 8)" if ok else "")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--sa-key", required=True, help="path to the Google service-account JSON key (outside the repo)")
    p.add_argument("--sheet-id", required=True, help="the Google Sheet id (between /d/ and /edit in its URL)")
    p.add_argument("--n8n-url", default="http://localhost:5678")
    p.add_argument("--env-file", default=str(ROOT / ".env"))
    p.add_argument("--dry-run", action="store_true", help="check inputs and print the plan; no secrets, no calls")
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
