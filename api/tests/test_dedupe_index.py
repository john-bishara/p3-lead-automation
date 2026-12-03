"""Duplicate matching reads only the earlier leads that can match (through indexes), with the same answers."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from lead_agent.dedupe import LEAD_MATCH_COLUMNS, find_match, match_keys
from lead_agent.models import LeadFields
from lead_agent.store import Store


def lead(i: int, **fields: str | None) -> dict[str, object]:
    return {"id": f"lead-{i}", "message_id": f"m-{i}", "run_id": "r", "fields": fields, "intent": "sales_inquiry",
            "crm_status": "pending", "created_at": f"2026-12-01T00:00:{i:02d}", **match_keys(fields)}


def candidates(store: Store, fields: LeadFields) -> list[dict[str, object]]:
    from lead_agent.pipeline import Pipeline

    return Pipeline._candidates(type("P", (), {"store": store})(), fields)  # type: ignore[arg-type]


def all_earlier(store: Store) -> list[dict[str, object]]:
    rows = store.query("SELECT message_id, fields FROM leads WHERE intent IS NOT 'spam' ORDER BY created_at, rowid")
    return [{"id": r["message_id"], **json.loads(r["fields"])} for r in rows]


def test_the_indexed_candidates_give_the_same_match_as_comparing_with_everything(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    stored = [
        {"name": "Anna Schmidt", "company": "Solar GmbH", "email": "anna@example.com", "phone": None},
        {"name": "Anna Schmidt", "company": None, "email": None, "phone": "+4917012345"},
        {"name": "Ben Ott", "company": "Ott AG", "email": "ben@example.com", "phone": "+4930111"},
        {"name": "Cara", "company": None, "email": None, "phone": None},
    ]
    for i, f in enumerate(stored):
        store.insert("leads", lead(i, **f))
    probes = [
        LeadFields(email="anna@example.com"), LeadFields(phone="+4930111"), LeadFields(name="Anna  Schmidt"),
        LeadFields(name="anna schmidt", company="Solar"), LeadFields(name="Ben Ott", company="Ott"),
        LeadFields(name="Cara"), LeadFields(name="Dora Neu", email="dora@example.com"), LeadFields(),
    ]
    for probe in probes:
        assert find_match(probe, candidates(store, probe)) == find_match(probe, all_earlier(store)), probe


def test_the_lookup_uses_the_indexes_and_purged_leads_no_longer_match(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    store.insert("leads", lead(1, name="Anna Schmidt", email="anna@example.com"))
    for col in LEAD_MATCH_COLUMNS:
        sql = f"EXPLAIN QUERY PLAN SELECT id FROM leads WHERE {col} = 'x'"
        plan = " ".join(str(r["detail"]) for r in store.query(sql))
        assert f"leads_{col}" in plan, plan
    assert candidates(store, LeadFields(email="anna@example.com"))
    store.purge_older_than(30, now=datetime(2027, 6, 1, tzinfo=UTC))  # the lead's fields are blanked ...
    assert candidates(store, LeadFields(email="anna@example.com")) == []  # ... and so are its match keys


def test_an_old_database_gets_the_keys_filled_in_once(tmp_path: Path) -> None:
    path = tmp_path / "old.sqlite"
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE leads (id TEXT PRIMARY KEY, message_id TEXT NOT NULL, run_id TEXT NOT NULL, "
                "contact_match TEXT, match_method TEXT, fields TEXT NOT NULL, intent TEXT, language TEXT, tier TEXT, "
                "reasons TEXT, confidence REAL, issues TEXT, crm_status TEXT NOT NULL, created_at TEXT NOT NULL)")
    con.execute("INSERT INTO leads (id, message_id, run_id, fields, crm_status, created_at) VALUES "
                "('l1', 'm1', 'r', ?, 'pending', '2026-01-01')",
                (json.dumps({"name": "Anna Schmidt", "email": "Anna@Example.com"}),))
    con.commit()
    con.close()
    store = Store(path)
    row = store.one("SELECT match_email, match_name FROM leads WHERE id = 'l1'")
    assert row == {"match_email": "anna@example.com", "match_name": "anna schmidt"}
