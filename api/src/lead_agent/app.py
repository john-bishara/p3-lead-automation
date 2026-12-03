"""FastAPI app (port 8004): channel webhooks, mailbox poll, dashboard reads, review / draft / dead-letter actions."""

from __future__ import annotations

import hmac
import json
import re
import statistics
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response
from pydantic import BaseModel, Field, model_validator

from .auth import DUMMY_HASH, LoginThrottle, Principal, issue_session, read_session, verify_password
from .channels import FolderMailbox, parse_eml, parse_form, parse_webhook, sign_payload, verify_signature
from .config import Settings, load_settings
from .dataset import form_payload, load_messages, whatsapp_payload
from .drafts import TOKEN_TTL_MIN, ApprovalError, approve, mint_token, reject
from .followup import load_plan, plan_rows, requeue, stop_for_lead
from .pipeline import RunResult
from .reliability import Pseudonymizer
from .runtime import (
    Runtime,
    build_runtime,
    ingest,
    receive,
    replay_pipeline_dead_letter,
    resolve_review,
    run_pipeline,
)
from .store import new_id, now_iso
from .worker import Worker

MAX_BODY_BYTES = 256 * 1024

# Who may call what. Everything under /api that is not listed needs a signed-in person (reviewer or admin).
PUBLIC = {("GET", "/api/health"), ("POST", "/api/webhooks/form"), ("GET", "/api/webhooks/whatsapp"),
          ("POST", "/api/webhooks/whatsapp"), ("POST", "/api/login")}  # (logout needs the session it ends)
SERVICE_ONLY = {("POST", "/api/score"), ("POST", "/api/dead-letters/n8n")}  # n8n, with the reviewer key
PERSON_OR_SERVICE = re.compile(r"^/api/drafts/[A-Za-z0-9_-]{1,80}/(approval-token|approve)$")  # n8n's approval path
ADMIN_ONLY = {("POST", "/api/demo/load"), ("POST", "/api/demo/crm-outage")}
SERVICE = Principal("n8n", "service")


class LoginBody(BaseModel):
    username: str = Field(min_length=1, max_length=60)
    password: str = Field(min_length=1, max_length=200)


class ResolveBody(BaseModel):
    action: str
    fields: dict[str, Any] | None = None


class ApproveBody(BaseModel):
    token: str


class TokenBody(BaseModel):
    ttl_minutes: int = TOKEN_TTL_MIN


class ScoreBody(BaseModel):
    """What n8n sends: a web-form submission, or a raw RFC 822 email from the IMAP trigger."""

    channel: Literal["form", "email"]
    form: dict[str, Any] | None = None
    raw_email: str | None = Field(default=None, max_length=200_000)
    replay: bool = False  # a dead letter re-sent by the error-workflow replay: return the original result
    # n8n's execution id: a retry of the same execution (lost response) gets the original result, not "duplicate"
    request_id: str | None = Field(default=None, max_length=100)

    @model_validator(mode="after")
    def _one_input(self) -> ScoreBody:
        if self.channel == "form" and not self.form:
            raise ValueError("channel 'form' needs 'form'")
        if self.channel == "email" and not self.raw_email:
            raise ValueError("channel 'email' needs 'raw_email'")
        return self


