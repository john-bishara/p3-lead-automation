"""The API surface n8n uses: score-only endpoint (n8n does the CRM writes), approval tokens for the Wait-node link,
and the dead-letter endpoint the error workflow writes to."""

from __future__ import annotations

import json
from typing import Any

import httpx
from conftest import HOT_FORM

from lead_agent.runtime import Runtime


def auth(rt: Runtime) -> dict[str, str]:
    return {"Authorization": f"Bearer {rt.settings.reviewer_key}"}


def score(client: Any, rt: Runtime, body: dict[str, Any], **headers: str) -> Any:
    return client.post("/api/score", json=body, headers={**auth(rt), **headers})


SPAM = {"name": "SEO", "email": "seo@example.com", "message": "Page 1 on Google guaranteed! Free audit, SEO packages, "
        "guest post and backlinks. Unsubscribe anytime.", "received_at": "2026-11-20T10:00:00+01:00"}
COLD = {"name": "Tom Kalt", "email": "tom.kalt@example.com", "message": "Just curious what a small balcony solar kit "
        "might cost one day, no plans yet. Budget maybe 500 euro.", "received_at": "2026-11-20T11:00:00+01:00"}
EMAIL = ("From: Max Muster <max.muster@example.org>\nTo: anfrage@sonnenfeld-energie.example\n"
         "Subject: Waermepumpe\nMessage-ID: <abc-1@example.org>\nDate: Fri, 20 Nov 2026 10:00:00 +0100\n\n"
         "Guten Tag, wir moechten so schnell wie moeglich eine Waermepumpe. Budget ca. 30.000 Euro. "
         "Telefon 0151 5550 2222.\nMax Muster\n")


def test_score_needs_the_service_key(client: Any) -> None:
    assert client.post("/api/score", json={"channel": "form", "form": HOT_FORM}).status_code == 401


def test_score_hot_form_returns_route_fields_and_draft_without_crm_write(client: Any, rt: Runtime) -> None:
    r = score(client, rt, {"channel": "form", "form": HOT_FORM})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["route"] == "hot" and body["tier"] == "hot" and body["lead_id"]
    assert body["fields"]["email"] == "lena.beispiel@example.com"
    assert body["draft"]["id"] and body["draft"]["subject"] and body["draft"]["status"] == "pending_approval"
    assert body["crm_written_by"] == "n8n"
    assert rt.hubspot is not None and rt.hubspot.contacts == {}  # the API did NOT write: n8n owns the CRM writes
    assert not rt.settings.csv_path.exists()


def test_score_routes_spam_cold_and_duplicates(client: Any, rt: Runtime) -> None:
    assert score(client, rt, {"channel": "form", "form": SPAM}).json()["route"] == "junk"
    cold = score(client, rt, {"channel": "form", "form": COLD}).json()
    assert cold["route"] == "warm_or_cold" and cold["draft"] is None
    again = score(client, rt, {"channel": "form", "form": COLD}).json()
    assert again["route"] == "duplicate" and again["lead_id"] == cold["lead_id"]


def test_replay_of_a_scored_lead_returns_the_original_result_not_a_new_lead(client: Any, rt: Runtime) -> None:
    first = score(client, rt, {"channel": "form", "form": HOT_FORM}).json()
    replay = score(client, rt, {"channel": "form", "form": HOT_FORM, "replay": True}).json()
    assert replay["route"] == "hot" and replay["lead_id"] == first["lead_id"] and replay["duplicate"] is True
    assert replay["draft"]["id"] == first["draft"]["id"]
    assert len(client.get("/api/leads").json()) == 1


def test_score_email_from_raw_rfc822(client: Any, rt: Runtime) -> None:
    body = score(client, rt, {"channel": "email", "raw_email": EMAIL}).json()
    assert body["fields"]["email"] == "max.muster@example.org" and body["lead_id"]
    assert body["route"] in ("hot", "review", "warm_or_cold")


def test_score_rejects_bad_input(client: Any, rt: Runtime) -> None:
    assert score(client, rt, {"channel": "fax", "form": HOT_FORM}).status_code == 422
    assert score(client, rt, {"channel": "form"}).status_code == 422
    assert score(client, rt, {"channel": "email"}).status_code == 422


