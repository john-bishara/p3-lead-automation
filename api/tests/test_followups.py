"""Follow-up loop: the approved reply and up to 3 follow-ups go out through a mailer (mock outbox by default), stop
when the lead writes back, and are never sent twice. Real Gmail is off unless switched on."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import HOT_FORM

from lead_agent.auth import hash_password
from lead_agent.config import PROJECT_ROOT, load_settings
from lead_agent.followup import (
    GmailMailer,
    OutboxMailer,
    build_mailer,
    load_plan,
    plan_rows,
    send_due,
    stop_for_contact,
)
from lead_agent.runtime import Runtime

PLAN = load_plan(PROJECT_ROOT / "config" / "clients" / "solar-residential.yaml")


def approve_hot_lead(client: Any) -> dict[str, Any]:
    out = client.post("/api/webhooks/form", json=HOT_FORM).json()
    token = client.post(f"/api/drafts/{out['draft_id']}/approval-token", json={}).json()["token"]
    res = client.post(f"/api/drafts/{out['draft_id']}/approve", json={"token": token})
    assert res.status_code == 200
    return {**out, **res.json()}


class Alerts:
    def __init__(self) -> None:
        self.kinds: list[str] = []

    def raise_alert(self, _level: str, kind: str, _msg: str) -> None:
        self.kinds.append(kind)


def test_approving_queues_the_reply_and_three_personal_followups_with_the_booking_link(client: Any,
                                                                                      rt: Runtime) -> None:
    out = approve_hot_lead(client)
    assert out["sent"] is False and out["mail_transport"] == "outbox (mock, not sent)"
    assert [m["step"] for m in out["queued_mails"]] == [0, 1, 2, 3]
    rows = rt.store.query("SELECT * FROM followups WHERE lead_id = ? ORDER BY step", (out["lead_id"],))
    draft = rt.store.one("SELECT subject, body FROM drafts WHERE id = ?", (out["draft_id"],))
    assert draft is not None and rows[0]["body"] == draft["body"]  # step 0 is exactly what the person approved
    for r in rows[1:]:
        assert "Lena" in r["body"] and PLAN.booking_link in r["body"] and "{" not in r["body"]
    due = [datetime.fromisoformat(r["due_at"]) - datetime.fromisoformat(rows[0]["due_at"]) for r in rows[1:]]
    assert [d.days for d in due] == list(PLAN.days)


def test_the_mock_mailer_sends_each_mail_once_when_it_is_due(client: Any, rt: Runtime) -> None:
    out = approve_hot_lead(client)
    mailer, alerts = OutboxMailer(rt.settings.outbox_dir / "followups", PLAN.sender), Alerts()
    first = send_due(rt.store, mailer, alerts)
    assert len(first) == 1 and (rt.settings.outbox_dir / "followups" / f"{first[0]}.eml").exists()
    assert send_due(rt.store, mailer, alerts) == []  # never twice
    later = send_due(rt.store, mailer, alerts, now=datetime.now(UTC) + timedelta(days=PLAN.days[0], minutes=1))
    assert len(later) == 1
    row = rt.store.one("SELECT step, status, transport FROM followups WHERE id = ?", (later[0],))
    assert row is not None and row["step"] == 1 and row["transport"] == "outbox (mock, not sent)"
    assert rt.store.one("SELECT 1 FROM audit WHERE event = 'followup_sent'") is not None
    assert out["lead_id"] and alerts.kinds == []


def test_followups_stop_when_the_lead_writes_back_but_the_approved_reply_still_goes(client: Any,
                                                                                     rt: Runtime) -> None:
    out = approve_hot_lead(client)
    client.post("/api/webhooks/form", json={**HOT_FORM, "message": "Danke, passt Dienstag um 10 Uhr?"})
    rows = rt.store.query("SELECT step, status FROM followups WHERE lead_id = ? ORDER BY step", (out["lead_id"],))
    assert [r["status"] for r in rows] == ["scheduled", "stopped", "stopped", "stopped"]
    far = datetime.now(UTC) + timedelta(days=30)
    assert len(send_due(rt.store, OutboxMailer(rt.settings.outbox_dir / "f", "a@x.example"), Alerts(), now=far)) == 1


def test_a_person_can_stop_the_followups_and_anonymous_callers_cannot(client: Any, anon: Any,
                                                                       rt: Runtime) -> None:
    out = approve_hot_lead(client)
    assert anon.post(f"/api/leads/{out['lead_id']}/followups/stop", json={}).status_code == 401
    assert client.post(f"/api/leads/{out['lead_id']}/followups/stop", json={}).json() == {"stopped": 3}
    listed = client.get(f"/api/leads/{out['lead_id']}/followups").json()
    assert [r["status"] for r in listed] == ["scheduled", "stopped", "stopped", "stopped"]


def test_rejected_drafts_and_leads_without_email_get_no_mails(client: Any, rt: Runtime) -> None:
    out = client.post("/api/webhooks/form", json=HOT_FORM).json()
    assert client.post(f"/api/drafts/{out['draft_id']}/reject", json={}).status_code == 200
    assert rt.store.one("SELECT 1 FROM followups") is None
    draft = {"id": "dr_1", "subject": "s", "body": "b", "language": "de"}
    assert plan_rows(PLAN, draft, {"id": "lead_1", "fields": '{"phone": "+4915155501111"}'}) == []


SPAM_TEXT = ("Page 1 on Google guaranteed! Free audit, SEO packages, guest post and backlinks. "
             "Unsubscribe anytime.")


def scheduled(rt: Runtime) -> int:
    return int(rt.store.one("SELECT COUNT(*) AS n FROM followups WHERE status = 'scheduled'")["n"])  # type: ignore[index]


def test_spam_from_the_same_address_does_not_stop_followups(client: Any, rt: Runtime) -> None:
    approve_hot_lead(client)
    out = client.post("/api/webhooks/form", json={**HOT_FORM, "name": "SEO", "message": SPAM_TEXT}).json()
    assert out["status"] == "junk"
    assert scheduled(rt) == 4


def test_a_reply_scored_through_the_n8n_path_stops_followups(client: Any, rt: Runtime) -> None:
    approve_hot_lead(client)
    res = client.post("/api/score", json={"channel": "form", "form": {**HOT_FORM, "message": "Dienstag 10 Uhr passt."}},
                      headers={"Authorization": f"Bearer {rt.settings.reviewer_key}"})
    assert res.status_code == 200
    assert scheduled(rt) == 1  # only the approved reply itself is left


def test_the_retention_purge_stops_and_blanks_followups(client: Any, rt: Runtime) -> None:
    approve_hot_lead(client)
    later = datetime.now(UTC) + timedelta(days=rt.settings.retention_days + 1)
    rt.store.purge_older_than(rt.settings.retention_days, now=later)
    rows = rt.store.query("SELECT status, to_addr, body FROM followups")
    assert all(r["to_addr"] == "" and r["body"] == "[purged]" for r in rows)
    assert scheduled(rt) == 0
    assert send_due(rt.store, OutboxMailer(rt.settings.outbox_dir / "f", "a@x.example"), Alerts(), now=later) == []


def test_gmail_is_off_by_default_and_refused_with_the_demo_login_or_without_a_token(
        monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    s = load_settings()
    assert s.gmail_send is False
    assert isinstance(build_mailer(replace(s, data_dir=tmp_path), PLAN.sender), OutboxMailer)
    monkeypatch.setenv("LEAD_AGENT_GMAIL_SEND", "1")
    with pytest.raises(ValueError, match="real Gmail"):  # demo secrets and the public demo login
        load_settings()
    monkeypatch.setenv("LEAD_AGENT_APPROVAL_SECRET", "test-secret-" + "a" * 20)
    monkeypatch.setenv("LEAD_AGENT_REVIEWER_KEY", "test-key-" + "b" * 20)
    with pytest.raises(ValueError, match="LEAD_AGENT_USERS"):
        load_settings()
    monkeypatch.setenv("LEAD_AGENT_USERS", f"rita:reviewer:{hash_password('pw', salt='s')}")
    monkeypatch.setenv("LEAD_AGENT_PSEUDONYM_SALT", "test-salt-" + "c" * 20)
    with pytest.raises(ValueError, match="GMAIL_ACCESS_TOKEN"):
        load_settings()
    monkeypatch.setenv("LEAD_AGENT_GMAIL_ACCESS_TOKEN", "test-token")
    monkeypatch.setenv("LEAD_AGENT_GMAIL_FROM", "anfrage@sonnenfeld-energie.example")
    assert isinstance(build_mailer(load_settings(), PLAN.sender), GmailMailer)


def _gmail(handler: Any) -> GmailMailer:
    return GmailMailer("test-token", "anfrage@sonnenfeld-energie.example",
                       client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_gmail_sends_once_and_a_timeout_is_marked_unknown_never_resent(client: Any, rt: Runtime) -> None:
    approve_hot_lead(client)
    calls: list[httpx.Request] = []

    def ok(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(200, json={"id": "gm-1"})

    assert len(send_due(rt.store, _gmail(ok), Alerts())) == 1
    assert calls[0].headers["authorization"] == "Bearer test-token" and b"raw" in calls[0].content
    assert rt.store.one("SELECT transport_ref FROM followups WHERE step = 0")["transport_ref"] == "gm-1"  # type: ignore[index]

    def timeout(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        raise httpx.ReadTimeout("slow", request=req)

    alerts, later = Alerts(), datetime.now(UTC) + timedelta(days=PLAN.days[0], minutes=1)
    assert send_due(rt.store, _gmail(timeout), alerts, now=later) == []
    assert alerts.kinds == ["followup_send_unknown"]
    assert rt.store.one("SELECT status FROM followups WHERE step = 1")["status"] == "unknown"  # type: ignore[index]
    n = len(calls)
    send_due(rt.store, _gmail(ok), Alerts(), now=later)
    assert len(calls) == n  # the unknown one is not sent again


def test_a_mail_left_sending_by_a_dead_worker_becomes_unknown(client: Any, rt: Runtime) -> None:
    approve_hot_lead(client)
    old = (datetime.now(UTC) - timedelta(hours=1)).isoformat(timespec="seconds")
    with rt.store.tx() as c:
        c.execute("UPDATE followups SET status = 'sending', claimed_at = ? WHERE step = 0", (old,))
    alerts = Alerts()
    send_due(rt.store, OutboxMailer(rt.settings.outbox_dir / "f", "a@x.example"), alerts)
    assert rt.store.one("SELECT status FROM followups WHERE step = 0")["status"] == "unknown"  # type: ignore[index]
    assert alerts.kinds == ["followup_send_unknown"]


def test_plans_are_checked(tmp_path: Path) -> None:
    bad = tmp_path / "c.yaml"
    bad.write_text("followups: {days: [1, 2, 3, 4], booking_link: 'https://b.example'}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="at most 3"):
        load_plan(bad)
    bad.write_text("followups: {days: [1], booking_link: 'http://b.example', templates: {de: [{subject: s, body: b}]}}\n",
                   encoding="utf-8")
    with pytest.raises(ValueError, match="https"):
        load_plan(bad)


DRAFT = {"id": "dr_1", "subject": "Ihre Anfrage", "body": "b", "language": "de"}


def _lead(**fields: Any) -> dict[str, Any]:
    import json

    return {"id": "lead_1", "fields": json.dumps({"email": "lena.beispiel@example.com", **fields})}


def test_followup_text_is_rendered_exactly_with_greeting_dative_and_line_breaks() -> None:
    rows = plan_rows(PLAN, DRAFT, _lead(name="Lena Beispiel", need="heat_pump"))
    assert rows[1]["subject"] == "Kurze Nachfrage zu Ihrer Wärmepumpe"
    assert rows[1]["body"] == (
        "Hallo Lena,\n\nich wollte kurz nachfragen, ob Sie unsere Antwort zu Ihrer Wärmepumpe erhalten haben. "
        "Wenn es Ihnen passt, buchen Sie hier direkt ein kostenloses Beratungsgespräch: "
        f"{PLAN.booking_link}\n\nViele Grüße\nIhr Sonnenfeld-Team\n")
    nameless = plan_rows(PLAN, DRAFT, _lead(need="other"))
    assert nameless[1]["body"].startswith("Guten Tag,\n\n") and "zu Ihrem Anliegen" in nameless[1]["body"]


def test_text_a_lead_typed_is_never_expanded_or_turned_into_headers() -> None:
    hostile = _lead(name="{company} Muster", company="Click https://evil.example now\r\nBcc: x@evil.example",
                    need="solar_pv")
    rows = plan_rows(PLAN, {**DRAFT, "subject": "Re\r\nBcc: x@evil.example"}, hostile)
    assert all("evil" not in r["body"] for r in rows[1:])
    assert rows[1]["body"].startswith("Guten Tag,")  # "{company}" is not a first name
    assert all("\n" not in r["subject"] and "\r" not in r["subject"] for r in rows)
    eml = OutboxMailer(Path("unused"), "a@x.example")
    from lead_agent.followup import build_message

    msg = build_message(eml.sender, "a@x.example", "Hi\r\nBcc: x@evil.example", "body", "ref")
    assert "Bcc" not in msg.keys()


def test_step_n_waits_for_step_n_minus_1_and_one_step_per_lead_per_pass(client: Any, rt: Runtime) -> None:
    approve_hot_lead(client)
    far = datetime.now(UTC) + timedelta(days=30)  # all four are due, e.g. after the worker was down
    mailer = OutboxMailer(rt.settings.outbox_dir / "f", "a@x.example")
    steps = []
    for _ in range(5):
        for fid in send_due(rt.store, mailer, Alerts(), now=far):
            steps.append(rt.store.one("SELECT step FROM followups WHERE id = ?", (fid,))["step"])  # type: ignore[index]
    assert steps == [0, 1, 2, 3]


def test_later_steps_wait_while_the_reply_failed(client: Any, rt: Runtime) -> None:
    approve_hot_lead(client)
    with rt.store.tx() as c:
        c.execute("UPDATE followups SET status = 'failed' WHERE step = 0")
    far = datetime.now(UTC) + timedelta(days=30)
    assert send_due(rt.store, OutboxMailer(rt.settings.outbox_dir / "f", "a@x.example"), Alerts(), now=far) == []


def _status(rt: Runtime, step: int) -> Any:
    return rt.store.one("SELECT status, attempts, due_at FROM followups WHERE step = ?", (step,))


def test_gmail_errors_that_prove_nothing_was_sent_are_retried_then_failed_then_requeued(client: Any,
                                                                                        rt: Runtime) -> None:
    approve_hot_lead(client)

    def limited(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429)

    alerts, at = Alerts(), datetime.now(UTC)
    for attempt in (1, 2):
        assert send_due(rt.store, _gmail(limited), alerts, now=at) == []
        row = _status(rt, 0)
        assert row["status"] == "scheduled" and row["attempts"] == attempt
        at = datetime.fromisoformat(row["due_at"])  # retried later, with backoff
    send_due(rt.store, _gmail(limited), alerts, now=at)
    assert _status(rt, 0)["status"] == "failed" and alerts.kinds == ["followup_send_failed"]
    fid = rt.store.one("SELECT id FROM followups WHERE step = 0")["id"]  # type: ignore[index]
    assert client.post(f"/api/followups/{fid}/requeue", json={}).json() == {"requeued": True}
    assert client.post(f"/api/followups/{fid}/requeue", json={}).status_code == 409  # only failed / unknown
    assert len(send_due(rt.store, _gmail(lambda r: httpx.Response(200, json={"id": "x"})), Alerts())) == 1


@pytest.mark.parametrize(("handler", "status"), [
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError("down", request=r)), "scheduled"),
    (lambda r: httpx.Response(401), "scheduled"),
    (lambda r: httpx.Response(400), "failed"),
    (lambda r: httpx.Response(503), "unknown"),
    (lambda r: (_ for _ in ()).throw(httpx.RemoteProtocolError("dropped", request=r)), "unknown"),
    (lambda r: httpx.Response(200, content=b"not json"), "sent"),
])
def test_gmail_answers_are_classified(client: Any, rt: Runtime, handler: Any, status: str) -> None:
    approve_hot_lead(client)
    send_due(rt.store, _gmail(handler), Alerts())
    assert _status(rt, 0)["status"] == status


def test_pending_drafts_show_the_followup_texts_before_approval(client: Any) -> None:
    client.post("/api/webhooks/form", json=HOT_FORM)
    pending = [d for d in client.get("/api/drafts").json() if d["status"] == "pending_approval"]
    preview = pending[0]["followup_preview"]
    assert [p["step"] for p in preview] == [1, 2, 3] and PLAN.booking_link in preview[0]["body"]


def test_a_model_subject_with_a_line_break_is_stored_on_one_line(client: Any, rt: Runtime) -> None:
    from lead_agent.drafts import save_draft

    out = client.post("/api/webhooks/form", json=HOT_FORM).json()
    did = save_draft(rt.store, out["lead_id"], "de", {"subject": "Hallo\r\nBcc: x@evil.example", "body": "b",
                                                       "source": "test"})
    assert rt.store.one("SELECT subject FROM drafts WHERE id = ?", (did,))["subject"] == "Hallo Bcc: x@evil.example"  # type: ignore[index]


def test_stop_for_contact_ignores_a_missing_address(rt: Runtime) -> None:
    assert stop_for_contact(rt.store, None, "x") == 0
