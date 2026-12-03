"""SQLite store (stdlib sqlite3): messages, runs, leads, contacts, review queue, drafts + approval tokens,
dead letters, alerts, idempotency ledger, audit log. One connection guarded by a lock (single-process demo)."""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .dedupe import LEAD_MATCH_COLUMNS, match_keys

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY, channel TEXT NOT NULL, external_id TEXT NOT NULL, idem_key TEXT NOT NULL UNIQUE,
  received_at TEXT, created_at TEXT NOT NULL, raw TEXT, text TEXT, meta TEXT, status TEXT NOT NULL,
  purged INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS runs (
  id TEXT PRIMARY KEY, message_id TEXT NOT NULL, mode TEXT NOT NULL, started_at TEXT NOT NULL,
  latency_ms INTEGER, stages TEXT, usage TEXT, est_cost_usd REAL NOT NULL DEFAULT 0, outcome TEXT,
  extraction_source TEXT);
CREATE TABLE IF NOT EXISTS leads (
  id TEXT PRIMARY KEY, message_id TEXT NOT NULL, run_id TEXT NOT NULL, contact_match TEXT, match_method TEXT,
  fields TEXT NOT NULL, intent TEXT, language TEXT, tier TEXT, reasons TEXT, confidence REAL,
  issues TEXT, crm_status TEXT NOT NULL, created_at TEXT NOT NULL,
  match_email TEXT, match_phone TEXT, match_name TEXT,
  fit_score INTEGER, fit_band TEXT, fit_reasons TEXT, territory TEXT, owner TEXT, escalated_at TEXT);
CREATE TABLE IF NOT EXISTS owner_rotation (territory TEXT PRIMARY KEY, turns INTEGER NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS leads_one_per_message ON leads(message_id);
CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, message_id TEXT NOT NULL UNIQUE, crm_writes INTEGER NOT NULL, status TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, lease_until TEXT, error TEXT, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, lease_until);
CREATE TABLE IF NOT EXISTS followups (
  id TEXT PRIMARY KEY, lead_id TEXT NOT NULL, draft_id TEXT NOT NULL, step INTEGER NOT NULL, to_addr TEXT NOT NULL,
  subject TEXT NOT NULL, body TEXT NOT NULL, due_at TEXT NOT NULL, status TEXT NOT NULL, stop_reason TEXT,
  transport TEXT, transport_ref TEXT, created_at TEXT NOT NULL, claimed_at TEXT, sent_at TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  UNIQUE (draft_id, step));