def test_n8n_dead_letter_is_stored_alerted_and_listed(client: Any, rt: Runtime) -> None:
    dl = {"workflow": "Lead automation", "execution_id": "123", "node": "HubSpot: upsert contact",
          "error": "Request failed with status code 401", "lead_id": "lead_x",
          "payload": {"channel": "form", "form": HOT_FORM}}
    assert client.post("/api/dead-letters/n8n", json=dl).status_code == 401
    r = client.post("/api/dead-letters/n8n", json=dl, headers=auth(rt))
    assert r.status_code == 200 and r.json()["id"].startswith("dl-")
    rows = client.get("/api/dead-letters").json()
    assert rows[0]["target"] == "n8n: HubSpot: upsert contact" and rows[0]["lead_id"] == "lead_x"
    assert rows[0]["payload"]["form"]["email"] == "lena.beispiel@example.com"
    assert any(a["kind"] == "n8n_failure" for a in client.get("/api/alerts").json())


def test_n8n_dead_letter_replay_resends_to_the_n8n_webhook(client: Any, rt: Runtime) -> None:
    sent: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append({"url": str(req.url), "body": req.content})
        return httpx.Response(200, json={"ok": True})

    dl = {"workflow": "w", "execution_id": "1", "node": "Google Sheets: append row", "error": "timeout",
          "lead_id": None, "payload": {"channel": "form", "form": HOT_FORM}}
    dl_id = client.post("/api/dead-letters/n8n", json=dl, headers=auth(rt)).json()["id"]
    # not configured: a clear refusal, nothing sent
    r = client.post(f"/api/dead-letters/{dl_id}/replay", json={})
    assert r.status_code == 409 and "LEAD_AGENT_N8N_REPLAY_URL" in r.json()["detail"]
    rt.n8n_replay.url = "http://n8n:5678/webhook/lead-form"
    rt.n8n_replay.client = httpx.Client(transport=httpx.MockTransport(handler))
    r = client.post(f"/api/dead-letters/{dl_id}/replay", json={})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert sent[0]["url"] == "http://n8n:5678/webhook/lead-form" and b"lena.beispiel" in sent[0]["body"]
    assert client.get("/api/dead-letters").json()[0]["status"] == "replayed"


def test_a_retry_of_the_same_n8n_execution_gets_the_real_route_not_duplicate(client: Any, rt: Runtime) -> None:
    first = score(client, rt, {"channel": "form", "form": HOT_FORM, "request_id": "exec-41"}).json()
    retry = score(client, rt, {"channel": "form", "form": HOT_FORM, "request_id": "exec-41"}).json()
    assert retry["route"] == "hot" and retry["lead_id"] == first["lead_id"] and retry["duplicate"] is True
    other = score(client, rt, {"channel": "form", "form": HOT_FORM, "request_id": "exec-42"}).json()
    assert other["route"] == "duplicate"  # a resent form in a NEW execution is still stopped
    assert len(client.get("/api/leads").json()) == 1


