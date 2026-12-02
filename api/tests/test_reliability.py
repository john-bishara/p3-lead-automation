"""Retries + backoff, idempotency, dead-letter queue, alerts, replay: the 'does not silently break' layer."""

from __future__ import annotations

import csv
import random

import httpx
import pytest

from lead_agent.config import RetryPolicy
from lead_agent.crm import CrmRecord, CrmWriter, HubSpotAdapter, MockHubSpot, SheetsCsvAdapter
from lead_agent.reliability import (
    Alerts,
    PermanentError,
    Pseudonymizer,
    RetryableError,
    backoff_delay,
    call_with_retry,
)
from lead_agent.store import Store

POLICY = RetryPolicy(max_attempts=4, base_delay_s=0.5, max_delay_s=8.0)


def record(lead_id: str = "lead-1", email: str | None = "a@example.com") -> CrmRecord:
    return CrmRecord(lead_id=lead_id, name="Anna Beispiel", company=None, email=email, phone="+4915155500001",
                     need="heat_pump", budget_eur=20000, timeline="asap", urgency="high", tier="hot",
                     tier_reasons="x", channel="form", received_at="2026-11-20T10:00:00+01:00",
                     existing_contact_id=None)


def test_backoff_is_exponential_with_full_jitter() -> None:
    rng = random.Random(1)
    caps = [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]
    for attempt, cap in enumerate(caps, start=1):
        assert 0 <= backoff_delay(attempt, POLICY, rng) <= cap


def test_retry_until_success_and_retry_after_is_honoured() -> None:
    calls = {"n": 0}
    waits: list[float] = []

    def flaky() -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RetryableError("429", retry_after_s=3.0)
        if calls["n"] == 2:
            raise RetryableError("503")
        return "ok"

    out = call_with_retry(flaky, POLICY, sleep=waits.append, rng=random.Random(0))
    assert out.ok and out.value == "ok" and out.attempts == 3 and waits[0] == 3.0 and len(waits) == 2


def test_permanent_errors_are_not_retried() -> None:
    calls = {"n": 0}

    def bad() -> None:
        calls["n"] += 1
        raise PermanentError("400")

    out = call_with_retry(bad, POLICY, sleep=lambda _x: None)
    assert not out.ok and calls["n"] == 1 and out.error.startswith("permanent")


@pytest.fixture
def parts(tmp_path):  # type: ignore[no-untyped-def]
    store = Store(tmp_path / "db.sqlite3")
    mock = MockHubSpot()
    sheet = SheetsCsvAdapter(tmp_path / "sheet.csv")
    alerts = Alerts(store)
    writer = CrmWriter(store, [HubSpotAdapter.for_mock(mock), sheet], POLICY, alerts, sleep=lambda _x: None,
                       rng=random.Random(0))
    return store, mock, sheet, writer


def test_transient_hubspot_errors_are_retried(parts) -> None:  # type: ignore[no-untyped-def]
    store, mock, _sheet, writer = parts
    mock.fail_next(429, 500)
    results = writer.write(record())
    assert all(r.ok for r in results) and results[0].attempts == 3 and len(mock.contacts) == 1
    assert store.one("SELECT COUNT(*) AS n FROM dead_letters")["n"] == 0


def test_outage_goes_to_dead_letters_with_alert_then_replays(parts) -> None:  # type: ignore[no-untyped-def]
    store, mock, _sheet, writer = parts
    mock.outage = True
    res = writer.write(record(), message_id="m1")
    hub = next(r for r in res if r.target == "hubspot")
    assert not hub.ok and hub.attempts == POLICY.max_attempts and hub.dead_letter_id
    assert next(r for r in res if r.target == "sheets").ok  # one target down does not block the other
    dl = store.one("SELECT * FROM dead_letters WHERE id = ?", (hub.dead_letter_id,))
    assert dl["status"] == "open" and "503" in dl["error"]
    alert = store.one("SELECT * FROM alerts")
    assert alert["kind"] == "dead_letter" and alert["level"] == "error"
    # replay while still down: stays open, attempts accumulate
    assert not writer.replay(hub.dead_letter_id, "tester").ok
    assert store.one("SELECT attempts FROM dead_letters")["attempts"] == 2 * POLICY.max_attempts
    mock.outage = False
    assert writer.replay(hub.dead_letter_id, "tester").ok
    assert store.one("SELECT status FROM dead_letters")["status"] == "replayed" and len(mock.contacts) == 1


def test_idempotency_ledger_prevents_double_writes(parts) -> None:  # type: ignore[no-untyped-def]
    _store, mock, sheet, writer = parts
    writer.write(record())
    again = writer.write(record())
    assert all(r.replayed_from_ledger for r in again)
    assert len(mock.contacts) == 1
    with sheet.path.open(encoding="utf-8") as f:
        assert len(list(csv.DictReader(f))) == 1


def test_lost_response_after_create_does_not_duplicate_the_contact(parts) -> None:  # type: ignore[no-untyped-def]
    _store, mock, _sheet, writer = parts
    mock.drop_response_after_create = True  # create succeeds, response is a 504
    res = writer.write(record())
    assert res[0].ok and res[0].attempts == 2 and len(mock.contacts) == 1  # retry found it by lead_agent_id


def test_hubspot_needs_a_contact_detail(parts) -> None:  # type: ignore[no-untyped-def]
    _store, _mock, _sheet, writer = parts
    rec = CrmRecord(**{**record().payload(), "email": None, "phone": None})
    res = writer.write(rec)
    assert not res[0].ok and res[0].attempts == 1 and "permanent" in res[0].error


def test_sheet_adapter_is_idempotent_and_retries(parts) -> None:  # type: ignore[no-untyped-def]
    _store, _mock, sheet, writer = parts
    sheet.fail_next = 2
    res = writer.write(record("lead-9"))
    assert next(r for r in res if r.target == "sheets").attempts == 3


def test_alert_webhook_delivery_is_recorded_not_raised(tmp_path) -> None:  # type: ignore[no-untyped-def]
    store = Store(tmp_path / "a.sqlite3")
    sent: list[bytes] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req.content)
        return httpx.Response(200)

    Alerts(store, "https://alerts.invalid/hook", httpx.Client(transport=httpx.MockTransport(handler))).raise_alert(
        "error", "dead_letter", "x")

    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    Alerts(store, "https://alerts.invalid/hook", httpx.Client(transport=httpx.MockTransport(boom))).raise_alert(
        "error", "dead_letter", "y")
    rows = store.query("SELECT delivered FROM alerts ORDER BY rowid")
    assert sent and rows[0]["delivered"] == "HTTP 200" and rows[1]["delivered"].startswith("failed")


def test_pseudonymizer_is_stable_and_keyed() -> None:
    p, q = Pseudonymizer("salt-a"), Pseudonymizer("salt-b")
    assert p("A@Example.com") == p("a@example.com") != q("a@example.com")
    assert "example" not in (p("a@example.com") or "") and p(None) is None
