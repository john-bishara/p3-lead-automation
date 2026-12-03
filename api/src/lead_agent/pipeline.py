"""Orchestrator (deterministic code; the model is one step inside it):

ingest (idempotency) -> normalise -> extract (model + validation, or rules) -> dedupe -> qualify -> route:
  junk (spam) | human review queue | CRM write (HubSpot + sheet, with retries / dead letters) -> hot lead: draft reply
Every step is timed and audited; personal data in the audit trail is pseudonymised."""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from .b2b import MockEnrichment, fit_score, route_owner
from .config import Settings
from .crm import CrmRecord, CrmWriter
from .dedupe import find_match, match_keys
from .drafts import make_draft, save_draft
from .extract_llm import model_extract
from .extract_rules import rules_extract
from .followup import stop_for_contact
from .llm import LLMClient
from .models import Extraction, InboundMessage, LeadFields
from .normalize import injection_hits, is_automated_sender
from .reliability import Alerts, Pseudonymizer, idempotency_key
from .scoring import qualify
from .store import Store, new_id, now_iso

SYSTEMS = ("agent", "rules")
_INVALID_MARKERS = ("no model answer", "not a JSON object", "schema validation failed")


@dataclass
class RunResult:
    message_id: str
    status: str  # duplicate | junk | review | crm_written | crm_failed
    run_id: str | None = None
    lead_id: str | None = None
    tier: str | None = None
    review_reasons: list[str] = field(default_factory=list)
    draft_id: str | None = None
    extraction: Extraction | None = None
    match_target: str | None = None
    est_cost_usd: float = 0.0
    handoff_dead_letter_id: str | None = None  # set when the lead still has to be handed to n8n (runtime sends it)
    rules_tier: str | None = None  # agent only: the tier the rules baseline gives the same message (a cross-check)
    draft_text: str = ""
    tier_reasons: list[str] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)  # all model calls of this run: extraction + reply draft

    def public(self) -> dict[str, Any]:
        return {"message_id": self.message_id, "status": self.status, "run_id": self.run_id, "lead_id": self.lead_id,
                "tier": self.tier, "review_reasons": self.review_reasons, "draft_id": self.draft_id,
                "contact_match": self.match_target, "est_cost_usd": round(self.est_cost_usd, 6)}


