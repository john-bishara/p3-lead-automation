"""One-shot setup of the imported n8n workflows through n8n's public API (replaces steps 4-7 of docs/N8N-IMPORT.md).

Before running it: `docker compose --profile n8n up --build -d`, import the workflows (step 3), open
http://localhost:5678, create the owner account, then Settings -> n8n API -> Create an API key (all scopes).

    uv run --project api python scripts/setup_n8n.py --sa-key <path to the service-account JSON> --sheet-id <id>

What it does, one PASS / SKIP / FAIL line per step:
1. reads LEAD_AGENT_REVIEWER_KEY and LEAD_AGENT_APPROVAL_SECRET from .env; generates whichever is missing, writes it
   to .env and restarts the stack so the API and the UI use it
2. asks (hidden input) for the n8n API key, the HubSpot service key, the Slack bot token and the Gmail app password
   (empty = skip the mailbox trigger for now: its node is deactivated; a later run with the password turns it on)
3. checks each credential against n8n's own schema (required and allowed fields), then creates the 6 credentials the nodes look for by name
   (an existing credential with the same name is kept; delete it in n8n to replace it)
4. binds every node to those credentials, puts the sheet id on the Google Sheets node, saves both workflows
5. publishes the error workflow, then the main workflow

No secret is printed, logged or written anywhere except .env (git-ignored) and n8n's own credential store: every
error message is scrubbed of the values this run knows. `--dry-run` checks the inputs and prints the plan without
asking for secrets or calling n8n.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
MAIN_ID, ERRORS_ID = "LeadAutoMain0001", "LeadAutoErrors01"
SHEETS_NODE, IMAP_NODE, IMAP_CRED = "Google Sheets: add or update lead row", "Mailbox (IMAP)", "IMAP mailbox"
ENV_KEYS = ("LEAD_AGENT_REVIEWER_KEY", "LEAD_AGENT_APPROVAL_SECRET")
# The node and settings fields this script sends on PUT /workflows/{id}; the OpenAPI schema of n8n 3.4.3 allows
# these and a few more that these workflows do not use (and rejects anything else).
NODE_KEYS = {"id", "name", "webhookId", "disabled", "notesInFlow", "notes", "type", "typeVersion", "executeOnce",
             "alwaysOutputData", "retryOnFail", "maxTries", "waitBetweenTries", "continueOnFail", "onError",
             "position", "parameters", "credentials"}
SETTINGS_KEYS = {"saveExecutionProgress", "saveManualExecutions", "saveDataErrorExecution",
                 "saveDataSuccessExecution", "executionTimeout", "errorWorkflow", "timezone", "executionOrder",
                 "binaryMode", "callerPolicy", "callerIds", "timeSavedMode", "timeSavedPerExecution"}

Report = Callable[[str, str, str], None]


def report(status: str, step: str, detail: str = "") -> None:
    print(f"{status:<4} {step}" + (f": {detail}" if detail else ""), flush=True)


def scrub(text: str, values: Iterable[str]) -> str:
    """Replaces every known secret (and each line of a multi-line one, e.g. a private key) with ***."""
    parts = set()
    for v in values:
        if v:
            parts.update({v, json.dumps(v)[1:-1]})  # as is, and as it appears inside a JSON error body
            parts.update(line for line in v.splitlines() if len(line) >= 8)
    for p in sorted(parts, key=len, reverse=True):
        text = text.replace(p, "***")
    return text


# ----------------------------------------------------------------------------------------------- .env

def _read_env_text(env_file: Path) -> str:
    try:
        return env_file.read_bytes().decode("utf-8-sig") if env_file.exists() else ""
    except UnicodeDecodeError:
        raise SystemExit(f"FAIL .env: {env_file.name} is not UTF-8 (save it as UTF-8, e.g. in VS Code), then re-run")


def read_env_value(env_file: Path, name: str) -> str:
    """Plain KEY=VALUE reader for one variable, last line wins like docker compose; empty counts as missing."""
    value = ""
    for line in _read_env_text(env_file).splitlines():
        key, sep, val = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name:
            value = val.strip().strip('"').strip("'")
    return value


def set_env_values(env_file: Path, values: dict[str, str]) -> None:
    """Sets these names on every line that has them (or appends them). Every other line, the line endings and an
    `export ` prefix are kept. Written atomically (temp file + replace)."""
    text = _read_env_text(env_file)
    lines = text.splitlines(keepends=True)
    eol = "\r\n" if "\r\n" in text else "\n"
    seen = set()
    for i, line in enumerate(lines):
        body = line.rstrip("\r\n")
        prefix = "export " if body.lstrip().startswith("export ") else ""
        key = body.strip().removeprefix("export ").partition("=")[0].strip()
        if key in values and "=" in body:
            lines[i] = f"{prefix}{key}={values[key]}{line[len(body):] or eol}"
            seen.add(key)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += eol
    lines += [f"{k}={v}{eol}" for k, v in values.items() if k not in seen]
    fd, tmp = tempfile.mkstemp(dir=env_file.parent, prefix=".env.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write("".join(lines))
        os.replace(tmp, env_file)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def ensure_env_keys(env_file: Path, restart: Callable[[], bool], rep: Report = report) -> tuple[str, bool] | None:
    """Returns (reviewer key, whether it was generated now), or None if the stack could not be restarted."""
    current = {k: read_env_value(env_file, k) for k in ENV_KEYS}
    new = {k: secrets.token_urlsafe(32) for k, v in current.items() if not v}
    if not new:
        rep("PASS", ".env keys", "reviewer key and approval secret found (not shown)")
        return current["LEAD_AGENT_REVIEWER_KEY"], False
    set_env_values(env_file, new)
    rep("PASS", ".env keys", f"generated {', '.join(sorted(new))} (not shown)")
    if not restart():
        rep("FAIL", "restart stack", "`docker compose --profile n8n up -d` failed; run it yourself, then re-run")
        return None
    rep("PASS", "restart stack", "API and UI now use the new keys")
    return {**current, **new}["LEAD_AGENT_REVIEWER_KEY"], "LEAD_AGENT_REVIEWER_KEY" in new


def restart_stack() -> bool:
    try:
        r = subprocess.run(["docker", "compose", "--profile", "n8n", "up", "-d", "--wait"], cwd=ROOT,
                           capture_output=True, text=True, check=False, timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"     docker compose could not run: {type(e).__name__}", flush=True)
        return False
    if r.returncode != 0:  # its output is not shown: an interpolation error could quote a value from .env
        print("     see `docker compose --profile n8n logs` for the reason", flush=True)
    return r.returncode == 0


# ------------------------------------------------------------------------------------- service account

def read_service_account(path: Path) -> tuple[str, str] | None:
    """(client_email, private_key) from the Google JSON key file, or None if it is not one."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    email, key = data.get("client_email"), data.get("private_key")
    if data.get("type") != "service_account" or not email or "PRIVATE KEY" not in str(key):
        return None
    return str(email), str(key)


