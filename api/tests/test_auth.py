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
