"""Check every n8n workflow export under integrations/n8n/ (or the folder given as the first argument).

A workflow fails if:
  1. any node is a NoOp placeholder (n8n-nodes-base.noOp),
  2. any node is disabled,
  3. any node that talks to the outside world lacks node-level retry settings
     (retryOnFail: true, maxTries 2..5, waitBetweenTries 1..5000 ms - the limits n8n's UI allows),
  4. it is not itself an error workflow and has no settings.errorWorkflow,
  5. a credential value or token appears anywhere in the file (credentials may only be referenced by id + name),
  6. a connection points at a node that does not exist.
In a folder, every settings.errorWorkflow must name the id of an error workflow in that same folder.

"Talks to the outside world" is decided by an allowlist of local node types: anything NOT on the list (HTTP
Request, HubSpot, Google Sheets, Slack, a node added later...) must have retries. Triggers are exempt.

Exit code 0 = all good (also when the folder is empty), 1 = problems found (printed one per line).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DIR = ROOT / "integrations" / "n8n"

NOOP = "n8n-nodes-base.noOp"
ERROR_TRIGGER = "n8n-nodes-base.errorTrigger"

# Nodes that run inside n8n and make no outside call: no retry settings required.
LOCAL_TYPES = {
    f"n8n-nodes-base.{t}"
    for t in ("code", "set", "if", "switch", "merge", "wait", "stickyNote", "respondToWebhook", "removeDuplicates",
              "filter", "splitOut", "aggregate", "sort", "limit", "dateTime", "crypto", "stopAndError",
              "executionData", "splitInBatches", "renameKeys", "noOp")
}
TRIGGER_TYPES = {"n8n-nodes-base.webhook", "n8n-nodes-base.formTrigger", "n8n-nodes-base.emailReadImap",
                 ERROR_TRIGGER}

MAX_TRIES = (2, 5)
WAIT_MS = (1, 5000)

SECRET_PATTERNS = [
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"), "bearer token"),
    (re.compile(r"\bpat-(na|eu)\d-[0-9a-f-]{20,}", re.IGNORECASE), "HubSpot private-app token"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "Slack token"),
    (re.compile(r"hooks\.slack\.com/services/[A-Za-z0-9/]+"), "Slack webhook URL"),
    (re.compile(r"\bsk-an[t]-[A-Za-z0-9_-]{10,}"), "Anthropic API key"),  # [t] keeps the literal out of the repo
    (re.compile(r"\bAIza[0-9A-Za-z_-]{30,}"), "Google API key"),
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), "private key"),
]
SECRET_FIELD = re.compile(r"(password|passwd|secret|token|api_?key|apikey|private_?key|access_?key)$", re.IGNORECASE)


def is_trigger(node_type: str) -> bool:
    return node_type in TRIGGER_TYPES or node_type.endswith("Trigger")


def _strings(value: Any, path: str = "") -> list[tuple[str, str]]:
    """All (path, string) pairs inside a JSON value."""
    if isinstance(value, str):
        return [(path, value)]
    if isinstance(value, dict):
        return [pair for k, v in value.items() for pair in _strings(v, f"{path}.{k}" if path else str(k))]
    if isinstance(value, list):
        return [pair for i, v in enumerate(value) for pair in _strings(v, f"{path}[{i}]")]
    return []


def _secret_problems(label: str, value: Any) -> list[str]:
    problems = []
    for path, text in _strings(value):
        for pattern, kind in SECRET_PATTERNS:
            if pattern.search(text):
                problems.append(f"{label}: possible secret ({kind}) at {path}")
        field = path.rsplit(".", 1)[-1]
        literal = text.strip() and not text.startswith("=")  # n8n expressions start with "="
        if SECRET_FIELD.search(field) and literal:
            problems.append(f"{label}: literal value in secret-named field {path} (use a credential)")
    return problems


def _retry_problems(label: str, node: dict[str, Any]) -> list[str]:
    problems = []
    if node.get("retryOnFail") is not True:
        problems.append(f"{label}: external-call node needs node-level retryOnFail: true")
    tries = node.get("maxTries")
    if not isinstance(tries, int) or not MAX_TRIES[0] <= tries <= MAX_TRIES[1]:
        problems.append(f"{label}: maxTries must be an integer {MAX_TRIES[0]}-{MAX_TRIES[1]} (got {tries!r})")
    wait = node.get("waitBetweenTries")
    if not isinstance(wait, int) or not WAIT_MS[0] <= wait <= WAIT_MS[1]:
        problems.append(f"{label}: waitBetweenTries must be {WAIT_MS[0]}-{WAIT_MS[1]} ms (got {wait!r})")
    return problems


def validate_workflow(wf: dict[str, Any], source: str = "") -> list[str]:
    prefix = f"{source}: " if source else ""
    if not isinstance(wf, dict) or not isinstance(wf.get("nodes", []), list):
        return [f"{prefix}not an n8n workflow export (expected an object with a 'nodes' list)"]
    problems: list[str] = []
    nodes = wf.get("nodes") or []
    names = {n.get("name") for n in nodes}
    is_error_workflow = any(n.get("type") == ERROR_TRIGGER for n in nodes)

    for node in nodes:
        label = f"{prefix}node '{node.get('name')}'"
        ntype = str(node.get("type", ""))
        if ntype == NOOP:
            problems.append(f"{label}: NoOp placeholder node")
        if node.get("disabled"):
            problems.append(f"{label}: node is disabled")
        if ntype not in LOCAL_TYPES and not is_trigger(ntype):
            problems += _retry_problems(label, node)
        problems += _secret_problems(label, node)  # the whole node: parameters, notes, credential refs...
        for cred_type, ref in (node.get("credentials") or {}).items():
            if not isinstance(ref, dict) or set(ref) - {"id", "name"}:
                problems.append(f"{label}: credential '{cred_type}' may only hold id and name, never values")

    settings = wf.get("settings") or {}
    if not is_error_workflow and not str(settings.get("errorWorkflow") or "").strip():
        problems.append(f"{prefix}workflow has no settings.errorWorkflow")

    for src, outputs in (wf.get("connections") or {}).items():
        if src not in names:
            problems.append(f"{prefix}connection from unknown node '{src}'")
        for branches in outputs.values():
            for branch in branches or []:
                for edge in branch or []:
                    if edge.get("node") not in names:
                        problems.append(f"{prefix}connection from '{src}' to unknown node '{edge.get('node')}'")

    rest = {k: v for k, v in wf.items() if k not in ("nodes",)}
    problems += _secret_problems(f"{prefix}workflow", rest)
    return problems


def validate_dir(folder: Path) -> list[str]:
    problems: list[str] = []
    workflows: dict[str, dict[str, Any]] = {}
    for path in sorted(folder.glob("**/*.json")):
        try:
            workflows[path.name] = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            problems.append(f"{path.name}: not valid JSON ({exc})")
    error_ids = {str(wf.get("id")) for wf in workflows.values() if isinstance(wf, dict)
                 and any(isinstance(n, dict) and n.get("type") == ERROR_TRIGGER for n in wf.get("nodes") or [])}
    for name, wf in workflows.items():
        found = validate_workflow(wf, name)
        problems += found
        if not isinstance(wf, dict) or not isinstance(wf.get("nodes", []), list):
            continue
        ref = str((wf.get("settings") or {}).get("errorWorkflow") or "").strip()
        if ref and ref not in error_ids:
            problems.append(f"{name}: settings.errorWorkflow '{ref}' is not an error workflow in {folder.name}/")
    return problems


def main(argv: list[str]) -> int:
    folder = Path(argv[1]) if len(argv) > 1 else DEFAULT_DIR
    if not folder.exists():
        print(f"{folder}: no workflow folder, nothing to check")
        return 0
    problems = validate_dir(folder)
    for p in problems:
        print(p)
    count = len(list(folder.glob("**/*.json")))
    print(f"validate_n8n: {count} workflow file(s), {len(problems)} problem(s)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
