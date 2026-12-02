"""FastAPI app (port 8004): channel webhooks, mailbox poll, dashboard reads, review / draft / dead-letter actions."""

from __future__ import annotations

import json
import statistics
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel

from .channels import FolderMailbox, parse_eml, parse_form, parse_webhook, sign_payload, verify_signature
from .config import Settings, load_settings
from .dataset import form_payload, load_messages, whatsapp_payload
from .drafts import ApprovalError, approve, mint_token, reject
from .runtime import Runtime, build_runtime, ingest

MAX_BODY_BYTES = 256 * 1024


class ResolveBody(BaseModel):
    action: str
    fields: dict[str, Any] | None = None


class ApproveBody(BaseModel):
    token: str


class DemoLoadBody(BaseModel):
    split: str = "dev"
    limit: int | None = None


class OutageBody(BaseModel):
    on: bool


def _rows(rows: list[dict[str, Any]], *json_cols: str) -> list[dict[str, Any]]:
    for r in rows:
        for c in json_cols:
            if isinstance(r.get(c), str) and r[c]:
                try:
                    r[c] = json.loads(r[c])
                except ValueError:
                    pass
    return rows


def _pct(values: list[int], q: float) -> int | None:
    if not values:
        return None
    s = sorted(values)
    return s[min(len(s) - 1, int(q * (len(s) - 1)))]


