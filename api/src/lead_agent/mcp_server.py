"""MCP server "lead-desk": read-only tools over leads, the review queue, dead letters and metrics, plus ONE write
tool, `approve_draft`, which only works with a single-use approval token that a person obtained by clicking
"Approve" in the review UI. An MCP client (which may be an LLM) cannot mint tokens, so it cannot approve on its own.

Contact details are masked in every tool result: MCP clients may be LLMs, and they do not need raw personal data to
summarise a queue.

stdio entrypoint: `python -m lead_agent.mcp_server` (shares the API's SQLite file via LEAD_AGENT_DATA_DIR)."""

from __future__ import annotations

import json
import re
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from .drafts import ApprovalError, approve
from .followup import FollowupPlan, load_plan
from .store import Store

READ_TOOLS = ("list_leads", "get_lead", "list_review_queue", "list_dead_letters", "get_metrics", "list_drafts")
WRITE_TOOLS = ("approve_draft",)
_RO = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
_GATED = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


def mask_email(v: str | None) -> str | None:
    if not v or "@" not in v:
        return None
    local, _, domain = v.partition("@")
    return f"{local[:1]}***@{domain}"


def mask_phone(v: str | None) -> str | None:
    return f"{v[:3]}******{v[-2:]}" if v and len(v) > 6 else None


def _mask_fields(raw: str | None) -> dict[str, Any]:
    f = json.loads(raw or "{}")
    f["email"] = mask_email(f.get("email"))
    f["phone"] = mask_phone(f.get("phone"))
    return f


class LeadTools:
    """Plain-Python implementations (unit-tested directly and wrapped by the MCP server)."""

    def __init__(self, store: Store, outbox_dir: Any, approval_secret: str, plan: FollowupPlan | None = None
                 ) -> None:
        self.store = store
        self.plan = plan
        self.outbox_dir = outbox_dir
        self.approval_secret = approval_secret

    def list_leads(self, tier: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 200))
        sql = "SELECT id, message_id, tier, intent, crm_status, fields, created_at FROM leads"
        rows = self.store.query(sql + (" WHERE tier = ?" if tier else "") + " ORDER BY rowid DESC LIMIT ?",
                                ((tier, limit) if tier else (limit,)))
        return [{**r, "fields": _mask_fields(r["fields"])} for r in rows]

    def get_lead(self, lead_id: str) -> dict[str, Any]:
        r = self.store.one("SELECT id, message_id, tier, reasons, intent, language, crm_status, fields, issues "
                           "FROM leads WHERE id = ?", (lead_id,))
        if r is None:
            return {"error": "lead not found"}
        return {**r, "fields": _mask_fields(r["fields"]), "reasons": json.loads(r["reasons"] or "[]"),
                "issues": json.loads(r["issues"] or "[]")}

    def list_review_queue(self) -> list[dict[str, Any]]:
        rows = self.store.query("SELECT r.id, r.lead_id, r.reasons, r.created_at, l.tier FROM review_queue r "
                                "JOIN leads l ON l.id = r.lead_id WHERE r.status = 'open' ORDER BY r.rowid")
        return [{**r, "reasons": json.loads(r["reasons"])} for r in rows]

    def list_dead_letters(self) -> list[dict[str, Any]]:
        return self.store.query("SELECT id, lead_id, target, error, attempts, status, created_at FROM dead_letters "
                                "WHERE status = 'open' ORDER BY rowid")

    def list_drafts(self) -> list[dict[str, Any]]:
        rows = self.store.query("SELECT id, lead_id, language, subject, body, status FROM drafts "
                                "WHERE status = 'pending_approval' ORDER BY rowid")
        for r in rows:
            r["body"] = re.sub(r"[\w.+-]+@[\w.-]+", "[email]", r["body"])
        return rows

    def get_metrics(self) -> dict[str, Any]:
        def n(sql: str) -> int:
            row = self.store.one(sql)
            return int(row["n"]) if row else 0

        return {
            "messages": n("SELECT COUNT(*) AS n FROM messages"),
            "hot": n("SELECT COUNT(*) AS n FROM leads WHERE tier = 'hot'"),
            "warm": n("SELECT COUNT(*) AS n FROM leads WHERE tier = 'warm'"),
            "cold": n("SELECT COUNT(*) AS n FROM leads WHERE tier = 'cold'"),
            "review_open": n("SELECT COUNT(*) AS n FROM review_queue WHERE status = 'open'"),
            "dead_letters_open": n("SELECT COUNT(*) AS n FROM dead_letters WHERE status = 'open'"),
            "drafts_pending": n("SELECT COUNT(*) AS n FROM drafts WHERE status = 'pending_approval'"),
        }

    def approve_draft(self, draft_id: str, approval_token: str) -> dict[str, Any]:
        try:
            path, queued = approve(self.store, self.approval_secret, self.outbox_dir, draft_id, approval_token,
                                   actor="mcp (token issued to a reviewer)", plan=self.plan)
        except ApprovalError as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "outbox_file": path.name, "sent": False, "queued_mails": queued}


def build_server(tools: LeadTools) -> MCPServer:
    server: MCPServer = MCPServer("lead-desk")

    @server.tool(annotations=_RO)
    def list_leads(tier: str | None = None, limit: int = 50) -> dict[str, Any]:
        """List recent leads (contact details masked). Optional tier filter: hot, warm or cold."""
        return {"leads": tools.list_leads(tier, limit)}

    @server.tool(annotations=_RO)
    def get_lead(lead_id: str) -> dict[str, Any]:
        """One lead with its qualification reasons and validation issues (contact details masked)."""
        return tools.get_lead(lead_id)

    @server.tool(annotations=_RO)
    def list_review_queue() -> dict[str, Any]:
        """Open human-review items and why each one needs a person."""
        return {"items": tools.list_review_queue()}

    @server.tool(annotations=_RO)
    def list_dead_letters() -> dict[str, Any]:
        """CRM writes that failed after all retries and wait for a replay."""
        return {"items": tools.list_dead_letters()}

    @server.tool(annotations=_RO)
    def list_drafts() -> dict[str, Any]:
        """First-reply drafts waiting for human approval (never sent automatically)."""
        return {"items": tools.list_drafts()}

    @server.tool(annotations=_RO)
    def get_metrics() -> dict[str, Any]:
        """Counts: messages, hot/warm/cold leads, open review items, open dead letters, pending drafts."""
        return tools.get_metrics()

    @server.tool(annotations=_GATED)
    def approve_draft(draft_id: str, approval_token: str) -> dict[str, Any]:
        """Approve a pending draft: queues it and its follow-ups for the mailer (mock outbox unless Gmail is on).
        Requires the single-use token a person got by clicking Approve in the review UI; without it the call is
        refused."""
        return tools.approve_draft(draft_id, approval_token)

    return server


def main() -> None:
    from .config import load_settings

    settings = load_settings()
    tools = LeadTools(Store(settings.db_path), settings.outbox_dir, settings.approval_secret,
                      load_plan(settings.client_file()))
    build_server(tools).run("stdio")


if __name__ == "__main__":
    main()