def sheet_id_from(value: str) -> str | None:
    """Accepts the id or the whole sheet URL; rejects the placeholder and anything that is not an id."""
    m = re.search(r"/d/([A-Za-z0-9_-]+)", value)
    sid = m.group(1) if m else value.strip()
    return sid if re.fullmatch(r"[A-Za-z0-9_-]{20,}", sid) and "REPLACE" not in sid else None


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
        # Used by the error workflow from inside the n8n container, where n8n itself is localhost:5678.
        {"name": "n8n API", "type": "n8nApi",
         "data": {"apiKey": s["n8n_api"], "baseUrl": "http://localhost:5678/api/v1"}},
    ]
    if s.get("imap"):
        specs.append({"name": IMAP_CRED, "type": "imap",
                      "data": {"user": s["imap_user"], "password": s["imap"], "host": "imap.gmail.com",
                               "port": 993, "secure": True, "allowUnauthorizedCerts": False}})
    return specs


class N8n:
    """Small client for n8n's public API: timeout on every call, retries with backoff on 429 / 5xx / network,
    error messages scrubbed of every secret this run knows."""

    def __init__(self, base_url: str, api_key: str, client: httpx.Client | None = None, tries: int = 3,
                 secrets_to_hide: Iterable[str] = ()) -> None:
        self.http = client or httpx.Client(base_url=base_url.rstrip("/") + "/api/v1", timeout=20, trust_env=False)
        self.http.headers["X-N8N-API-KEY"] = api_key
        self.tries = tries
        self.hide = [api_key, *secrets_to_hide]

    def call(self, method: str, path: str, body: Any = None, params: dict[str, str] | None = None,
             headers: dict[str, str] | None = None) -> Any:
        last = ""
        for attempt in range(self.tries):
            wait = 1.5 * 2**attempt
            try:
                r = self.http.request(method, path, json=body, params=params, headers=headers)
            except httpx.HTTPError as e:
                last = type(e).__name__
            else:
                if r.status_code < 400:
                    try:
                        return r.json() if r.content else {}
                    except ValueError:
                        raise RuntimeError(f"{method} {path}: n8n answered {r.status_code} with no JSON") from None
                last = f"HTTP {r.status_code}: {scrub(r.text, self.hide)[:300]}"  # scrub first, then cut
                if r.status_code not in (429, 500, 502, 503, 504):
                    break
                if r.status_code == 429 and r.headers.get("Retry-After", "").isdigit():
                    wait = min(30.0, float(r.headers["Retry-After"]))
            if attempt < self.tries - 1:
                time.sleep(wait)
        raise RuntimeError(scrub(f"{method} {path} failed: {last}", self.hide))

    def credentials(self) -> dict[str, dict[str, Any]]:
        found: dict[str, dict[str, Any]] = {}
        cursor = None
        while True:
            page = self.call("GET", "/credentials", params={"cursor": cursor} if cursor else None)
            for c in page.get("data", []):
                found[c["name"]] = c
            cursor = page.get("nextCursor")
            if not cursor:
                return found

    def schema_problems(self, spec: dict[str, Any]) -> list[str]:
        """Checks the data against n8n's own schema for the type: every required field sent, no unknown field."""
        schema = self.call("GET", f"/credentials/schema/{spec['type']}")
        known = set(schema.get("properties") or {})
        problems = [f"missing {f}" for f in schema.get("required", []) if f not in spec["data"]]
        if known:
            problems += [f"unknown {f}" for f in spec["data"] if f not in known]
        return problems