class N8nDeadLetter(BaseModel):
    workflow: str = Field(max_length=200)
    execution_id: str = Field(max_length=100)
    node: str = Field(max_length=200)
    error: str = Field(max_length=2000)
    lead_id: str | None = Field(default=None, max_length=100)
    payload: dict[str, Any] | None = None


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
    followup_plan = load_plan(settings.client_file())  # checked at start-up: a bad plan stops the API
    # no /docs, /redoc or /openapi.json: the route list is not published (the code is the documentation)
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # background mode: workers run the queued jobs. Inline mode: one worker still takes over jobs whose
        # request died mid-run (their lease ran out), so a stored message is never left unprocessed.
        worker = Worker(rt, threads=settings.worker_threads if settings.worker_mode == "background" else 1,
                        idle_s=0.5 if settings.worker_mode == "background" else 30)
        worker.start()
        try:
            yield
        finally:
            worker.stop()

    app = FastAPI(title="Inbound Lead & Inbox Automation Agent", version="0.1.0",
                  docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.rt = rt
    users = settings.users()
    throttle = LoginThrottle()
    pseudo = Pseudonymizer(settings.pseudonym_salt)

    def principal_of(request: Request) -> Principal | None:
        sent = request.headers.get("authorization", "")
        if sent.startswith("Session "):
            return read_session(settings.approval_secret, sent.removeprefix("Session "), users)
        service = f"Bearer {settings.reviewer_key}".encode()
        if sent.startswith("Bearer ") and hmac.compare_digest(sent.encode(), service):
            return SERVICE
        return None

    def refusal(request: Request, who: Principal | None) -> JSONResponse | None:
        key = (request.method, request.url.path)
        if key in PUBLIC or not request.url.path.startswith("/api/"):
            return None
        if who is None:  # not audited: anyone can send these, and one row each would let them flood the trail
            return JSONResponse({"detail": "sign in first"}, status_code=401)
        if key in SERVICE_ONLY:
            return None if not who.is_person else JSONResponse({"detail": "service key required"}, status_code=401)
        if PERSON_OR_SERVICE.match(request.url.path):
            return None
        why = ("this endpoint is for signed-in people" if not who.is_person
               else "admin only" if key in ADMIN_ONLY and who.role != "admin" else None)
        if why is None:
            return None
        # a known caller trying something outside its role is worth a row
        rt.store.audit("forbidden_request_refused", {"path": request.url.path[:100], "role": who.role}, actor=who.name)
        return JSONResponse({"detail": why}, status_code=403)

    @app.middleware("http")
    async def guard(request: Request, call_next: Any) -> Response:
        host = request.headers.get("host", "")
        if host not in settings.host_allowlist and host != "testserver":
            return JSONResponse({"detail": "invalid host header"}, status_code=400)
        who = principal_of(request)
        refused = refusal(request, who)
        if refused is not None:
            return refused
        request.state.principal = who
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
        """The signed-in user (from the session token, never from a header the caller sets), or "n8n"."""
        who: Principal | None = getattr(request.state, "principal", None)
        return who.name if who else "anonymous"

    def require_reviewer(request: Request) -> None:
        """The reviewer key guards approval tokens and the n8n endpoints. The UI's server-side proxy adds it (never
        the browser); n8n sends it from a Header Auth credential."""
        sent = request.headers.get("authorization", "")
        if not hmac.compare_digest(sent.encode(), f"Bearer {settings.reviewer_key}".encode()):
            rt.store.audit("reviewer_key_refused", {"path": request.url.path[:100]})
            raise HTTPException(401, "reviewer key required")

    # ------------------------------------------------------------------------------------------- login
    @app.post("/api/login")
    def login(body: LoginBody) -> JSONResponse:
        who = pseudo(body.username) or "?"  # the audit row never holds a typed name (it may be a mistyped password)
        if not throttle.acquire():
            rt.store.audit("login_throttled", {"username": who, "reason": "too many sign-ins at once"})
            return JSONResponse({"detail": "too many sign-ins at once, try again"}, status_code=429,
                                headers={"Retry-After": "1"})
        try:
            wait = throttle.begin(body.username)  # checks the lock and reserves the name in one step
            if wait:
                rt.store.audit("login_throttled", {"username": who, "retry_after_s": wait})
                return JSONResponse({"detail": "too many failed sign-ins, try again later"}, status_code=429,
                                    headers={"Retry-After": str(wait)})
            ok = False
            try:
                user = users.get(body.username)
                ok = verify_password(body.password, user.password_hash if user else DUMMY_HASH) and user is not None
            finally:
                throttle.end(body.username, ok)
        finally:
            throttle.release()
        if not ok or user is None:
            rt.store.audit("login_failed", {"username": who})
            return JSONResponse({"detail": "wrong user name or password"}, status_code=401)
        token, exp = issue_session(settings.approval_secret, user)
        rt.store.audit("login", {"role": user.role}, actor=user.name)
        return JSONResponse({"token": token, "user": user.name, "role": user.role,
                             "expires_at": datetime.fromtimestamp(exp, UTC).isoformat(timespec="seconds")})

    @app.post("/api/logout")
    def logout(request: Request) -> dict[str, Any]:
        """The session token is stateless and simply expires; this records that the person signed out."""
        rt.store.audit("logout", {}, actor=actor(request))
        return {"ok": True}

    @app.get("/api/me")
    def me(request: Request) -> dict[str, Any]:
        who: Principal = request.state.principal
        return {"user": who.name, "role": who.role}

    # ------------------------------------------------------------------------------------------ health
    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "mode": settings.mode, "model": settings.model if settings.mode == "claude-cli" else None}

    # ----------------------------------------------------------------------------------------- channels
    @app.post("/api/webhooks/form")
    def webhook_form(payload: dict[str, Any]) -> dict[str, Any]:
        return receive(rt, parse_form(payload))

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
        return {"results": [receive(rt, m) for m in parse_webhook(payload)]}

    @app.post("/api/score")
    def score(body: ScoreBody, request: Request) -> dict[str, Any]:
        """n8n path: normalise, extract, dedupe, qualify, route and (hot) draft a reply. No CRM write here: the
        n8n workflow writes HubSpot and the sheet itself, so a lead is never written twice."""
        require_reviewer(request)
        msg = parse_form(body.form or {}) if body.channel == "form" else parse_eml(body.raw_email or "")
        req_key = f"n8n-score:{body.request_id}" if body.request_id else None
        seen = rt.store.one("SELECT result FROM idempotency WHERE key = ?", (req_key,)) if req_key else None
        if seen:  # the same n8n item retried (lost response): answer again, never score twice
            res = RunResult(message_id=seen["result"], status="duplicate")
        else:
            res = run_pipeline(rt, msg, actor="n8n", crm_writes=False)
        if res.status == "failed":
            raise HTTPException(500, f"scoring failed for message {res.message_id}; it is in the dead-letter list")
        lead = rt.store.one("SELECT * FROM leads WHERE message_id = ?", (res.message_id,))
        if lead is None:  # cannot happen after a successful run; fail loudly rather than guess
            raise HTTPException(500, "lead not found after scoring")
        view = _lead_view(rt, lead)
        duplicate = res.status == "duplicate"
        if req_key and not seen and not duplicate:
            rt.store.insert("idempotency", {"key": req_key, "target": "n8n-score", "result": res.message_id,
                                            "created_at": now_iso()})
        same_request = seen is not None
        if duplicate and not body.replay and not same_request:
            view["route"] = "duplicate"
        return {**view, "message_id": res.message_id, "duplicate": duplicate, "crm_written_by": "n8n",
                "est_cost_usd": round(res.est_cost_usd, 6)}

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
        if rt.hubspot is None:
            raise HTTPException(409, "outage simulation exists only for the mock CRM (LEAD_AGENT_HUBSPOT=mock)")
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
            "hubspot_outage": rt.hubspot.outage if rt.hubspot else False,
            "crm": {"hubspot": settings.hubspot_backend, "sheets": settings.sheets_backend},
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
        return _rows(rows, "fields", "reasons", "issues", "fit_reasons")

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
        return {"lead": _rows([row], "fields", "reasons", "issues", "fit_reasons")[0],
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
            return resolve_review(rt, review_id, body.action, actor(request), body.fields)
        except KeyError as exc:
            raise HTTPException(404, "review item not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/drafts")
    def drafts(status: str | None = None) -> list[dict[str, Any]]:
        sql = "SELECT d.*, l.tier, l.fields FROM drafts d JOIN leads l ON l.id = d.lead_id"
        rows = rt.store.query(sql + (" WHERE d.status = ? ORDER BY d.rowid" if status else " ORDER BY d.rowid"),
                              (status,) if status else ())
        out = _rows(rows, "fields")
        for d in out:  # what approving would send: the reply plus these follow-up texts, shown before the click
            if d["status"] == "pending_approval":
                lead = {"id": d["lead_id"], "fields": json.dumps(d["fields"])}
                d["followup_preview"] = [{"step": r["step"], "due_at": r["due_at"], "subject": r["subject"],
                                          "body": r["body"]} for r in plan_rows(followup_plan, d, lead)[1:]]
        return out

    @app.post("/api/drafts/{draft_id}/approval-token")
    def draft_token(draft_id: str, request: Request, body: TokenBody | None = None) -> dict[str, Any]:
        ttl = max(1, min((body or TokenBody()).ttl_minutes, 1440))
        try:
            token = mint_token(rt.store, settings.approval_secret, draft_id, actor(request), ttl_minutes=ttl)
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        exp = int(token.split(".")[2])
        return {"token": token, "ttl_minutes": ttl,
                "expires_at": datetime.fromtimestamp(exp, UTC).isoformat(timespec="seconds")}

    @app.post("/api/drafts/{draft_id}/approve")
    def draft_approve(draft_id: str, body: ApproveBody, request: Request) -> dict[str, Any]:
        try:
            who = actor(request)
            path, queued = approve(rt.store, settings.approval_secret, settings.outbox_dir, draft_id, body.token,
                                   "approval link (via n8n)" if who == SERVICE.name else who, plan=followup_plan)
        except ApprovalError as exc:
            raise HTTPException(409, str(exc)) from exc
        # The reply (step 0) and follow-ups go out through the worker's mailer: mock outbox unless Gmail is on.
        return {"approved": True, "outbox_file": path.name, "sent": False, "queued_mails": queued,
                "mail_transport": "gmail" if settings.gmail_send else "outbox (mock, not sent)"}

    @app.get("/api/leads/{lead_id}/followups")
    def lead_followups(lead_id: str) -> list[dict[str, Any]]:
        return rt.store.query("SELECT id, step, subject, due_at, status, stop_reason, transport, sent_at "
                              "FROM followups WHERE lead_id = ? ORDER BY step", (lead_id,))

    @app.post("/api/followups/{followup_id}/requeue")
    def followup_requeue(followup_id: str, request: Request) -> dict[str, Any]:
        if not requeue(rt.store, followup_id, actor(request)):
            raise HTTPException(409, "only a failed or unknown mail can be requeued")
        return {"requeued": True}

    @app.post("/api/leads/{lead_id}/followups/stop")
    def lead_followups_stop(lead_id: str, request: Request) -> dict[str, Any]:
        return {"stopped": stop_for_lead(rt.store, lead_id, actor(request))}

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

    @app.post("/api/dead-letters/n8n")
    def n8n_dead_letter(body: N8nDeadLetter, request: Request) -> dict[str, Any]:
        """Written by the n8n error workflow: the failed node, the error and the lead's input, so it can be
        replayed (re-sent to the n8n form webhook) from the dead-letter list."""
        require_reviewer(request)
        dl_id = new_id("dl")
        rt.store.insert("dead_letters", {
            "id": dl_id, "lead_id": body.lead_id, "message_id": None, "target": f"n8n: {body.node}",
            "error": body.error, "attempts": 1,
            "payload": body.payload or {"note": "no input captured", "execution_id": body.execution_id},
            "idem_key": f"n8n:{body.workflow}:{body.execution_id}", "status": "open",
            "created_at": now_iso(), "updated_at": now_iso()})
        rt.alerts.raise_alert("error", "n8n_failure", f"n8n workflow '{body.workflow}' failed at node '{body.node}' "
                                                      f"(execution {body.execution_id}, lead {body.lead_id or '?'})")
        rt.store.audit("n8n_dead_letter", {"dead_letter_id": dl_id, "node": body.node,
                                           "execution_id": body.execution_id}, actor="n8n")
        return {"id": dl_id}

    @app.post("/api/dead-letters/{dl_id}/replay")
    def dl_replay(dl_id: str, request: Request) -> dict[str, Any]:
        row = rt.store.one("SELECT target, payload, status FROM dead_letters WHERE id = ?", (dl_id,))
        if row and str(row["target"]).startswith("n8n:"):
            if row["status"] == "replayed":
                return {"ok": True, "target": "n8n", "attempts": 0, "error": "already replayed"}
            return _replay_n8n(rt, dl_id, json.loads(row["payload"]), actor(request))
        try:
            if row and row["target"] == "pipeline":
                run = replay_pipeline_dead_letter(rt, dl_id, actor(request))
                handoff_open = bool(run.handoff_dead_letter_id and rt.store.one(
                    "SELECT 1 FROM dead_letters WHERE id = ?", (run.handoff_dead_letter_id,)))
                error = ("scoring failed again; see the dead letter" if run.status == "failed" else
                         "scored, but n8n could not be reached: see the new n8n dead letter" if handoff_open else None)
                return {"ok": error is None, "target": "pipeline", "attempts": 1, "lead_id": run.lead_id,
                        "handed_to_n8n": bool(run.handoff_dead_letter_id) and not handoff_open, "error": error}
            res = rt.writer.replay(dl_id, actor(request))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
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


def _lead_view(rt: Runtime, lead: dict[str, Any]) -> dict[str, Any]:
    """What n8n needs to route a lead: route, tier, reasons, fields and the pending draft (if any)."""
    review = rt.store.one("SELECT reasons, status, resolution FROM review_queue WHERE lead_id = ?", (lead["id"],))
    draft = rt.store.one("SELECT id, subject, body, status, source FROM drafts WHERE lead_id = ? "
                         "ORDER BY rowid DESC LIMIT 1", (lead["id"],))
    if review and review["status"] == "open":
        route = "review"
    elif lead["intent"] == "spam" or (review and review["resolution"] != "accept"):
        route = "junk"
    else:
        route = "hot" if lead["tier"] == "hot" else "warm_or_cold"
    return {"lead_id": lead["id"], "route": route, "tier": lead["tier"], "intent": lead["intent"],
            "language": lead["language"], "tier_reasons": json.loads(lead["reasons"] or "[]"),
            "review_reasons": json.loads(review["reasons"]) if review else [],
            "fields": json.loads(lead["fields"] or "{}"), "draft": draft,
            "fit": {"score": lead.get("fit_score"), "band": lead.get("fit_band"),
                    "reasons": json.loads(lead.get("fit_reasons") or "[]")},
            "owner": lead.get("owner"), "territory": lead.get("territory")}


def _replay_n8n(rt: Runtime, dl_id: str, payload: dict[str, Any], who: str) -> dict[str, Any]:
    if "channel" not in payload:
        raise HTTPException(409, "this dead letter has no saved input to replay; re-run the execution in n8n")
    try:
        status = rt.n8n_replay.send(payload)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    except httpx.HTTPError as exc:
        return {"ok": False, "target": "n8n", "attempts": 1, "error": f"n8n unreachable ({type(exc).__name__})"}
    ok = status < 300
    rt.store.audit("dead_letter_replayed_to_n8n", {"dead_letter_id": dl_id, "http_status": status}, actor=who)
    if ok:
        rt.store.update("dead_letters", "id", dl_id, status="replayed", updated_at=now_iso())
    return {"ok": ok, "target": "n8n", "attempts": 1, "error": "" if ok else f"n8n answered HTTP {status}"}


def _poll(rt: Runtime, keys: dict[str, str]) -> list[dict[str, Any]]:
    seen = {r["external_id"] for r in rt.store.query("SELECT external_id FROM messages WHERE channel = 'email'")}
    unseen = FolderMailbox(rt.settings.mailbox_dir).fetch_unseen(seen)
    return [receive(rt, m, key=keys.get(m.external_id)) for m in unseen]
