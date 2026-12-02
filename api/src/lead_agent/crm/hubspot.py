"""HubSpot CRM adapter (CRM v3 contacts API shape) and an in-process mock of that API.

The adapter is plain HTTP via httpx. In this repo it is ONLY ever wired to `MockHubSpot` (an httpx.MockTransport),
so no request can reach api.hubapi.com: `HubSpotAdapter.for_mock()` is the only constructor the app uses, and the
default base URL is a reserved `.invalid` host. Connecting a real portal needs a HubSpot private-app token and the
custom contact properties below (see docs/ARCHITECTURE.md, "Going live").

Custom contact properties assumed on the portal: lead_tier, lead_tier_reasons, lead_need, lead_budget_eur,
lead_timeline, lead_urgency, lead_source_channel, lead_agent_id."""

from __future__ import annotations

import json
import threading
from typing import Any

import httpx

from ..reliability import PermanentError, RetryableError, classify_http
from .base import CrmRecord

MOCK_BASE_URL = "https://hubspot-mock.invalid"


def _split_name(name: str | None) -> tuple[str, str]:
    if not name:
        return "", ""
    first, _, last = name.strip().rpartition(" ")
    return (first, last) if first else (last, "")


def to_properties(record: CrmRecord) -> dict[str, str]:
    first, last = _split_name(record.name)
    props = {
        "firstname": first, "lastname": last, "email": record.email or "", "phone": record.phone or "",
        "company": record.company or "", "hs_lead_status": "NEW", "lifecyclestage": "lead",
        "lead_tier": record.tier, "lead_tier_reasons": record.tier_reasons, "lead_need": record.need or "",
        "lead_budget_eur": "" if record.budget_eur is None else str(record.budget_eur),
        "lead_timeline": record.timeline, "lead_urgency": record.urgency, "lead_source_channel": record.channel,
        "lead_agent_id": record.lead_id,
    }
    return {k: v for k, v in props.items() if v != ""}


class HubSpotAdapter:
    name = "hubspot"

    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    @classmethod
    def for_mock(cls, mock: MockHubSpot) -> HubSpotAdapter:
        return cls(httpx.Client(base_url=MOCK_BASE_URL, transport=httpx.MockTransport(mock.handle), timeout=5,
                                headers={"Authorization": "Bearer mock-token-not-real"}))

    def _post(self, path: str, body: dict[str, Any], idem_key: str) -> httpx.Response:
        try:
            resp = self.client.post(path, json=body, headers={"Idempotency-Key": idem_key})
        except httpx.TimeoutException as exc:
            raise RetryableError(f"timeout ({type(exc).__name__})") from exc
        except httpx.TransportError as exc:
            raise RetryableError(f"transport error ({type(exc).__name__})") from exc
        classify_http(resp)
        return resp

    def _find(self, record: CrmRecord, idem_key: str) -> str | None:
        for prop, value in (("lead_agent_id", record.lead_id), ("email", record.email), ("phone", record.phone)):
            if not value:
                continue
            body = {"filterGroups": [{"filters": [{"propertyName": prop, "operator": "EQ", "value": value}]}],
                    "limit": 1}
            results = self._post("/crm/v3/objects/contacts/search", body, idem_key).json().get("results") or []
            if results:
                return str(results[0]["id"])
        return None

    def upsert(self, record: CrmRecord, idem_key: str) -> str:
        """Search (agent id, email, phone) -> PATCH existing or POST new. Searching by our own lead id first makes a
        retried create safe even when the first create succeeded but its response was lost."""
        if not (record.email or record.phone):
            raise PermanentError("HubSpot contact needs an email or a phone number")
        existing = self._find(record, idem_key)
        props = {"properties": to_properties(record)}
        if existing:
            try:
                resp = self.client.patch(f"/crm/v3/objects/contacts/{existing}", json=props)
            except httpx.TransportError as exc:
                raise RetryableError(f"transport error ({type(exc).__name__})") from exc
            classify_http(resp)
            return existing
        return str(self._post("/crm/v3/objects/contacts", props, idem_key).json()["id"])


class MockHubSpot:
    """In-memory stand-in for HubSpot's CRM v3 contacts endpoints, with failure injection:
    `fail_next(429, 500, ...)` makes the next requests fail with those statuses; `outage = True` fails every
    request with 503; `drop_response_after_create = True` simulates a lost response after a successful create."""

    def __init__(self) -> None:
        self.contacts: dict[str, dict[str, str]] = {}
        self.requests: list[tuple[str, str]] = []
        self._queue: list[int] = []
        self.outage = False
        self.drop_response_after_create = False
        self._next = 1000
        self._lock = threading.Lock()

    def fail_next(self, *statuses: int) -> None:
        with self._lock:
            self._queue.extend(statuses)

    def handle(self, request: httpx.Request) -> httpx.Response:
        with self._lock:
            self.requests.append((request.method, request.url.path))
            if self.outage:
                return httpx.Response(503, json={"message": "Service Unavailable (simulated outage)"})
            if self._queue:
                status = self._queue.pop(0)
                headers = {"Retry-After": "0"} if status == 429 else {}
                return httpx.Response(status, json={"message": f"simulated {status}"}, headers=headers)
            if not request.headers.get("Authorization", "").startswith("Bearer "):
                return httpx.Response(401, json={"message": "missing token"})
            path = request.url.path
            body = json.loads(request.content or b"{}")
            if request.method == "POST" and path == "/crm/v3/objects/contacts/search":
                f = body["filterGroups"][0]["filters"][0]
                hits = [{"id": cid, "properties": p} for cid, p in self.contacts.items()
                        if p.get(f["propertyName"]) == f["value"]]
                return httpx.Response(200, json={"total": len(hits), "results": hits[:1]})
            if request.method == "POST" and path == "/crm/v3/objects/contacts":
                props = body.get("properties") or {}
                if props.get("email") and any(p.get("email") == props["email"] for p in self.contacts.values()):
                    return httpx.Response(409, json={"message": "Contact already exists"})
                cid = str(self._next)
                self._next += 1
                self.contacts[cid] = dict(props)
                if self.drop_response_after_create:
                    self.drop_response_after_create = False
                    return httpx.Response(504, json={"message": "gateway timeout after create (simulated)"})
                return httpx.Response(201, json={"id": cid, "properties": props})
            if request.method == "PATCH" and path.startswith("/crm/v3/objects/contacts/"):
                cid = path.rsplit("/", 1)[-1]
                if cid not in self.contacts:
                    return httpx.Response(404, json={"message": "not found"})
                self.contacts[cid].update(body.get("properties") or {})
                return httpx.Response(200, json={"id": cid, "properties": self.contacts[cid]})
            return httpx.Response(404, json={"message": "unknown endpoint"})
