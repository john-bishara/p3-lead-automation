"""Real HubSpot and Google Sheets clients (same adapter interface as the mocks), selected by env vars.
No network: every HTTP call goes to an httpx.MockTransport that plays the real API's responses."""

from __future__ import annotations

import base64
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from lead_agent.auth import hash_password
from lead_agent.config import RetryPolicy, Settings, load_settings
from lead_agent.crm import CrmRecord, CrmWriter, HubSpotAdapter, MockHubSpot, SheetsCsvAdapter
from lead_agent.crm.sheets_google import GoogleSheetsAdapter, ServiceAccountTokens
from lead_agent.reliability import Alerts, PermanentError, RetryableError, call_with_retry
from lead_agent.runtime import build_runtime
from lead_agent.store import Store

REC = CrmRecord(lead_id="lead_1", name="Lena Beispiel", company=None, email="lena.beispiel@example.com",
                phone=None, need="solar_pv", budget_eur=20000, timeline="1_3_months", urgency="high", tier="hot",
                tier_reasons="budget; timeline", channel="form", received_at="2026-11-20T10:00:00+01:00",
                existing_contact_id=None)
POLICY = RetryPolicy(max_attempts=3, base_delay_s=0.0, max_delay_s=0.0)


def fake_token() -> str:
    return "test-token-" + "0" * 8  # built at run time; not a real credential


# ------------------------------------------------------------------------------------------------ HubSpot
def hubspot(handler: Any, custom: bool = False) -> HubSpotAdapter:
    return HubSpotAdapter.for_live(fake_token(), custom_properties=custom, transport=httpx.MockTransport(handler))


def test_live_hubspot_creates_contact_with_standard_properties_only() -> None:
    seen: list[tuple[str, str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content or b"{}")
        seen.append((req.method, req.url.path, body))
        assert req.headers["Authorization"] == f"Bearer {fake_token()}"
        assert req.url.host == "api.hubapi.com"
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json={"total": 0, "results": []})
        return httpx.Response(201, json={"id": "501"})

    assert hubspot(handler).upsert(REC, "k") == "501"
    searched = [b["filterGroups"][0]["filters"][0]["propertyName"] for m, p, b in seen if p.endswith("/search")]
    assert searched == ["email"]  # no search on a custom property that a fresh portal does not have
    created = seen[-1][2]["properties"]
    assert created["email"] == REC.email and "lead_tier" not in created


def test_live_hubspot_with_custom_properties_searches_by_agent_id_first() -> None:
    paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content or b"{}")
        if req.url.path.endswith("/search"):
            paths.append(body["filterGroups"][0]["filters"][0]["propertyName"])
            return httpx.Response(200, json={"results": [{"id": "77"}]})
        assert req.method == "PATCH" and body["properties"]["lead_tier"] == "hot"
        return httpx.Response(200, json={"id": "77"})

    assert hubspot(handler, custom=True).upsert(REC, "k") == "77"
    assert paths == ["lead_agent_id"]


def test_live_hubspot_401_is_a_clear_permanent_error() -> None:
    adapter = hubspot(lambda req: httpx.Response(401, json={"message": "Authentication credentials not found"}))
    with pytest.raises(PermanentError, match="HubSpot rejected the private-app token"):
        adapter.upsert(REC, "k")


def test_live_hubspot_429_and_timeout_are_retried_then_succeed() -> None:
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, json={"message": "rate limit"})
        if calls["n"] == 2:
            raise httpx.ReadTimeout("slow", request=req)
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json={"results": []})
        return httpx.Response(201, json={"id": "9"})

    out = call_with_retry(lambda: hubspot(handler).upsert(REC, "k"), RetryPolicy(4, 0.0, 0.0), sleep=lambda _s: None)
    assert out.ok and out.value == "9" and out.attempts == 3


def test_live_hubspot_timeout_alone_is_retryable() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("down", request=req)

    with pytest.raises(RetryableError, match="timeout"):
        hubspot(handler).upsert(REC, "k")