def create_app(settings: Settings | None = None, runtime: Runtime | None = None) -> FastAPI:
    settings = settings or load_settings()
    rt = runtime or build_runtime(settings)
    app = FastAPI(title="Inbound Lead & Inbox Automation Agent", version="0.1.0")
    app.state.rt = rt

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        host = request.headers.get("host", "")
        if host not in settings.host_allowlist and host != "testserver":
            return JSONResponse({"detail": "invalid host header"}, status_code=400)
        if request.method == "POST":
            if int(request.headers.get("content-length") or 0) > MAX_BODY_BYTES:
                return JSONResponse({"detail": "body too large"}, status_code=413)
            ctype = request.headers.get("content-type", "")
            if not ctype.startswith("application/json"):
                return JSONResponse({"detail": "content-type must be application/json"}, status_code=415)
        response: Response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "no-store"
        return response

    def actor(request: Request) -> str:
        return (request.headers.get("x-reviewer") or "reviewer (demo)")[:60]

    # ------------------------------------------------------------------------------------------ health
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "mode": settings.mode, "model": settings.model if settings.mode == "claude-cli" else None}

    # ----------------------------------------------------------------------------------------- channels
    @app.post("/api/webhooks/form")
    def webhook_form(payload: dict[str, Any]) -> dict[str, Any]:
        return ingest(rt, parse_form(payload))

    @app.get("/api/webhooks/whatsapp")
    def whatsapp_verify(mode: str = Query("", alias="hub.mode"), token: str = Query("", alias="hub.verify_token"),
                        challenge: str = Query("", alias="hub.challenge")) -> PlainTextResponse:
        if mode == "subscribe" and token == settings.whatsapp_verify_token:
            return PlainTextResponse(challenge[:100])
        raise HTTPException(403, "verification failed")

    @app.post("/api/webhooks/whatsapp")
    async def whatsapp_webhook(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if not verify_signature(raw, request.headers.get("x-hub-signature-256"), settings.whatsapp_app_secret):
            rt.store.audit("whatsapp_signature_rejected", {"bytes": len(raw)})
            rt.alerts.raise_alert("warning", "signature_rejected", "WhatsApp webhook with an invalid signature "
                                                                   "was rejected")
            raise HTTPException(401, "invalid signature")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise HTTPException(400, "invalid JSON") from exc
        return {"results": [ingest(rt, m) for m in parse_webhook(payload)]}

    @app.post("/api/mailbox/poll")
    def mailbox_poll() -> dict[str, Any]:
        return {"results": _poll(rt, {})}

    # ---------------------------------------------------------------------------------------------- demo
    @app.post("/api/demo/load")
    def demo_load(body: DemoLoadBody) -> dict[str, Any]:
        """Feeds the dataset split through the REAL channel paths: form webhook, mailbox folder + poll, signed
        WhatsApp webhook (signature verified). Message keys = dataset ids, so recorded model answers replay."""
        if body.split != "dev":
            raise HTTPException(400, "the demo loads the dev split (the held-out split is for evaluation only)")
        items = load_messages(settings.fixtures_dir, body.split)[: body.limit or None]
        results: list[dict[str, Any]] = []
        mailbox = FolderMailbox(settings.mailbox_dir)
        email_keys: dict[str, str] = {}
        for item in items:
            if item["channel"] == "form":
                msg = parse_form(form_payload(item))
                msg.received_at = item["received_at"]
                results.append(ingest(rt, msg, key=item["id"]))
            elif item["channel"] == "whatsapp":
                raw = json.dumps(whatsapp_payload(item)).encode()
                assert verify_signature(raw, sign_payload(raw, settings.whatsapp_app_secret),
                                        settings.whatsapp_app_secret)
                for m in parse_webhook(json.loads(raw)):
                    m.received_at = item["received_at"]
                    results.append(ingest(rt, m, key=item["id"]))
            else:
                mailbox.deliver(item["id"], item["email"]["raw"])
                email_keys[parse_eml(item["email"]["raw"]).external_id] = item["id"]
        results += _poll(rt, email_keys)
        return {"loaded": len(items), "results": results}

    @app.post("/api/demo/crm-outage")
    def demo_outage(body: OutageBody) -> dict[str, Any]:
        rt.hubspot.outage = body.on
        rt.store.audit("demo_crm_outage_toggled", {"on": body.on})
        return {"hubspot_outage": body.on}

    # ------------------------------------------------------------------------------------------ reads
    @app.get("/api/overview")
    def overview() -> dict[str, Any]:
        q = rt.store.query
        runs = q("SELECT latency_ms, est_cost_usd, extraction_source, outcome FROM runs")
        lat = [int(r["latency_ms"] or 0) for r in runs]
        leads = [r for r in runs if r["outcome"] not in ("junk",)]
        total = sum(float(r["est_cost_usd"] or 0) for r in runs)
        sources: dict[str, int] = {}
        for r in runs:
            src = str(r["extraction_source"] or "")
            k = "rules" if src == "rules" else src.split(":")[0]
            sources[k] = sources.get(k, 0) + 1
        tiers = {r["tier"]: r["n"] for r in q("SELECT tier, COUNT(*) AS n FROM leads WHERE tier IS NOT NULL "
                                              "GROUP BY tier")}
        outcomes = {r["outcome"]: r["n"] for r in q("SELECT outcome, COUNT(*) AS n FROM runs GROUP BY outcome")}
        one = rt.store.one
        return {
            "mode": settings.mode,
            "messages": (one("SELECT COUNT(*) AS n FROM messages") or {"n": 0})["n"],
            "outcomes": outcomes, "tiers": tiers,
            "review_open": (one("SELECT COUNT(*) AS n FROM review_queue WHERE status='open'") or {"n": 0})["n"],
            "dead_letters_open": (one("SELECT COUNT(*) AS n FROM dead_letters WHERE status='open'") or {"n": 0})["n"],
            "drafts_pending": (one("SELECT COUNT(*) AS n FROM drafts WHERE status='pending_approval'")
                               or {"n": 0})["n"],
            "alerts": (one("SELECT COUNT(*) AS n FROM alerts") or {"n": 0})["n"],
            "latency_ms": {"p50": int(statistics.median(lat)) if lat else None, "p95": _pct(lat, 0.95)},
            "est_cost_usd": {"total": round(total, 6),
                             "per_lead": round(total / len(leads), 6) if leads else None,
                             "note": "ESTIMATE: tokens x list price; mock answers use chars/4 token estimates"},
            "extraction_sources": sources,
            "hubspot_outage": rt.hubspot.outage,
        }

    @app.get("/api/runs")
    def runs(limit: int = 100) -> list[dict[str, Any]]:
        return _rows(rt.store.query("SELECT * FROM runs ORDER BY rowid DESC LIMIT ?", (min(limit, 500),)),
                     "stages", "usage")

    @app.get("/api/leads")
    def leads(limit: int = 200) -> list[dict[str, Any]]:
        rows = rt.store.query("SELECT l.*, m.channel, m.received_at FROM leads l "
                              "JOIN messages m ON m.id = l.message_id "
                              "ORDER BY l.rowid DESC LIMIT ?", (min(limit, 500),))
        return _rows(rows, "fields", "reasons", "issues")

    @app.get("/api/leads/{lead_id}")
    def lead(lead_id: str) -> dict[str, Any]:
        row = rt.store.one("SELECT * FROM leads WHERE id = ?", (lead_id,))
        if row is None:
            raise HTTPException(404, "lead not found")
        msg = rt.store.one("SELECT id, channel, received_at, text, meta, status, purged FROM messages WHERE id = ?",
                           (row["message_id"],))
        run = rt.store.one("SELECT * FROM runs WHERE id = ?", (row["run_id"],))
        drafts = rt.store.query("SELECT * FROM drafts WHERE lead_id = ?", (lead_id,))
        audit = rt.store.query("SELECT * FROM audit WHERE run_id = ? ORDER BY seq", (row["run_id"],))
        return {"lead": _rows([row], "fields", "reasons", "issues")[0],
                "message": _rows([msg], "meta")[0] if msg else None,
                "run": _rows([run], "stages", "usage")[0] if run else None, "drafts": drafts,
                "audit": _rows(audit, "details")}

    @app.get("/api/review")
    def review(status: str = "open") -> list[dict[str, Any]]:
        rows = rt.store.query("SELECT r.*, l.fields, l.tier, l.intent, l.language, l.issues, m.channel, m.text "
                              "FROM review_queue r JOIN leads l ON l.id = r.lead_id "
                              "JOIN messages m ON m.id = r.message_id "
                              "WHERE r.status = ? ORDER BY r.rowid", (status,))
        return _rows(rows, "reasons", "fields", "issues")

    @app.post("/api/review/{review_id}/resolve")
    def resolve(review_id: str, body: ResolveBody, request: Request) -> dict[str, Any]:
        try:
            return rt.pipeline.resolve_review(review_id, body.action, actor(request), body.fields)
        except KeyError as exc:
            raise HTTPException(404, "review item not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/drafts")
    def drafts(status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT d.*, l.tier, l.fields FROM drafts d JOIN leads l ON l.id = d.lead_id"
        rows = rt.store.query(sql + (" WHERE d.status = ? ORDER BY d.rowid" if status else " ORDER BY d.rowid"),
                              (status,) if status else ())
        return _rows(rows, "fields")

    @app.post("/api/drafts/{draft_id}/approval-token")
    def draft_token(draft_id: str, request: Request) -> dict[str, Any]:
        """Issued only for a human click in the UI (header X-Human-Click: 1, sent by the approve button)."""
        if request.headers.get("x-human-click") != "1":
            raise HTTPException(403, "approval tokens are issued only for a click in the review UI")
        try:
            return {"token": mint_token(rt.store, draft_id, actor(request)), "ttl_minutes": 15}
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/drafts/{draft_id}/approve")
    def draft_approve(draft_id: str, body: ApproveBody, request: Request) -> dict[str, Any]:
        try:
            path = approve(rt.store, settings.outbox_dir, draft_id, body.token, actor(request))
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"approved": True, "outbox_file": path.name, "sent": False}

    @app.post("/api/drafts/{draft_id}/reject")
    def draft_reject(draft_id: str, request: Request) -> dict[str, Any]:
        try:
            reject(rt.store, draft_id, actor(request))
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"rejected": True}

    @app.get("/api/dead-letters")
    def dead_letters() -> list[dict[str, Any]]:
        return _rows(rt.store.query("SELECT * FROM dead_letters ORDER BY rowid DESC"), "payload")

    @app.post("/api/dead-letters/{dl_id}/replay")
    def dl_replay(dl_id: str, request: Request) -> dict[str, Any]:
        try:
            res = rt.writer.replay(dl_id, actor(request))
        except KeyError as exc:
            raise HTTPException(404, "dead letter not found") from exc
        return {"ok": res.ok, "target": res.target, "attempts": res.attempts, "error": res.error}

    @app.get("/api/alerts")
    def alerts() -> list[dict[str, Any]]:
        return rt.store.query("SELECT * FROM alerts ORDER BY rowid DESC LIMIT 200")

    @app.get("/api/audit")
    def audit(limit: int = 200) -> list[dict[str, Any]]:
        return _rows(rt.store.query("SELECT * FROM audit ORDER BY seq DESC LIMIT ?", (min(limit, 1000),)), "details")

    return app


def _poll(rt: Runtime, keys: dict[str, str]) -> list[dict[str, Any]]:
    seen = {r["external_id"] for r in rt.store.query("SELECT external_id FROM messages WHERE channel = 'email'")}
    unseen = FolderMailbox(rt.settings.mailbox_dir).fetch_unseen(seen)
    return [ingest(rt, m, key=keys.get(m.external_id)) for m in unseen]
