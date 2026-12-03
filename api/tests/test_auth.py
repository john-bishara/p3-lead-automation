"""Login for people, the service key for n8n: every route that reads personal data or changes something needs one."""

from __future__ import annotations

import re
from typing import Any

from conftest import HOT_FORM
from fastapi.routing import APIRoute

from lead_agent.auth import (
    DEMO_PASSWORD,
    DEMO_USER,
    User,
    hash_password,
    issue_session,
    parse_users,
    read_session,
    verify_password,
)
from lead_agent.runtime import Runtime

PUBLIC = {("GET", "/api/health"), ("POST", "/api/webhooks/form"), ("GET", "/api/webhooks/whatsapp"),
          ("POST", "/api/webhooks/whatsapp"), ("POST", "/api/login")}


def concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x-1", path)


def test_every_non_public_route_refuses_an_anonymous_caller(anon: Any) -> None:
    routes = [(m, r.path) for r in anon.app.routes if isinstance(r, APIRoute) and r.path.startswith("/api/")
              for m in r.methods]
    checked = 0
    for method, path in routes:
        if (method, path) in PUBLIC:
            continue
        r = anon.request(method, concrete(path), json={} if method == "POST" else None)
        assert r.status_code == 401, (method, path, r.status_code)
        checked += 1
    assert checked >= 18  # leads, review, drafts, dead letters, audit, demo, score, ...


def test_personal_data_needs_a_login(anon: Any, client: Any) -> None:
    client.post("/api/webhooks/form", json=HOT_FORM)  # the public web form still works without a login
    assert anon.get("/api/leads").status_code == 401
    assert client.get("/api/leads").status_code == 200 and len(client.get("/api/leads").json()) == 1


def test_wrong_password_and_unknown_user_are_refused_the_same_way(anon: Any, rt: Runtime) -> None:
    a = anon.post("/api/login", json={"username": DEMO_USER, "password": "wrong"})
    b = anon.post("/api/login", json={"username": "nobody", "password": "wrong"})
    assert a.status_code == b.status_code == 401 and a.json() == b.json()
    assert rt.store.one("SELECT COUNT(*) AS n FROM audit WHERE event = 'login_failed'")["n"] == 2


def test_the_actor_comes_from_the_session_not_from_a_header(client: Any, rt: Runtime) -> None:
    draft_id = client.post("/api/webhooks/form", json=HOT_FORM).json()["draft_id"]
    r = client.post(f"/api/drafts/{draft_id}/reject", json={}, headers={"x-reviewer": "the CEO"})
    assert r.status_code == 200
    row = rt.store.one("SELECT actor FROM audit WHERE event LIKE '%reject%' ORDER BY seq DESC LIMIT 1")
    assert row is not None and row["actor"] == DEMO_USER


def test_n8n_key_cannot_read_personal_data_and_a_session_cannot_score(client: Any, anon: Any, rt: Runtime) -> None:
    key = {"Authorization": f"Bearer {rt.settings.reviewer_key}"}
    assert anon.get("/api/leads", headers=key).status_code == 403
    assert client.post("/api/score", json={"channel": "form", "form": HOT_FORM}).status_code == 401


def test_a_reviewer_cannot_load_demo_data_or_fake_an_outage(settings: Any, rt: Runtime) -> None:
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from lead_agent.app import create_app

    users = f"rita:reviewer:{hash_password('pw-rita', salt='a')},ada:admin:{hash_password('pw-ada', salt='b')}"
    app = create_app(replace(settings, users_spec=users), rt)
    c = TestClient(app)
    tok = c.post("/api/login", json={"username": "rita", "password": "pw-rita"}).json()["token"]
    h = {"Authorization": f"Session {tok}"}
    assert c.get("/api/leads", headers=h).status_code == 200
    assert c.post("/api/demo/crm-outage", json={"on": True}, headers=h).status_code == 403
    assert c.post("/api/login", json={"username": DEMO_USER, "password": DEMO_PASSWORD}).status_code == 401


def test_session_tokens_are_signed_expire_and_follow_the_user() -> None:
    users = {"rita": User("rita", "reviewer", hash_password("pw", salt="s"))}
    token, _ = issue_session("secret", users["rita"], now=1000.0, ttl=60)
    assert read_session("secret", token, users, now=1010.0) is not None
    assert read_session("secret", token, users, now=1061.0) is None  # expired
    assert read_session("other-secret", token, users, now=1010.0) is None  # forged
    body = token.split(".")[1]
    assert read_session("secret", token.replace(body, body[:-2] + "AA"), users, now=1010.0) is None  # tampered
    assert read_session("secret", token, {}, now=1010.0) is None  # user removed
    admin = {"rita": User("rita", "admin", users["rita"].password_hash)}
    assert read_session("secret", token, admin, now=1010.0) is None  # role changed since the login


def test_password_hashes_and_user_lists() -> None:
    h = hash_password("correct horse")
    assert h.startswith("pbkdf2_sha256$") and verify_password("correct horse", h)
    assert not verify_password("wrong", h) and not verify_password("x", "garbage")
    assert parse_users(f"ops:admin:{h}")["ops"].role == "admin"
    for bad in ("ops:boss:" + h, "ops:admin:plaintext", "ops"):
        try:
            parse_users(bad)
        except ValueError:
            continue
        raise AssertionError(bad)


def guess(t: object, name: str) -> int:
    """One wrong-password attempt; returns the wait the throttle asked for (0 = the guess was checked)."""
    wait = t.begin(name)  # type: ignore[attr-defined]
    if not wait:
        t.end(name, ok=False)  # type: ignore[attr-defined]
    return int(wait)


