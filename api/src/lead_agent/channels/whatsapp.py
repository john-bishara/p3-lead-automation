"""WhatsApp Business (Meta Cloud API) webhook. The signature in X-Hub-Signature-256 is an HMAC-SHA256 of the RAW
request body with the app secret; it is checked before the JSON is parsed. Duplicate deliveries (Meta retries
webhooks) are caught downstream by the idempotency key channel + wamid.

`simulate_payload` builds the same payload shape as Meta sends, so the demo and the tests run without a Meta
account."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC, datetime
from typing import Any

from ..models import InboundMessage


def sign_payload(raw_body: bytes, app_secret: str) -> str:
    return "sha256=" + hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()


def verify_signature(raw_body: bytes, header_value: str | None, app_secret: str) -> bool:
    if not header_value or not header_value.startswith("sha256=") or not app_secret:
        return False
    return hmac.compare_digest(sign_payload(raw_body, app_secret), header_value.strip())


def parse_webhook(payload: dict[str, Any]) -> list[InboundMessage]:
    """Text messages only; delivery/read status callbacks and media are ignored (returned list is empty)."""
    out: list[InboundMessage] = []
    for entry in payload.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            names = {c.get("wa_id"): (c.get("profile") or {}).get("name", "") for c in value.get("contacts") or []}
            for m in value.get("messages") or []:
                if m.get("type") != "text":
                    continue
                wa_id = str(m.get("from", ""))
                ts = m.get("timestamp")
                received = (datetime.fromtimestamp(int(ts), UTC).isoformat(timespec="seconds")
                            if str(ts or "").isdigit() else "")
                out.append(InboundMessage(
                    channel="whatsapp",
                    external_id=str(m.get("id", "")),
                    received_at=received,
                    text=str((m.get("text") or {}).get("body", ""))[:10_000],
                    sender_name=names.get(wa_id) or None,
                    sender_phone="+" + wa_id if wa_id.isdigit() else None,
                    raw=json.dumps(m, ensure_ascii=False),
                ))
    return out


def simulate_payload(wa_id: str, profile_name: str, message_id: str, text: str, received_at: str,
                     phone_number_id: str = "100000000000001") -> dict[str, Any]:
    ts = int(datetime.fromisoformat(received_at).timestamp())
    return {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "WHATSAPP_BUSINESS_ACCOUNT_ID",
            "changes": [{
                "field": "messages",
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "4969555000000", "phone_number_id": phone_number_id},
                    "contacts": [{"profile": {"name": profile_name}, "wa_id": wa_id}],
                    "messages": [{"from": wa_id, "id": message_id, "timestamp": str(ts), "type": "text",
                                  "text": {"body": text}}],
                },
            }],
        }],
    }