# ---------------------------------------------------------------------------------------- Google Sheets
@pytest.fixture(scope="module")
def sa_info() -> dict[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption()).decode()
    return {"client_email": "lead-agent@test-project.iam.gserviceaccount.test", "private_key": pem,
            "token_uri": "https://oauth2.googleapis.com/token"}


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class FakeGoogle:
    """Token endpoint + Sheets values API with a single tab."""

    def __init__(self, sa: dict[str, str]) -> None:
        self.sa = sa
        self.rows: list[list[str]] = []
        self.token_calls = 0
        self.fail: list[Any] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        if self.fail:
            f = self.fail.pop(0)
            if isinstance(f, int):
                return httpx.Response(f, json={"error": {"message": f"simulated {f}"}})
            raise f(req)
        if req.url.host == "oauth2.googleapis.com":
            self.token_calls += 1
            form = dict(x.split("=", 1) for x in req.content.decode().split("&"))
            header, claims, sig = form["assertion"].split(".")
            key = serialization.load_pem_private_key(self.sa["private_key"].encode(), None)
            key.public_key().verify(_b64d(sig), f"{header}.{claims}".encode(),  # type: ignore[union-attr,call-arg]
                                    padding.PKCS1v15(), hashes.SHA256())  # type: ignore[arg-type]
            c = json.loads(_b64d(claims))
            assert c["scope"] == "https://www.googleapis.com/auth/spreadsheets" and c["iss"] == self.sa["client_email"]
            return httpx.Response(200, json={"access_token": "ya29.test", "expires_in": 3600})
        assert req.headers["Authorization"] == "Bearer ya29.test"
        if req.method == "GET":
            return httpx.Response(200, json={"values": [[r[0]] for r in self.rows]} if self.rows else {})
        values = json.loads(req.content)["values"]
        assert req.url.params["valueInputOption"] == "RAW"
        self.rows += values
        return httpx.Response(200, json={"updates": {"updatedRange": f"Leads!A{len(self.rows)}:O{len(self.rows)}"}})


def sheets(fake: FakeGoogle, sa: dict[str, str]) -> GoogleSheetsAdapter:
    client = httpx.Client(transport=httpx.MockTransport(fake), timeout=5)
    return GoogleSheetsAdapter("sheet123", "Leads!A:O", ServiceAccountTokens(sa, client), client)


def test_sheets_appends_header_then_row_and_is_idempotent(sa_info: dict[str, str]) -> None:
    fake = FakeGoogle(sa_info)
    adapter = sheets(fake, sa_info)
    ref = adapter.upsert(REC, "idem-1")
    assert fake.rows[0][0] == "idempotency_key" and fake.rows[1][0] == "idem-1" and "Leads!A2" in ref
    assert adapter.upsert(REC, "idem-1") == "row-2"  # already there: not appended again
    assert len(fake.rows) == 2 and fake.token_calls == 1  # access token cached


def test_sheets_403_explains_sharing(sa_info: dict[str, str]) -> None:
    fake = FakeGoogle(sa_info)
    adapter = sheets(fake, sa_info)
    adapter.tokens.get()
    fake.fail = [403]
    with pytest.raises(PermanentError, match="share the sheet with lead-agent@"):
        adapter.upsert(REC, "k")


def test_sheets_429_and_timeouts_are_retryable_and_writer_retries(sa_info: dict[str, str], tmp_path: Path) -> None:
    fake = FakeGoogle(sa_info)
    adapter = sheets(fake, sa_info)
    fake.fail = [429, httpx.ReadTimeout]
    store = Store(tmp_path / "db.sqlite3")
    writer = CrmWriter(store, [adapter], POLICY, Alerts(store), sleep=lambda _s: None)
    res = writer.write(REC)
    assert res[0].ok and res[0].attempts == 3


def test_sheets_bad_service_account_key_is_permanent(sa_info: dict[str, str]) -> None:
    fake = FakeGoogle(sa_info)
    adapter = sheets(fake, sa_info)
    fake.fail = [400]
    with pytest.raises(PermanentError, match="Google token request failed"):
        adapter.upsert(REC, "k")


# ----------------------------------------------------------------------------------------- selection
def own_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEAD_AGENT_APPROVAL_SECRET", "test-" + "a" * 24)
    monkeypatch.setenv("LEAD_AGENT_REVIEWER_KEY", "test-" + "b" * 24)
    monkeypatch.setenv("LEAD_AGENT_USERS", "ops:admin:" + hash_password("test-password", salt="s"))
    monkeypatch.setenv("LEAD_AGENT_PSEUDONYM_SALT", "test-" + "c" * 24)


def test_live_backends_refuse_the_public_demo_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEAD_AGENT_APPROVAL_SECRET", raising=False)
    monkeypatch.setenv("LEAD_AGENT_REVIEWER_KEY", "")
    monkeypatch.setenv("LEAD_AGENT_SHEETS", "live")
    with pytest.raises(ValueError, match="demo values are public"):
        load_settings()
    own_secrets(monkeypatch)
    assert load_settings().sheets_backend == "live"