def test_repeated_wrong_passwords_lock_the_name_then_clear_on_success() -> None:
    from lead_agent.auth import MAX_FAILURES, LoginThrottle

    now = [1000.0]
    t = LoginThrottle(clock=lambda: now[0])
    for _ in range(MAX_FAILURES - 1):
        assert guess(t, "Rita") == 0  # four wrong guesses: still allowed
    assert guess(t, "rita") == 0 and t.retry_after("RITA") == 30  # the fifth locks the name (any case)
    assert guess(t, "rita") == 30  # locked: the password is not even checked
    now[0] += 31
    assert guess(t, "rita") == 0 and t.retry_after("rita") == 60  # each further failure doubles the lock
    assert t.retry_after("ada") == 0  # other names are not affected
    assert t.begin("rita") == 60
    now[0] += 61
    assert t.begin("rita") == 0
    t.end("rita", ok=True)  # the right password clears everything
    assert t.retry_after("rita") == 0 and guess(t, "rita") == 0


def test_steady_guessing_reaches_the_15_minute_lock_and_stays_slow() -> None:
    from lead_agent.auth import MAX_LOCK_SECONDS, LoginThrottle

    now = [0.0]
    t = LoginThrottle(clock=lambda: now[0])
    checked, longest = 0, 0
    while now[0] < 3 * 3600:  # three hours of guessing as fast as the throttle allows
        wait = guess(t, "rita")
        checked += wait == 0
        longest = max(longest, t.retry_after("rita"))
        now[0] += max(wait, 1)
    assert longest == MAX_LOCK_SECONDS
    assert checked <= 20  # 5 free guesses, then the doubling locks, then one guess per 15 minutes


def test_waiting_out_the_lock_between_bursts_does_not_reset_the_count() -> None:
    from lead_agent.auth import MAX_FAILURES, LoginThrottle

    now = [0.0]
    t = LoginThrottle(clock=lambda: now[0])
    checked = 0
    while now[0] < 3 * 3600:  # bursts of 5 guesses, then wait just past the longest lock and the old window
        for _ in range(MAX_FAILURES):
            checked += guess(t, "rita") == 0
        now[0] += 901
    assert checked <= 20


def test_failures_are_forgiven_after_a_quiet_day() -> None:
    from lead_agent.auth import FORGIVE_AFTER_SECONDS, MAX_FAILURES, LoginThrottle

    now = [0.0]
    t = LoginThrottle(clock=lambda: now[0])
    for _ in range(MAX_FAILURES):
        guess(t, "rita")
    now[0] += 30 + FORGIVE_AFTER_SECONDS + 1
    assert guess(t, "rita") == 0 and t.retry_after("rita") == 0  # a fresh count, no lock after one miss


def test_only_one_password_check_per_name_runs_at_a_time() -> None:
    from lead_agent.auth import LoginThrottle

    t = LoginThrottle(clock=lambda: 0.0)
    assert t.begin("rita") == 0
    assert t.begin("rita") == 1  # a parallel request for the same name waits
    assert t.begin("ada") == 0  # other names are independent
    t.end("rita", ok=False)
    assert t.begin("rita") == 0


def test_the_api_answers_429_while_a_name_is_locked_and_never_logs_the_typed_name(anon: Any, rt: Runtime) -> None:
    from lead_agent.auth import MAX_FAILURES

    for _ in range(MAX_FAILURES):
        assert anon.post("/api/login", json={"username": DEMO_USER, "password": "wrong"}).status_code == 401
    r = anon.post("/api/login", json={"username": DEMO_USER, "password": DEMO_PASSWORD})
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0  # even the right password waits
    rows = rt.store.query("SELECT event, details FROM audit WHERE event IN ('login_failed', 'login_throttled')")
    assert {row["event"] for row in rows} == {"login_failed", "login_throttled"}
    assert all(f"\"{DEMO_USER}\"" not in row["details"] for row in rows)


def test_anonymous_refusals_are_not_audited_but_role_refusals_are(anon: Any, rt: Runtime) -> None:
    before = rt.store.one("SELECT COUNT(*) AS n FROM audit")["n"]
    for _ in range(5):
        assert anon.get("/api/leads").status_code == 401
    assert rt.store.one("SELECT COUNT(*) AS n FROM audit")["n"] == before
    assert anon.get("/api/leads", headers={"Authorization": f"Bearer {rt.settings.reviewer_key}"}).status_code == 403
    row = rt.store.one("SELECT actor FROM audit WHERE event = 'forbidden_request_refused'")
    assert row is not None and row["actor"] == "n8n"


def test_logout_is_recorded_and_the_api_publishes_no_route_list(client: Any, anon: Any, rt: Runtime) -> None:
    assert client.post("/api/logout", json={}).status_code == 200
    assert rt.store.one("SELECT actor FROM audit WHERE event = 'logout'")["actor"] == DEMO_USER
    assert anon.post("/api/logout", json={}).status_code == 401
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert anon.get(path).status_code == 404


def test_a_non_ascii_session_signature_is_refused_not_an_error() -> None:
    users = {"rita": User("rita", "reviewer", hash_password("pw", salt="s"))}
    token, _ = issue_session("secret", users["rita"])
    v, body, _sig = token.split(".")
    assert read_session("secret", f"{v}.{body}.ü", users) is None


def test_user_lists_must_not_be_empty() -> None:
    try:
        parse_users(" , ")
    except ValueError:
        return
    raise AssertionError("empty LEAD_AGENT_USERS accepted")