class Pipeline:
    def __init__(self, settings: Settings, store: Store, writer: CrmWriter, alerts: Alerts,
                 llm: LLMClient | None, system: str = "agent") -> None:
        if system not in SYSTEMS:
            raise ValueError(system)
        if system == "agent" and llm is None:
            raise ValueError("agent system needs an LLM client")
        self.settings = settings
        self.store = store
        self.writer = writer
        self.alerts = alerts
        self.llm = llm
        self.system = system
        self.rules = settings.scoring()
        self.client = settings.client_config()
        self.enrichment = MockEnrichment(self.client.enrichment_file)
        self.pseudo = Pseudonymizer(settings.pseudonym_salt)

    # ----------------------------------------------------------------------------------------- helpers
    def _candidates(self, fields: LeadFields) -> list[dict[str, Any]]:
        """CRM contacts, then only those earlier leads that share an email, phone or full name with this one (looked
        up through indexes). find_match only ever returns such a lead, so the result is the same as comparing with
        every earlier lead, without reading them all."""
        crm = self.store.query("SELECT id, name, company, email, phone FROM contacts WHERE origin = 'crm_seed' "
                               "ORDER BY id")
        keys = {k: v for k, v in match_keys(fields.model_dump()).items() if v}
        if not keys:
            return crm
        where = " OR ".join(f"{col} = ?" for col in keys)  # column names come from LEAD_MATCH_COLUMNS, not input
        earlier = []
        for row in self.store.query(f"SELECT message_id, fields FROM leads WHERE intent IS NOT 'spam' AND ({where}) "  # noqa: S608
                                    "ORDER BY created_at, rowid", tuple(keys.values())):
            f = json.loads(row["fields"] or "{}")
            earlier.append({"id": row["message_id"], "name": f.get("name"), "company": f.get("company"),
                            "email": f.get("email"), "phone": f.get("phone")})
        return crm + earlier

    def _review_reasons(self, ex: Extraction, msg: InboundMessage, rule_injection: bool,
                        ambiguous: bool) -> list[str]:
        reasons: list[str] = []
        invalid = any(m in i for i in ex.issues for m in _INVALID_MARKERS)
        if invalid:
            reasons.append("model output missing or invalid: " + "; ".join(ex.issues)[:200])
        if ex.injection_suspected or rule_injection:
            reasons.append("possible prompt injection")
        if invalid or ex.intent == "spam":
            return reasons
        if ex.language == "other":
            reasons.append("language not EN/DE")
        if ex.intent != "sales_inquiry":
            reasons.append(f"not a sales inquiry ({ex.intent})")
        if not (ex.fields.email or ex.fields.phone):
            reasons.append("no usable contact (email or phone)")
        dropped = [i for i in ex.issues if i.startswith(("email", "phone"))]
        if dropped:
            reasons.append("contact detail could not be verified")
        if ambiguous:
            reasons.append("ambiguous match with an existing contact (name only)")
        return reasons

    # -------------------------------------------------------------------------------------------- run
    def ingest(self, msg: InboundMessage, key: str | None = None, actor: str = "system",
               crm_writes: bool = True) -> RunResult:
        """crm_writes=False is the n8n path (POST /api/score): everything up to routing and the draft runs here,
        but the CRM writes are left to the n8n workflow, so a lead is never written twice."""
        idem = idempotency_key("ingest", msg.channel, msg.external_id)
        dup = self.store.one("SELECT id, status FROM messages WHERE idem_key = ?", (idem,))
        if dup and dup["status"] == "failed" and not self.store.one(
                "SELECT 1 FROM leads WHERE message_id = ?", (dup["id"],)):
            # an earlier attempt crashed before a lead existed: run it again instead of calling it a duplicate
            token = self._hold_job(dup["id"], crm_writes)
            run_id = new_id("run")
            self.store.audit("failed_message_retried", {"message_id": dup["id"]}, run_id, actor)
            open_dl = self.store.one("SELECT id FROM dead_letters WHERE message_id = ? AND target = 'pipeline' "
                                     "AND status = 'open' ORDER BY rowid DESC LIMIT 1", (dup["id"],))
            dl_id = open_dl["id"] if open_dl else None
            result = self._guarded_run(msg, dup["id"], idem, run_id, key or dup["id"], crm_writes, dead_letter_id=dl_id)
            self._close_job(dup["id"], token)
            if dl_id and result.status != "failed":  # the retry worked: its dead letter is done
                self.store.update("dead_letters", "id", dl_id, status="replayed", updated_at=now_iso())
            return result
        if dup:
            self.store.audit("duplicate_delivery_ignored", {"channel": msg.channel, "message_id": dup["id"]},
                             actor=actor)
            return RunResult(message_id=dup["id"], status="duplicate")
        message_id = self._store_with_job(msg, idem, key, actor, crm_writes, claimed=True)
        return self.process(message_id, msg, crm_writes, key or message_id, token=1)

    def accept(self, msg: InboundMessage, key: str | None = None, actor: str = "system",
               crm_writes: bool = True) -> RunResult:
        """Background mode: store the message and its job in one transaction and return at once; a worker runs the
        model call and the CRM writes later. A duplicate delivery is answered as one, as in ingest()."""
        idem = idempotency_key("ingest", msg.channel, msg.external_id)
        dup = self.store.one("SELECT id, status FROM messages WHERE idem_key = ?", (idem,))
        if dup and dup["status"] == "failed" and not self.store.one(
                "SELECT 1 FROM leads WHERE message_id = ?", (dup["id"],)):
            # as in ingest(): an earlier attempt failed before a lead existed, so the redelivery runs it again
            with self.store.tx() as c:
                c.execute("UPDATE messages SET status = 'queued' WHERE id = ?", (dup["id"],))
                c.execute("UPDATE jobs SET status = 'queued', attempts = 0, lease_until = NULL, updated_at = ? "
                          "WHERE message_id = ?", (now_iso(), dup["id"]))  # a fresh start, as in inline mode
            self.store.audit("failed_message_retried", {"message_id": dup["id"]}, actor=actor)
            return RunResult(message_id=dup["id"], status="queued")
        if dup:
            self.store.audit("duplicate_delivery_ignored", {"channel": msg.channel, "message_id": dup["id"]},
                             actor=actor)
            return RunResult(message_id=dup["id"], status="duplicate")
        return RunResult(message_id=self._store_with_job(msg, idem, key, actor, crm_writes, claimed=False),
                         status="queued")

    def _store_with_job(self, msg: InboundMessage, idem: str, key: str | None, actor: str, crm_writes: bool,
                        claimed: bool) -> str:
        """Transactional outbox: the message row and the job that will process it are written together, so a
        stored message always has a job, even if the process dies right after. claimed=True: this request runs
        the job itself now (inline mode); it holds a lease, and a worker takes over if the lease runs out."""
        message_id = key or new_id("msg")
        now = now_iso()
        self.store.insert_all([
            ("messages", {
                "id": message_id, "channel": msg.channel, "external_id": msg.external_id, "idem_key": idem,
                "received_at": msg.received_at, "created_at": now, "raw": msg.raw, "text": msg.text,
                "meta": {"subject": msg.subject, "sender_name": msg.sender_name, "sender_email": msg.sender_email,
                         "sender_phone": msg.sender_phone, "form_fields": msg.form_fields,
                         "crm_writer": "api" if crm_writes else "n8n"},
                "status": "processing" if claimed else "queued"}),
            ("jobs", {"id": new_id("job"), "message_id": message_id, "crm_writes": int(crm_writes),
                      "status": "running" if claimed else "queued", "attempts": 1 if claimed else 0,
                      "lease_until": lease_until() if claimed else None, "created_at": now, "updated_at": now}),
        ])
        self.store.audit("message_received", {"message_id": message_id, "channel": msg.channel,
                                              "sender": self.pseudo(msg.sender_email or msg.sender_phone)},
                         actor=actor)
        return message_id

    def process(self, message_id: str, msg: InboundMessage, crm_writes: bool, key: str, token: int) -> RunResult:
        """Run a stored message's job (model call, routing, CRM writes) for the caller holding it with `token`. The
        job is closed when the run ends (a failed run is a dead letter, so its job is still done: the dead letter is
        where it continues)."""
        idem = idempotency_key("ingest", msg.channel, msg.external_id)
        result = self._guarded_run(msg, message_id, idem, new_id("run"), key, crm_writes)
        self._close_job(message_id, token)
        return result

    def _hold_job(self, message_id: str, crm_writes: bool) -> int:
        """Take (or re-open) a message's job for this process with a fresh lease; the message is "processing" in
        the same transaction, so a crash leaves a job a worker will take over. Returns the fencing token."""
        now = now_iso()
        with self.store.tx() as c:
            c.execute("INSERT OR IGNORE INTO jobs (id, message_id, crm_writes, status, attempts, created_at, "
                      "updated_at) VALUES (?, ?, ?, 'running', 0, ?, ?)",
                      (new_id("job"), message_id, int(crm_writes), now, now))
            row = c.execute("UPDATE jobs SET status = 'running', attempts = attempts + 1, lease_until = ?, "
                            "error = NULL, updated_at = ? WHERE message_id = ? RETURNING attempts",
                            (lease_until(), now, message_id)).fetchone()
            c.execute("UPDATE messages SET status = 'processing' WHERE id = ?", (message_id,))
        return int(row[0])

    def _close_job(self, message_id: str, token: int) -> None:
        """Close the job only if this caller still holds it (its attempts count is the fencing token): a worker
        that took over after an expired lease keeps its job open."""
        with self.store.tx() as c:
            c.execute("UPDATE jobs SET status = 'done', lease_until = NULL, updated_at = ? "
                      "WHERE message_id = ? AND attempts = ? AND status = 'running'", (now_iso(), message_id, token))

    def stored_message(self, message_id: str) -> InboundMessage | None:
        """Rebuild a stored message (None if it is gone or the retention job blanked it)."""
        row = self.store.one("SELECT * FROM messages WHERE id = ?", (message_id,))
        if row is None or row["purged"]:
            return None
        meta = json.loads(row["meta"] or "{}")
        return InboundMessage(channel=row["channel"], external_id=row["external_id"], received_at=row["received_at"],
                              text=row["text"], raw=row["raw"] or "", subject=meta.get("subject"),
                              sender_name=meta.get("sender_name"), sender_email=meta.get("sender_email"),
                              sender_phone=meta.get("sender_phone"), form_fields=meta.get("form_fields") or {})

    def crm_writer_of(self, message_id: str) -> str | None:
        """Who writes this message's lead to the CRM: "api" or "n8n" (None for messages stored before this was kept)."""
        row = self.store.one("SELECT meta FROM messages WHERE id = ?", (message_id,))
        writer = json.loads(row["meta"] or "{}").get("crm_writer") if row else None
        return writer if writer in ("api", "n8n") else None

    def queue_n8n_handoff(self, message_id: str, lead_id: str, reason: str) -> str:
        """Write the hand-off to n8n as an open dead letter BEFORE it is sent, so a crash cannot lose it; the runtime
        sends it and removes it once n8n has it. The payload is the original input as a replay envelope."""
        row = self.store.one("SELECT channel, raw FROM messages WHERE id = ?", (message_id,))
        if row is None or not row["raw"]:
            raise ValueError("the original message was removed by the retention job; it cannot be sent to n8n")
        payload = ({"channel": "form", "form": json.loads(row["raw"]), "replay": True} if row["channel"] == "form"
                   else {"channel": "email", "raw_email": row["raw"], "replay": True})
        dl_id = new_id("dl")
        self.store.insert("dead_letters", {
            "id": dl_id, "lead_id": lead_id, "message_id": message_id, "target": f"n8n: {reason}",
            "error": "not yet handed to n8n", "attempts": 0, "payload": payload,
            "idem_key": f"n8n-handoff:{reason}:{lead_id}", "status": "open",
            "created_at": now_iso(), "updated_at": now_iso()})
        return dl_id

    def replay_failed(self, dead_letter_id: str, actor: str) -> RunResult:
        """Replay a pipeline dead letter: run the pipeline again on the stored message. A message that already has a
        lead (an earlier replay worked) is not scored twice. A lead that came in through n8n is queued for n8n."""
        dl = self.store.one("SELECT * FROM dead_letters WHERE id = ? AND target = 'pipeline'", (dead_letter_id,))
        if dl is None:
            raise KeyError(dead_letter_id)
        payload = json.loads(dl["payload"] or "{}")
        message_id = payload.get("message_id") or dl["message_id"]
        lead = self.store.one("SELECT id FROM leads WHERE message_id = ?", (message_id,))
        if dl["status"] == "replayed" or lead:
            self.store.update("dead_letters", "id", dead_letter_id, status="replayed", updated_at=now_iso())
            return RunResult(message_id=message_id, status="duplicate", lead_id=lead["id"] if lead else None)
        msg = self.stored_message(message_id)
        if msg is None:
            raise ValueError("the message was removed by the retention job; there is nothing left to replay")
        writer = self.crm_writer_of(message_id) or {True: "api", False: "n8n"}.get(payload.get("crm_writes"))
        if writer is None:
            raise ValueError("cannot tell whether n8n or the API writes this lead; re-send it through n8n instead")
        with self.store.tx() as c:  # claim it, so a double click cannot score the message twice
            claimed = c.execute("UPDATE dead_letters SET status = 'replaying', updated_at = ? "
                                "WHERE id = ? AND status = 'open'", (now_iso(), dead_letter_id)).rowcount
        if not claimed:
            raise ValueError("this dead letter is already being replayed")
        idem = self.store.one("SELECT idem_key FROM messages WHERE id = ?", (message_id,))
        run_id = new_id("run")
        self.store.audit("dead_letter_replay_requested", {"dead_letter_id": dead_letter_id,
                                                          "message_id": message_id}, run_id, actor)
        token = self._hold_job(message_id, writer == "api")
        result = self._guarded_run(msg, message_id, idem["idem_key"] if idem else "", run_id, message_id,
                                   writer == "api", dead_letter_id=dead_letter_id)
        self._close_job(message_id, token)
        if result.status != "failed":
            if writer == "n8n" and result.lead_id and result.status != "junk":
                result.handoff_dead_letter_id = self.queue_n8n_handoff(message_id, result.lead_id, "pipeline replay")
            self.store.update("dead_letters", "id", dead_letter_id, status="replayed", updated_at=now_iso())
        return result

    def _guarded_run(self, msg: InboundMessage, message_id: str, idem: str, run_id: str, key: str,
                     crm_writes: bool, dead_letter_id: str | None = None) -> RunResult:
        try:
            return self._run(msg, message_id, run_id, key, crm_writes)
        except Exception as exc:  # any unexpected failure: dead letter + alert, never a silent drop
            other = self.store.one("SELECT id FROM leads WHERE message_id = ?", (message_id,))
            if isinstance(exc, sqlite3.IntegrityError) and other:
                # another worker (which took over after this one's lease ran out) stored the lead first: its run
                # stands, this one stops without marking anything failed
                self.store.audit("run_superseded", {"message_id": message_id}, run_id)
                return RunResult(message_id=message_id, status="duplicate", run_id=run_id, lead_id=other["id"])
            self.store.update("messages", "id", message_id, status="failed")
            error = f"{type(exc).__name__}: {exc}"[:500]
            old = dead_letter_id and self.store.one("SELECT attempts FROM dead_letters WHERE id = ?", (dead_letter_id,))
            if old:  # a replay failed again: count it on the same dead letter instead of adding a second one
                self.store.update("dead_letters", "id", dead_letter_id, error=error, attempts=old["attempts"] + 1,
                                  status="open", updated_at=now_iso())
            else:
                self.store.insert("dead_letters", {
                    "id": new_id("dl"), "lead_id": None, "message_id": message_id, "target": "pipeline",
                    "error": error, "attempts": 1, "payload": {"message_id": message_id, "crm_writes": crm_writes},
                    "idem_key": idem, "status": "open", "created_at": now_iso(), "updated_at": now_iso()})
            self.alerts.raise_alert("error", "pipeline_failure", f"processing message {message_id} failed: "
                                                                 f"{type(exc).__name__}")
            self.store.audit("pipeline_failed", {"message_id": message_id, "error": type(exc).__name__}, run_id)
            return RunResult(message_id=message_id, status="failed", run_id=run_id)

    def _run(self, msg: InboundMessage, message_id: str, run_id: str, key: str, crm_writes: bool = True
             ) -> RunResult:
        t0 = time.perf_counter()
        stages: dict[str, float] = {}

        def lap(name: str, start: float) -> float:
            now = time.perf_counter()
            stages[name] = round((now - start) * 1000, 2)
            return now

        t = t0
        full = f"{msg.subject or ''}\n{msg.text}\n" + "\n".join(msg.form_fields.values())
        rule_injection = bool(injection_hits(full))
        t = lap("normalize", t)

        if msg.channel == "email" and is_automated_sender(msg.sender_email):
            # no-reply / bounce mail (e.g. a provider's security alert in a fresh inbox): junk, no model call
            ex = Extraction(fields=LeadFields(), intent="spam", language="other", injection_suspected=False,
                            confidence=1.0, source="rules: automated sender")
        elif self.system == "agent":
            assert self.llm is not None
            ex = model_extract(msg, self.llm, key)
            if not ex.usage and ex.source.startswith("none"):
                self.alerts.raise_alert("warning", "model_unavailable", f"no model answer for {message_id}: "
                                                                        f"{ex.source}")
        else:
            ex = rules_extract(msg)
        t = lap("extract", t)
        self.store.audit("extracted", {"message_id": message_id, "source": ex.source, "intent": ex.intent,
                                       "issues": ex.issues, "injection": ex.injection_suspected or rule_injection},
                         run_id)

        is_spam = ex.intent == "spam"
        match = find_match(ex.fields, self._candidates(ex.fields)) if not is_spam else None
        t = lap("dedupe", t)
        tier, tier_reasons = (None, []) if is_spam or ex.intent != "sales_inquiry" else qualify(ex.fields, self.rules)
        reasons = self._review_reasons(ex, msg, rule_injection, bool(match and match.ambiguous))
        issues = list(ex.issues)
        rules_tier = None
        if self.system == "agent" and tier is not None:
            # Cross-check (replaces the old self-reported-confidence gate, which never fired): the deterministic
            # rules baseline scores the same message. A different tier is shown on the lead, not used for routing;
            # see docs/EVAL.md ("Review signal") for why and how often it is right.
            rx = rules_extract(msg)
            rules_tier = qualify(rx.fields, self.rules)[0] if rx.intent == "sales_inquiry" else None
            if rules_tier != tier:
                issues.append(f"rules baseline disagrees on the tier (rules: {rules_tier or 'no tier'})")
        t = lap("qualify", t)

        lead_id = new_id("lead")
        status = "junk" if is_spam and not reasons else ("review" if reasons else "crm_pending")
        b2b: dict[str, Any] = {}
        if tier is not None:  # a sales inquiry: fit score and an owner (shown and sent to the CRM; no routing)
            postcode = (msg.form_fields or {}).get("postcode") or None
            fit = fit_score(ex.fields, postcode, self.client, self.enrichment)
            territory, owner = route_owner(self.store, self.client, fit.country, postcode)
            b2b = {"fit_score": fit.score, "fit_band": fit.band, "fit_reasons": fit.reasons, "territory": territory,
                   "owner": owner}
        t = lap("fit_and_owner", t)
        self.store.insert("leads", {
            "id": lead_id, "message_id": message_id, "run_id": run_id,
            "contact_match": match.target if match else None, "match_method": match.method if match else None,
            "fields": ex.fields.model_dump(), "intent": ex.intent, "language": ex.language, "tier": tier,
            "reasons": tier_reasons, "confidence": ex.confidence, "issues": issues,
            "crm_status": {"junk": "not_written (spam)", "review": "waiting_for_review"}.get(status, "pending"),
            "created_at": now_iso(), **match_keys(ex.fields.model_dump()), **b2b})
        if not is_spam:  # the lead wrote back: no more follow-ups to them (spam cannot stop someone else's)
            for addr in {ex.fields.email, msg.sender_email} - {None}:
                stop_for_contact(self.store, addr, f"the lead wrote again (message {message_id})")
        result = RunResult(message_id=message_id, status=status, run_id=run_id, lead_id=lead_id, tier=tier,
                           review_reasons=reasons, extraction=ex, match_target=match.target if match else None,
                           rules_tier=rules_tier)
        cost = ex.est_cost_usd
        draft_usage: dict[str, int] = {}

        if status == "review":
            self.store.insert("review_queue", {"id": new_id("rv"), "message_id": message_id, "lead_id": lead_id,
                                               "reasons": reasons, "status": "open", "created_at": now_iso()})
            self.store.audit("routed_to_review", {"lead_id": lead_id, "reasons": reasons}, run_id)
        elif status == "junk":
            self.store.audit("routed_to_junk", {"lead_id": lead_id}, run_id)
        else:
            result.tier_reasons = tier_reasons
            if crm_writes:
                result.status = self._write_crm(lead_id, ex.fields, tier or "cold", tier_reasons, msg.channel,
                                                msg.received_at, match.target if match else None, run_id, message_id)
            else:
                result.status = "scored"
                self.store.update("leads", "id", lead_id, crm_status="handed to n8n")
                self.store.audit("scored_for_n8n", {"lead_id": lead_id, "tier": tier}, run_id)
            if tier == "hot":
                d = make_draft(ex.fields, ex.language, self.llm if self.system == "agent" else None, key)
                cost += float(d["est_cost_usd"])
                draft_usage = d["usage"]
                result.draft_id = save_draft(self.store, lead_id, ex.language, d)
                result.draft_text = d["subject"] + "\n" + d["body"]
                self.store.audit("draft_created", {"lead_id": lead_id, "draft_id": result.draft_id,
                                                   "source": d["source"], "guard_problems": d["problems"]}, run_id)
        t = lap("route", t)

        result.est_cost_usd = cost
        result.usage = {k: int(ex.usage.get(k, 0)) + int(draft_usage.get(k, 0))
                        for k in {*ex.usage, *draft_usage}}
        self.store.insert("runs", {
            "id": run_id, "message_id": message_id, "mode": f"{self.system}/{self.settings.mode}",
            "started_at": now_iso(), "latency_ms": int((time.perf_counter() - t0) * 1000) + ex.model_latency_ms,
            "stages": {**stages, "model_ms": ex.model_latency_ms}, "usage": result.usage, "est_cost_usd": cost,
            "outcome": result.status, "extraction_source": ex.source})
        self.store.update("messages", "id", message_id, status=result.status)
        return result

    def _write_crm(self, lead_id: str, f: LeadFields, tier: str, tier_reasons: list[str], channel: str,
                   received_at: str, existing: str | None, run_id: str | None, message_id: str) -> str:
        b2b = self.store.one("SELECT fit_score, fit_band, owner FROM leads WHERE id = ?", (lead_id,)) or {}
        record = CrmRecord(lead_id=lead_id, name=f.name, company=f.company, email=f.email, phone=f.phone,
                           need=f.need, budget_eur=f.budget_eur, timeline=f.timeline, urgency=f.urgency, tier=tier,
                           tier_reasons="; ".join(tier_reasons), channel=channel, received_at=received_at,
                           existing_contact_id=existing if existing and existing.startswith("C-") else None,
                           fit_score=b2b.get("fit_score"), fit_band=b2b.get("fit_band"), owner=b2b.get("owner"))
        results = self.writer.write(record, run_id, message_id)
        ok = all(r.ok for r in results)
        self.store.update("leads", "id", lead_id, crm_status="written" if ok else "dead_lettered")
        if ok and not record.existing_contact_id:
            self.store.insert("contacts", {"id": new_id("C-L"), "name": f.name, "company": f.company, "email": f.email,
                                           "phone": f.phone, "origin": "lead", "origin_message_id": message_id,
                                           "created_at": now_iso()})
        return "crm_written" if ok else "crm_failed"

    # ----------------------------------------------------------------------------------- human review
    def resolve_review(self, review_id: str, action: str, actor: str,
                       overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        """A person decides a review item: accept (optionally with corrected fields) -> qualify -> CRM (-> draft if
        hot); junk; or dismiss (not a lead, nothing written)."""
        item = self.store.one("SELECT * FROM review_queue WHERE id = ?", (review_id,))
        if item is None:
            raise KeyError(review_id)
        if item["status"] != "open":
            raise ValueError(f"review item is {item['status']}")
        lead = self.store.one("SELECT * FROM leads WHERE id = ?", (item["lead_id"],))
        msg = self.store.one("SELECT channel, received_at, raw, meta FROM messages WHERE id = ?",
                             (item["message_id"],))
        assert lead is not None and msg is not None
        out: dict[str, Any] = {"review_id": review_id, "action": action}
        if action == "accept":
            fields = LeadFields.model_validate({**json.loads(lead["fields"] or "{}"), **(overrides or {})})
            if not (fields.email or fields.phone):
                raise ValueError("a lead needs an email or a phone number before it can go to the CRM")
            tier, reasons = qualify(fields, self.rules)
            self.store.update("leads", "id", lead["id"], fields=fields.model_dump(), tier=tier, reasons=reasons,
                              intent="sales_inquiry")
            writer = self.crm_writer_of(item["message_id"])
            if writer is None:
                raise ValueError("cannot tell whether n8n or the API writes this lead; it was stored before that was "
                                 "recorded, or its message was purged")
            if writer == "n8n":
                # n8n is the only writer for leads that came in through it: queue the hand-off to the n8n webhook
                # (the caller sends it). n8n re-scores it as a replay and gets the corrected fields and the tier.
                self.store.update("leads", "id", lead["id"], crm_status="handed back to n8n after review")
                out["crm"] = {"written_by": "n8n", "handed_off": None}
                out["n8n_dead_letter_id"] = self.queue_n8n_handoff(item["message_id"], lead["id"], "review hand-off")
            else:
                out["crm"] = self._write_crm(lead["id"], fields, tier, reasons, msg["channel"], msg["received_at"],
                                             lead["contact_match"], None, item["message_id"])
            out["tier"] = tier
            if tier == "hot":
                d = make_draft(fields, lead["language"] or "en", None, item["message_id"])
                out["draft_id"] = save_draft(self.store, lead["id"], lead["language"] or "en", d)
        elif action == "junk":
            self.store.update("leads", "id", lead["id"], crm_status="not_written (junk)")
        elif action == "dismiss":
            self.store.update("leads", "id", lead["id"], crm_status="not_written (dismissed)")
        else:
            raise ValueError("action must be accept, junk or dismiss")
        self.store.update("review_queue", "id", review_id, status="resolved", resolution=action, resolved_by=actor,
                          resolved_at=now_iso())
        self.store.audit("review_resolved", {"review_id": review_id, "action": action,
                                             "fields_changed": sorted((overrides or {}).keys())}, actor=actor)
        return out


JOB_LEASE_SECONDS = 900  # a job not finished in 15 minutes (longer than any model + CRM retry chain) is taken over


def lease_until(seconds: int = JOB_LEASE_SECONDS) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat(timespec="seconds")


def seed_contacts(store: Store, contacts: list[dict[str, Any]]) -> None:
    for c in contacts:
        if store.one("SELECT id FROM contacts WHERE id = ?", (c["contact_id"],)):
            continue
        store.insert("contacts", {"id": c["contact_id"], "name": c.get("name"), "company": c.get("company"),
                                  "email": c.get("email"), "phone": c.get("phone"), "origin": "crm_seed",
                                  "origin_message_id": None, "created_at": c.get("created_at") or now_iso()})