def test_live_backends_refuse_the_public_demo_login(monkeypatch: pytest.MonkeyPatch) -> None:
    own_secrets(monkeypatch)
    monkeypatch.setenv("LEAD_AGENT_USERS", "")
    monkeypatch.setenv("LEAD_AGENT_SHEETS", "live")
    with pytest.raises(ValueError, match="LEAD_AGENT_USERS"):
        load_settings()


def test_mocks_stay_the_default(settings: Settings) -> None:
    rt = build_runtime(settings)
    assert isinstance(rt.hubspot, MockHubSpot)
    assert isinstance(rt.writer.adapters["sheets"], SheetsCsvAdapter)


def test_env_selects_live_clients(monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
                                  sa_info: dict[str, str]) -> None:
    sa_file = tmp_path / "sa.json"
    sa_file.write_text(json.dumps(sa_info), encoding="utf-8")
    own_secrets(monkeypatch)
    monkeypatch.setenv("LEAD_AGENT_HUBSPOT", "live")
    monkeypatch.setenv("LEAD_AGENT_HUBSPOT_TOKEN", fake_token())
    monkeypatch.setenv("LEAD_AGENT_SHEETS", "live")
    monkeypatch.setenv("LEAD_AGENT_SHEETS_ID", "sheet123")
    monkeypatch.setenv("LEAD_AGENT_GOOGLE_SA_FILE", str(sa_file))
    s = replace(load_settings(), data_dir=tmp_path / "data")
    rt = build_runtime(s)
    assert rt.hubspot is None
    assert isinstance(rt.writer.adapters["hubspot"], HubSpotAdapter)
    assert isinstance(rt.writer.adapters["sheets"], GoogleSheetsAdapter)


def test_live_without_credentials_fails_at_startup_with_a_clear_message(monkeypatch: pytest.MonkeyPatch,
                                                                         tmp_path: Path) -> None:
    own_secrets(monkeypatch)
    monkeypatch.setenv("LEAD_AGENT_HUBSPOT", "live")
    monkeypatch.delenv("LEAD_AGENT_HUBSPOT_TOKEN", raising=False)
    with pytest.raises(ValueError, match="LEAD_AGENT_HUBSPOT_TOKEN"):
        build_runtime(replace(load_settings(), data_dir=tmp_path / "d"))
    monkeypatch.setenv("LEAD_AGENT_HUBSPOT", "bogus")
    with pytest.raises(ValueError, match="LEAD_AGENT_HUBSPOT"):
        load_settings()


@pytest.mark.parametrize("status", [500, 502, 503])
def test_live_hubspot_5xx_is_retried_then_succeeds(status: int) -> None:
    calls = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(status, json={"message": "server error"})
        if req.url.path.endswith("/search"):
            return httpx.Response(200, json={"results": []})
        return httpx.Response(201, json={"id": "9"})

    out = call_with_retry(lambda: hubspot(handler).upsert(REC, "k"), RetryPolicy(4, 0.0, 0.0), sleep=lambda _s: None)
    assert out.ok and out.value == "9" and out.attempts == 2


@pytest.mark.parametrize("status", [500, 503])
def test_sheets_5xx_is_retried_by_the_writer(sa_info: dict[str, str], tmp_path: Path, status: int) -> None:
    fake = FakeGoogle(sa_info)
    adapter = sheets(fake, sa_info)
    fake.fail = [status]
    store = Store(tmp_path / "db.sqlite3")
    writer = CrmWriter(store, [adapter], POLICY, Alerts(store), sleep=lambda _s: None)
    res = writer.write(REC)
    assert res[0].ok and res[0].attempts == 2


def test_own_users_refuse_the_public_demo_secrets_even_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    own_secrets(monkeypatch)
    monkeypatch.setenv("LEAD_AGENT_APPROVAL_SECRET", "")  # falls back to the public demo secret
    with pytest.raises(ValueError, match="LEAD_AGENT_USERS is set"):
        load_settings()


def test_own_users_refuse_the_public_demo_pseudonym_salt(monkeypatch: pytest.MonkeyPatch) -> None:
    own_secrets(monkeypatch)
    monkeypatch.setenv("LEAD_AGENT_PSEUDONYM_SALT", "")  # empty counts as unset
    with pytest.raises(ValueError, match="LEAD_AGENT_PSEUDONYM_SALT"):
        load_settings()
