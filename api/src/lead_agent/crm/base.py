"""Adapter contract + the reliable writer (retry -> idempotency ledger -> dead-letter queue -> alert)."""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from ..config import RetryPolicy
from ..reliability import Alerts, call_with_retry, idempotency_key, payload_hash
from ..store import Store, new_id, now_iso


@dataclass(frozen=True)
class CrmRecord:
    lead_id: str
    name: str | None
    company: str | None
    email: str | None
    phone: str | None
    need: str | None
    budget_eur: int | None
    timeline: str
    urgency: str
    tier: str
    tier_reasons: str
    channel: str
    received_at: str
    existing_contact_id: str | None
    # B2B additions (None for records built before them); not part of the sheet columns
    fit_score: int | None = None
    fit_band: str | None = None
    owner: str | None = None

    def payload(self) -> dict[str, Any]:
        return asdict(self)


class CrmAdapter(Protocol):
    name: str

    def upsert(self, record: CrmRecord, idem_key: str) -> str: ...


@dataclass
class WriteResult:
    target: str
    ok: bool
    external_id: str | None
    attempts: int
    replayed_from_ledger: bool = False
    dead_letter_id: str | None = None
    error: str = ""


class CrmWriter:
    def __init__(self, store: Store, adapters: list[CrmAdapter], policy: RetryPolicy, alerts: Alerts,
                 sleep: Callable[[float], None] = time.sleep, rng: random.Random | None = None) -> None:
        self.store = store
        self.adapters = {a.name: a for a in adapters}
        self.policy = policy
        self.alerts = alerts
        self.sleep = sleep
        self.rng = rng

    def write(self, record: CrmRecord, run_id: str | None = None, message_id: str | None = None) -> list[WriteResult]:
        return [self.write_one(name, record, run_id, message_id) for name in self.adapters]

    def write_one(self, target: str, record: CrmRecord, run_id: str | None, message_id: str | None,
                  dead_letter_id: str | None = None) -> WriteResult:
        adapter = self.adapters[target]
        key = idempotency_key(target, record.lead_id, payload_hash(record.payload()))
        done = self.store.one("SELECT result FROM idempotency WHERE key = ?", (key,))
        if done:
            ext = json.loads(done["result"]).get("external_id")
            self.store.audit("crm_write_skipped_idempotent", {"target": target, "lead_id": record.lead_id,
                                                              "external_id": ext}, run_id)
            return WriteResult(target, True, ext, 0, replayed_from_ledger=True)
        outcome = call_with_retry(lambda: adapter.upsert(record, key), self.policy, self.sleep, self.rng)
        if outcome.ok:
            self.store.insert("idempotency", {"key": key, "target": target, "created_at": now_iso(),
                                              "result": {"external_id": outcome.value}})
            self.store.audit("crm_write_ok", {"target": target, "lead_id": record.lead_id, "attempts": outcome.attempts,
                                              "waits_s": outcome.waits_s, "external_id": outcome.value}, run_id)
            return WriteResult(target, True, str(outcome.value), outcome.attempts)
        # gave up: dead letter + alert (never silent)
        if dead_letter_id is None:
            dead_letter_id = new_id("dl")
            self.store.insert("dead_letters", {
                "id": dead_letter_id, "lead_id": record.lead_id, "message_id": message_id, "target": target,
                "error": outcome.error, "attempts": outcome.attempts, "payload": record.payload(), "idem_key": key,
                "status": "open", "created_at": now_iso(), "updated_at": now_iso()})
        else:
            row = self.store.one("SELECT attempts FROM dead_letters WHERE id = ?", (dead_letter_id,))
            self.store.update("dead_letters", "id", dead_letter_id, error=outcome.error, status="open",
                              attempts=int(row["attempts"] if row else 0) + outcome.attempts, updated_at=now_iso())
        self.store.audit("crm_write_dead_lettered", {"target": target, "lead_id": record.lead_id,
                                                     "attempts": outcome.attempts, "error": outcome.error,
                                                     "dead_letter_id": dead_letter_id}, run_id)
        self.alerts.raise_alert("error", "dead_letter",
                                f"CRM write to {target} failed after {outcome.attempts} attempt(s): {outcome.error} "
                                f"(lead {record.lead_id}, dead letter {dead_letter_id})")
        return WriteResult(target, False, None, outcome.attempts, dead_letter_id=dead_letter_id, error=outcome.error)

    def replay(self, dead_letter_id: str, actor: str) -> WriteResult:
        row = self.store.one("SELECT * FROM dead_letters WHERE id = ?", (dead_letter_id,))
        if row is None:
            raise KeyError(dead_letter_id)
        if row["status"] == "replayed":
            return WriteResult(row["target"], True, None, 0, replayed_from_ledger=True)
        record = CrmRecord(**json.loads(row["payload"]))
        self.store.audit("dead_letter_replay_requested", {"dead_letter_id": dead_letter_id}, actor=actor)
        result = self.write_one(row["target"], record, None, row["message_id"], dead_letter_id=dead_letter_id)
        if result.ok:
            self.store.update("dead_letters", "id", dead_letter_id, status="replayed", updated_at=now_iso())
            still_open = self.store.one("SELECT COUNT(*) AS n FROM dead_letters WHERE lead_id = ? AND status = 'open'",
                                        (record.lead_id,))
            if still_open and still_open["n"] == 0:
                self.store.update("leads", "id", record.lead_id, crm_status="written")
        return result
