"""Website contact form, posted to POST /api/webhooks/form (directly or via n8n)."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from ..models import InboundMessage

FORM_KEYS = ("name", "email", "phone", "company", "postcode", "message")
MAX_FIELD = 5000


def parse_form(payload: dict[str, Any]) -> InboundMessage:
    """Form fields are kept as typed (wrong fields included); the extractor decides what they mean.
    `submission_id` is the idempotency handle; without one, the content hash is used."""
    fields = {k: str(payload.get(k) or "")[:MAX_FIELD] for k in FORM_KEYS}
    received = str(payload.get("received_at") or datetime.now(UTC).isoformat(timespec="seconds"))
    sub_id = str(payload.get("submission_id") or "")
    if not sub_id:
        canon = json.dumps({**fields, "received_at": received}, sort_keys=True, ensure_ascii=False)
        sub_id = "form-" + hashlib.sha256(canon.encode("utf-8")).hexdigest()[:20]
    return InboundMessage(
        channel="form",
        external_id=sub_id,
        received_at=received,
        text=fields["message"].strip(),
        sender_name=fields["name"] or None,
        sender_email=fields["email"] or None,
        sender_phone=fields["phone"] or None,
        form_fields={k: v for k, v in fields.items() if k != "message"},
        raw=json.dumps(payload, ensure_ascii=False, sort_keys=True),
    )