CREATE INDEX IF NOT EXISTS followups_due ON followups(status, due_at);
CREATE TABLE IF NOT EXISTS model_spend (month TEXT PRIMARY KEY, usd REAL NOT NULL);
CREATE TABLE IF NOT EXISTS contacts (
  id TEXT PRIMARY KEY, name TEXT, company TEXT, email TEXT, phone TEXT, origin TEXT NOT NULL,
  origin_message_id TEXT, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS review_queue (
  id TEXT PRIMARY KEY, message_id TEXT NOT NULL, lead_id TEXT, reasons TEXT NOT NULL, status TEXT NOT NULL,
  resolution TEXT, resolved_by TEXT, created_at TEXT NOT NULL, resolved_at TEXT);
CREATE TABLE IF NOT EXISTS drafts (
  id TEXT PRIMARY KEY, lead_id TEXT NOT NULL, language TEXT, subject TEXT, body TEXT NOT NULL, source TEXT,
  content_hash TEXT NOT NULL, status TEXT NOT NULL, created_at TEXT NOT NULL, decided_at TEXT, decided_by TEXT);
CREATE TABLE IF NOT EXISTS approval_tokens (
  token_hash TEXT PRIMARY KEY, draft_id TEXT NOT NULL, content_hash TEXT NOT NULL, expires_at TEXT NOT NULL,
  used INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS dead_letters (
  id TEXT PRIMARY KEY, lead_id TEXT, message_id TEXT, target TEXT NOT NULL, error TEXT NOT NULL,
  attempts INTEGER NOT NULL, payload TEXT NOT NULL, idem_key TEXT NOT NULL, status TEXT NOT NULL,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alerts (
  id TEXT PRIMARY KEY, level TEXT NOT NULL, kind TEXT NOT NULL, message TEXT NOT NULL, created_at TEXT NOT NULL,
  delivered TEXT);
CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT PRIMARY KEY, target TEXT NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT NOT NULL, run_id TEXT, event TEXT NOT NULL, actor TEXT NOT NULL,
  details TEXT NOT NULL);
"""


def now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


class Store:
    def __init__(self, db_path: Path | str) -> None:
        if str(db_path) != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            self._add_match_keys()
            self._conn.commit()

    def _add_match_keys(self) -> None:
        """Databases made before the match keys existed: add the columns, fill them once, index them."""
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(leads)")}
        for col in LEAD_MATCH_COLUMNS:
            if col not in have:
                self._conn.execute(f"ALTER TABLE leads ADD COLUMN {col} TEXT")
        if len(have & set(LEAD_MATCH_COLUMNS)) < len(LEAD_MATCH_COLUMNS):
            for row in self._conn.execute("SELECT id, fields FROM leads WHERE fields != '{}'").fetchall():
                keys = match_keys(json.loads(row["fields"] or "{}"))
                self._conn.execute("UPDATE leads SET match_email = ?, match_phone = ?, match_name = ? WHERE id = ?",
                                   (keys["match_email"], keys["match_phone"], keys["match_name"], row["id"]))
        for col in LEAD_MATCH_COLUMNS:
            self._conn.execute(f"CREATE INDEX IF NOT EXISTS leads_{col} ON leads({col})")
        have = {r[1] for r in self._conn.execute("PRAGMA table_info(leads)")}
        for col, kind in (("fit_score", "INTEGER"), ("fit_band", "TEXT"), ("fit_reasons", "TEXT"),
                          ("territory", "TEXT"), ("owner", "TEXT"), ("escalated_at", "TEXT")):
            if col not in have:  # B2B columns, added to databases made before them (empty for old leads)
                self._conn.execute(f"ALTER TABLE leads ADD COLUMN {col} {kind}")
                if col == "escalated_at":  # old leads count as already handled: no alert flood on upgrade
                    self._conn.execute("UPDATE leads SET escalated_at = ? WHERE escalated_at IS NULL", (now_iso(),))

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, args: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        rows = self.query(sql, args)
        return rows[0] if rows else None

    def insert(self, table: str, row: dict[str, Any]) -> None:
        cols = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        values = tuple(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in row.values())
        with self.tx() as c:
            c.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", values)  # noqa: S608 - fixed table names

    def insert_all(self, rows: list[tuple[str, dict[str, Any]]]) -> None:
        """Several inserts in one transaction: all of them are stored, or none (the outbox pattern)."""
        with self.tx() as c:
            for table, row in rows:
                cols, marks = ", ".join(row), ", ".join("?" for _ in row)
                values = tuple(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v
                               for v in row.values())
                c.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", values)  # noqa: S608 - fixed names

    def update(self, table: str, key: str, key_value: Any, **values: Any) -> None:
        sets = ", ".join(f"{k} = ?" for k in values)
        args = tuple(json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v for v in values.values())
        with self.tx() as c:
            c.execute(f"UPDATE {table} SET {sets} WHERE {key} = ?", (*args, key_value))  # noqa: S608

    # ------------------------------------------------------------------------------------------- audit
    def audit(self, event: str, details: dict[str, Any], run_id: str | None = None, actor: str = "system") -> None:
        self.insert("audit", {"ts": now_iso(), "run_id": run_id, "event": event, "actor": actor, "details": details})

    # -------------------------------------------------------------------------------------- retention
    def purge_older_than(self, days: int, now: datetime | None = None) -> int:
        """GDPR retention: blank raw payloads and texts of messages older than `days` (the pseudonymised audit
        trail and aggregate run metrics stay). Returns the number of messages purged."""
        cutoff = ((now or datetime.now(UTC)) - timedelta(days=days)).isoformat(timespec="seconds")
        with self.tx() as c:
            cur = c.execute("UPDATE messages SET raw = '', text = '', purged = 1, "
                            # keep who writes the lead (not personal data), so n8n stays its only writer
                            "meta = CASE WHEN json_extract(meta, '$.crm_writer') IS NULL THEN '{}' "
                            "ELSE json_object('crm_writer', json_extract(meta, '$.crm_writer')) END "
                            "WHERE created_at < ? AND purged = 0", (cutoff,))
            c.execute("UPDATE drafts SET body = '[purged]' WHERE created_at < ?", (cutoff,))
            # follow-ups: an erased lead is never mailed again, and its address and texts go too
            c.execute("UPDATE followups SET status = CASE WHEN status = 'scheduled' THEN 'stopped' ELSE status END, "
                      "stop_reason = CASE WHEN status = 'scheduled' THEN 'personal data purged' ELSE stop_reason END, "
                      "to_addr = '', subject = '[purged]', body = '[purged]' WHERE created_at < ?", (cutoff,))
            c.execute("UPDATE leads SET fields = '{}', match_email = NULL, match_phone = NULL, match_name = NULL "
                      "WHERE created_at < ?", (cutoff,))
            # closed dead letters no longer need their payload; open ones stay replayable until a person acts
            c.execute("UPDATE dead_letters SET payload = '{}' WHERE updated_at < ? AND status != 'open'", (cutoff,))
            return cur.rowcount