def test_a_message_whose_scoring_crashed_is_scored_again_on_retry(client: Any, rt: Runtime, monkeypatch: Any) -> None:
    real_run = rt.pipeline._run
    calls = {"n": 0}

    def flaky(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash")
        return real_run(*a, **kw)

    monkeypatch.setattr(rt.pipeline, "_run", flaky)
    body = {"channel": "form", "form": HOT_FORM, "request_id": "exec-7"}
    assert score(client, rt, body).status_code == 500
    again = score(client, rt, body)
    assert again.status_code == 200, again.text
    assert again.json()["route"] == "hot" and again.json()["duplicate"] is False


def test_an_n8n_dead_letter_is_replayed_only_once(client: Any, rt: Runtime) -> None:
    sent: list[bytes] = []
    rt.n8n_replay.url = "http://n8n:5678/webhook/lead-form"
    rt.n8n_replay.client = httpx.Client(transport=httpx.MockTransport(
        lambda req: (sent.append(req.content), httpx.Response(200))[1]))
    dl = {"workflow": "w", "execution_id": "9", "node": "Slack", "error": "x", "lead_id": None,
          "payload": {"channel": "form", "form": HOT_FORM, "replay": True}}
    dl_id = client.post("/api/dead-letters/n8n", json=dl, headers=auth(rt)).json()["id"]
    assert client.post(f"/api/dead-letters/{dl_id}/replay", json={}).json()["ok"] is True
    second = client.post(f"/api/dead-letters/{dl_id}/replay", json={}).json()
    assert second["error"] == "already replayed" and len(sent) == 1


def test_a_retried_form_without_received_at_is_not_scored_twice(client: Any, rt: Runtime) -> None:
    form = {k: v for k, v in HOT_FORM.items() if k != "received_at"}  # parse_form then stamps "now"
    first = score(client, rt, {"channel": "form", "form": form, "request_id": "exec-5:0"}).json()
    retry = score(client, rt, {"channel": "form", "form": form, "request_id": "exec-5:0"}).json()
    assert retry["lead_id"] == first["lead_id"] and retry["route"] == first["route"]
    assert len(client.get("/api/leads").json()) == 1


def test_two_items_of_one_n8n_execution_are_two_leads(client: Any, rt: Runtime) -> None:
    a = score(client, rt, {"channel": "form", "form": HOT_FORM, "request_id": "exec-6:0"})
    b = score(client, rt, {"channel": "form", "form": COLD, "request_id": "exec-6:1"})
    assert a.status_code == b.status_code == 200 and a.json()["lead_id"] != b.json()["lead_id"]


def test_a_dead_letter_replay_in_a_new_execution_returns_the_original_lead(client: Any, rt: Runtime) -> None:
    # what n8n sends: Normalise stamped received_at, so the replayed payload is byte-for-byte the same form
    form = {**{k: v for k, v in HOT_FORM.items() if k != "received_at"}, "received_at": "2026-12-03T09:00:00Z"}
    first = score(client, rt, {"channel": "form", "form": form, "request_id": "exec-10:0"}).json()
    replay = score(client, rt, {"channel": "form", "form": form, "replay": True, "request_id": "exec-11:0"}).json()
    assert replay["lead_id"] == first["lead_id"] and replay["route"] == "hot"
    assert len(client.get("/api/leads").json()) == 1


GOOGLE_ALERT = ("From: Google <no-reply@accounts.provider.example>\nTo: leads.test@example.com\nSubject: Security alert\n"
                "Message-ID: <alert-1@accounts.provider.example>\nDate: Thu, 03 Dec 2026 13:00:00 +0100\n\n"
                "A new sign-in on Windows. If this was you, you don't need to do anything. Budget 25.000 EUR.\n")


def test_mail_from_an_automated_sender_is_junk_without_a_model_call(client: Any, rt: Runtime, monkeypatch: Any) -> None:
    """Found in the n8n import test: Google's own no-reply mails in a fresh inbox became a warm and a cold lead."""
    called: list[str] = []
    monkeypatch.setattr("lead_agent.pipeline.model_extract", lambda *a, **k: called.append("model") or None)
    body = score(client, rt, {"channel": "email", "raw_email": GOOGLE_ALERT}).json()
    assert body["route"] == "junk" and body["draft"] is None and called == []
    assert client.get("/api/leads").json()[0]["intent"] == "spam"


def test_a_pipeline_failure_dead_letter_can_be_replayed(client: Any, rt: Runtime, monkeypatch: Any) -> None:
    """Found in the round-2 engineering critique: the replay of a pipeline dead letter returned HTTP 500, because the
    writer tried to read the {"message_id": ...} payload as a CRM record."""
    real_run = rt.pipeline._run
    calls = {"n": 0}

    def flaky(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash")
        return real_run(*a, **kw)

    sent: list[dict[str, Any]] = []
    rt.n8n_replay.url = "http://n8n:5678/webhook/lead-form"
    rt.n8n_replay.client = httpx.Client(transport=httpx.MockTransport(
        lambda req: (sent.append(json.loads(req.content)), httpx.Response(200))[1]))
    monkeypatch.setattr(rt.pipeline, "_run", flaky)
    assert score(client, rt, {"channel": "form", "form": HOT_FORM}).status_code == 500
    dl = client.get("/api/dead-letters").json()[0]
    assert dl["target"] == "pipeline" and dl["status"] == "open"
    r = client.post(f"/api/dead-letters/{dl['id']}/replay", json={})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["target"] == "pipeline" and r.json()["handed_to_n8n"] is True
    leads = client.get("/api/leads").json()
    assert len(leads) == 1 and leads[0]["tier"] == "hot"
    # it came in through n8n, so the API does not write it: it hands the original input back to n8n
    assert rt.hubspot is not None and rt.hubspot.contacts == {}
    assert sent == [{"channel": "form", "form": HOT_FORM, "replay": True}]
    rows = client.get("/api/dead-letters").json()
    assert [d["status"] for d in rows] == ["replayed"]  # the delivered hand-off leaves no dead letter behind
    again = client.post(f"/api/dead-letters/{dl['id']}/replay", json={}).json()
    assert again["ok"] is True and len(client.get("/api/leads").json()) == 1


def test_a_pipeline_replay_that_fails_again_stays_one_open_dead_letter(client: Any, rt: Runtime,
                                                                        monkeypatch: Any) -> None:
    def crash(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("still broken")

    monkeypatch.setattr(rt.pipeline, "_run", crash)
    assert score(client, rt, {"channel": "form", "form": HOT_FORM}).status_code == 500
    dl_id = client.get("/api/dead-letters").json()[0]["id"]
    r = client.post(f"/api/dead-letters/{dl_id}/replay", json={}).json()
    assert r["ok"] is False and "failed again" in r["error"]
    rows = client.get("/api/dead-letters").json()
    assert len(rows) == 1 and rows[0]["status"] == "open" and rows[0]["attempts"] == 2


NO_CONTACT = {"name": "Eva Ohnekontakt", "message": "Wir brauchen dringend eine Waermepumpe fuer unser Haus, Budget "
              "etwa 25.000 Euro, am liebsten noch diesen Monat.", "received_at": "2026-11-21T09:00:00+01:00"}


def test_a_lead_accepted_in_review_goes_back_through_n8n_not_the_api_writer(client: Any, rt: Runtime) -> None:
    """Round-2 critique: leads accepted from review were written by the API's own (mock) writer, so in the n8n setup
    they never reached HubSpot. Now n8n stays the only writer: the API re-sends the lead to the n8n webhook."""
    sent: list[dict[str, Any]] = []
    rt.n8n_replay.url = "http://n8n:5678/webhook/lead-form"
    rt.n8n_replay.client = httpx.Client(transport=httpx.MockTransport(
        lambda req: (sent.append(json.loads(req.content)), httpx.Response(200))[1]))
    first = score(client, rt, {"channel": "form", "form": NO_CONTACT}).json()
    assert first["route"] == "review"
    item = client.get("/api/review").json()[0]
    out = client.post(f"/api/review/{item['id']}/resolve",
                      json={"action": "accept", "fields": {"email": "eva.ohnekontakt@example.com"}}).json()
    assert out["crm"]["written_by"] == "n8n" and out["crm"]["handed_off"] is True
    assert client.get("/api/dead-letters").json() == []  # delivered: no dead letter left
    assert rt.hubspot is not None and rt.hubspot.contacts == {}  # the API did not write it
    assert sent == [{"channel": "form", "form": NO_CONTACT, "replay": True}]
    # what n8n then sends to /api/score: the same lead, now routed by its tier with the corrected email
    again = score(client, rt, {**sent[0], "request_id": "exec-99:0"}).json()
    assert again["lead_id"] == first["lead_id"] and again["route"] in ("hot", "warm_or_cold")
    assert again["fields"]["email"] == "eva.ohnekontakt@example.com"


def test_a_failed_review_hand_off_to_n8n_becomes_a_replayable_dead_letter(client: Any, rt: Runtime) -> None:
    rt.n8n_replay.url = "http://n8n:5678/webhook/lead-form"

    def down(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("n8n is down")

    rt.n8n_replay.client = httpx.Client(transport=httpx.MockTransport(down))
    score(client, rt, {"channel": "form", "form": NO_CONTACT})
    item = client.get("/api/review").json()[0]
    out = client.post(f"/api/review/{item['id']}/resolve",
                      json={"action": "accept", "fields": {"email": "eva.ohnekontakt@example.com"}}).json()
    assert out["crm"]["handed_off"] is False and out["crm"]["attempts"] == 3  # retried with backoff
    dl = client.get("/api/dead-letters").json()[0]
    assert dl["target"] == "n8n: review hand-off" and dl["payload"]["replay"] is True and dl["status"] == "open"
    assert "unreachable" in dl["error"]
    # n8n is back: the dead letter is replayed to it once
    rt.n8n_replay.client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200)))
    assert client.post(f"/api/dead-letters/{dl['id']}/replay", json={}).json()["ok"] is True
    assert client.get("/api/dead-letters").json()[0]["status"] == "replayed"


def test_a_lead_from_the_api_path_is_still_written_by_the_api_after_review(client: Any, rt: Runtime) -> None:
    client.post("/api/webhooks/form", json=NO_CONTACT)
    item = client.get("/api/review").json()[0]
    out = client.post(f"/api/review/{item['id']}/resolve",
                      json={"action": "accept", "fields": {"email": "eva.ohnekontakt@example.com"}}).json()
    assert "written_by" not in out["crm"] and rt.hubspot is not None and rt.hubspot.contacts


def test_a_pipeline_replay_of_an_n8n_lead_with_n8n_down_leaves_an_n8n_dead_letter(client: Any, rt: Runtime,
                                                                                   monkeypatch: Any) -> None:
    real_run, calls = rt.pipeline._run, {"n": 0}

    def flaky(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash")
        return real_run(*a, **kw)

    monkeypatch.setattr(rt.pipeline, "_run", flaky)
    score(client, rt, {"channel": "form", "form": HOT_FORM})
    dl_id = client.get("/api/dead-letters").json()[0]["id"]  # n8n's replay URL is not set: the hand-off fails
    r = client.post(f"/api/dead-letters/{dl_id}/replay", json={}).json()
    assert r["ok"] is False and "n8n" in r["error"]
    targets = {d["target"]: d["status"] for d in client.get("/api/dead-letters").json()}
    assert targets == {"pipeline": "replayed", "n8n: pipeline replay": "open"}


def test_who_writes_a_lead_survives_the_retention_purge(client: Any, rt: Runtime) -> None:
    from datetime import UTC, datetime, timedelta

    score(client, rt, {"channel": "form", "form": NO_CONTACT})
    message_id = client.get("/api/leads").json()[0]["message_id"]
    assert rt.store.purge_older_than(0, now=datetime.now(UTC) + timedelta(days=1)) == 1
    assert rt.pipeline.crm_writer_of(message_id) == "n8n"
    item = client.get("/api/review").json()[0]
    r = client.post(f"/api/review/{item['id']}/resolve",
                    json={"action": "accept", "fields": {"email": "eva.ohnekontakt@example.com"}})
    # n8n writes this lead, but its input is gone: refuse instead of letting the API write it
    assert r.status_code == 409 and "retention" in r.json()["detail"]
    assert rt.hubspot is not None and rt.hubspot.contacts == {}


def test_a_lead_whose_writer_is_unknown_is_not_written_by_the_api(client: Any, rt: Runtime) -> None:
    score(client, rt, {"channel": "form", "form": NO_CONTACT})
    message_id = client.get("/api/leads").json()[0]["message_id"]
    rt.store.update("messages", "id", message_id, meta={})  # stored before the writer was recorded
    item = client.get("/api/review").json()[0]
    r = client.post(f"/api/review/{item['id']}/resolve",
                    json={"action": "accept", "fields": {"email": "eva.ohnekontakt@example.com"}})
    assert r.status_code == 409 and rt.hubspot is not None and rt.hubspot.contacts == {}


def test_a_dead_letter_being_replayed_cannot_be_replayed_again(client: Any, rt: Runtime, monkeypatch: Any) -> None:
    monkeypatch.setattr(rt.pipeline, "_run", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("crash")))
    score(client, rt, {"channel": "form", "form": HOT_FORM})
    dl_id = client.get("/api/dead-letters").json()[0]["id"]
    rt.store.update("dead_letters", "id", dl_id, status="replaying")  # a first click is still running
    r = client.post(f"/api/dead-letters/{dl_id}/replay", json={})
    assert r.status_code == 409 and "already being replayed" in r.json()["detail"]


def test_a_successful_retry_closes_the_pipeline_dead_letter(client: Any, rt: Runtime, monkeypatch: Any) -> None:
    real_run, calls = rt.pipeline._run, {"n": 0}

    def flaky(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated crash")
        return real_run(*a, **kw)

    monkeypatch.setattr(rt.pipeline, "_run", flaky)
    body = {"channel": "form", "form": HOT_FORM, "request_id": "exec-8:0"}
    assert score(client, rt, body).status_code == 500
    assert score(client, rt, {**body, "request_id": "exec-9:0"}).status_code == 200  # n8n's next try
    assert [d["status"] for d in client.get("/api/dead-letters").json()] == ["replayed"]


def test_a_lead_where_the_rules_give_another_tier_shows_the_flag(client: Any, rt: Runtime, monkeypatch: Any) -> None:
    import lead_agent.pipeline as pl

    real = pl.qualify
    calls = {"n": 0}

    def second_call_says_cold(fields: Any, rules: Any) -> Any:  # 1st: the agent's fields; 2nd: the rules' fields
        calls["n"] += 1
        return ("cold", ["test"]) if calls["n"] == 2 else real(fields, rules)

    monkeypatch.setattr(pl, "qualify", second_call_says_cold)
    lead_id = score(client, rt, {"channel": "form", "form": HOT_FORM}).json()["lead_id"]
    issues = client.get(f"/api/leads/{lead_id}").json()["lead"]["issues"]
    assert "rules baseline disagrees on the tier (rules: cold)" in issues