def create_credentials(api: N8n, specs: list[dict[str, Any]], fresh_reviewer_key: bool = False,
                       rep: Report = report) -> dict[str, dict[str, str]]:
    existing = api.credentials()
    out: dict[str, dict[str, str]] = {}
    for spec in specs:
        name = spec["name"]
        if name in existing:
            if existing[name]["type"] != spec["type"]:
                raise RuntimeError(f"credential {name!r} exists with type {existing[name]['type']}, "
                                   f"expected {spec['type']}; rename or delete it in n8n, then re-run")
            if fresh_reviewer_key and spec["type"] == "httpHeaderAuth":
                raise RuntimeError(f"a new reviewer key was just generated, so credential {name!r} is out of "
                                   "date; delete it in n8n (Overview -> Credentials), then re-run")
            out[name] = {"id": existing[name]["id"], "type": spec["type"]}
            rep("SKIP", f"credential {name}", "already exists, kept (delete it in n8n to replace it)")
            continue
        problems = api.schema_problems(spec)
        if problems:
            raise RuntimeError(f"credential {name!r} does not match n8n's schema: {', '.join(problems)}")
        # Same request -> same key, so a retried POST cannot create a second credential; a changed secret gives a
        # new key (n8n answers 422 when one key is reused for a different body). Only a hash prefix is sent.
        slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        digest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]
        made = api.call("POST", "/credentials", spec, headers={"Idempotency-Key": f"setup-n8n-{slug}-{digest}"})
        if not isinstance(made, dict) or "id" not in made:
            raise RuntimeError(f"credential {name!r}: n8n did not return an id")
        out[name] = {"id": str(made["id"]), "type": spec["type"]}
        rep("PASS", f"credential {name}", f"created ({spec['type']})")
    return out


# ------------------------------------------------------------------------------------------- workflows

def prepared_workflow(wf: dict[str, Any], creds: dict[str, dict[str, str]], sheet_id: str | None,
                      skip_imap: bool) -> tuple[dict[str, Any], list[str]]:
    """The PUT body: nodes bound to the real credential ids, the sheet id set, the IMAP trigger off when skipped
    and back on (with its credential) when not. Returns (body, problems)."""
    problems: list[str] = []
    nodes = []
    for node in wf["nodes"]:
        n = {k: v for k, v in node.items() if k in NODE_KEYS}
        if n["name"] == IMAP_NODE:
            if skip_imap:
                n["disabled"] = True
                n.pop("credentials", None)
            else:
                n["disabled"] = False
                n.setdefault("credentials", {"imap": {"id": "", "name": IMAP_CRED}})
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
    for wid, sid in ((ERRORS_ID, None), (MAIN_ID, sheet_id)):
        wf = api.call("GET", f"/workflows/{wid}")
        body, problems = prepared_workflow(wf, creds, sid, skip_imap)
        if problems:
            rep("FAIL", f"bind {wf['name']}", "; ".join(problems))
            return False
        api.call("PUT", f"/workflows/{wid}", body)
        extra = ""
        if sid:
            extra = " + sheet id" + (" + mailbox trigger off" if skip_imap else " + mailbox trigger on")
        rep("PASS", f"save {wf['name']}", f"credentials bound{extra}")
    ok = True
    for wid in (ERRORS_ID, MAIN_ID):  # the error workflow first, so the main one points at a live handler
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
        if "@" not in s["imap_user"]:
            raise SystemExit("FAIL secrets: the Gmail address is needed with an app password")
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
    sheet_id = sheet_id_from(args.sheet_id)
    if not sheet_id:
        report("FAIL", "sheet id", "give the id between /d/ and /edit in the sheet's URL (or the whole URL)")
        return 1
    if args.dry_run:
        missing = [k for k in ENV_KEYS if not read_env_value(Path(args.env_file), k)]
        report("PASS", ".env keys", f"missing {', '.join(missing)}: would be generated, stack restarted"
               if missing else "found")
        for spec in credential_specs("x", sa[0], "x", {"hubspot": "x", "slack": "x", "n8n_api": "x", "imap": "x",
                                                         "imap_user": "x"}):
            report("PLAN", f"credential {spec['name']}", f"{spec['type']} with fields {', '.join(spec['data'])}")
        report("PLAN", "workflows", f"bind credentials, sheet id on {SHEETS_NODE!r}, publish {ERRORS_ID} then "
                                    f"{MAIN_ID}")
        return 0
    env = ensure_env_keys(Path(args.env_file), restart)
    if not env:
        return 1
    reviewer_key, fresh = env
    s = ask_secrets(ask, ask_plain)
    hide = [v for k, v in s.items() if k != "imap_user"] + [sa[1], reviewer_key]
    api = N8n(args.n8n_url, s["n8n_api"], client, secrets_to_hide=hide)
    try:
        try:
            api.call("GET", f"/workflows/{MAIN_ID}")
        except RuntimeError as e:
            if "HTTP 404" in str(e):
                raise RuntimeError(f"workflow {MAIN_ID} not found: import with the command in step 3 (the UI "
                                   "import gives new ids)") from None
            raise
        report("PASS", "n8n API", "key accepted, main workflow found")
        creds = create_credentials(api, credential_specs(reviewer_key, sa[0], sa[1], s), fresh_reviewer_key=fresh)
        ok = setup_workflows(api, creds, sheet_id, skip_imap=not s["imap"])
    except RuntimeError as e:
        report("FAIL", "n8n", scrub(str(e), hide))
        return 1
    finally:
        if client is None:
            api.http.close()
    report("PASS" if ok else "FAIL", "setup", "ready for the test leads (docs/N8N-IMPORT.md step 8)" if ok else "")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    p.add_argument("--sa-key", required=True, help="path to the Google service-account JSON key (outside the repo)")
    p.add_argument("--sheet-id", required=True, help="the Google Sheet id (between /d/ and /edit), or its URL")
    p.add_argument("--n8n-url", default="http://localhost:5678")
    p.add_argument("--env-file", default=str(ROOT / ".env"))
    p.add_argument("--dry-run", action="store_true", help="check inputs and print the plan; no secrets, no calls")
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
