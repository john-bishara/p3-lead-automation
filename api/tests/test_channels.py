"""Channel adapters: website form, email (RFC 822 + IMAP-style folder mailbox), WhatsApp webhook."""

from __future__ import annotations

import json
from pathlib import Path

from conftest import dev_item

from lead_agent.channels import (
    FolderMailbox,
    parse_eml,
    parse_form,
    parse_webhook,
    sign_payload,
    simulate_payload,
    verify_signature,
)
from lead_agent.normalize import strip_quoted_history

RAW = (
    "From: Max Muster <max@example.com>\nTo: anfrage@sonnenfeld-energie.example\nSubject: PV\n"
    "Date: Tue, 10 Nov 2026 10:00:00 +0100\nMessage-ID: <abc@example.com>\nMIME-Version: 1.0\n"
    "Content-Type: text/plain; charset=utf-8\n\nHallo, wir wollen PV.\n\nVon meinem iPhone gesendet\n\n"
    "Am 09.11.2026 um 09:12 schrieb Jonas Weber <jonas.weber@sonnenfeld-energie.example>:\n> alter Text\n> mehr\n"
)


def test_form_keeps_fields_and_uses_submission_id_as_idempotency_handle() -> None:
    m = parse_form({"name": "A B", "email": "a@example.com", "message": "Hi", "submission_id": "sub-1"})
    assert m.channel == "form" and m.external_id == "sub-1" and m.form_fields["email"] == "a@example.com"
    m2 = parse_form({"name": "A B", "message": "Hi", "received_at": "2026-11-01T10:00:00+01:00"})
    m3 = parse_form({"name": "A B", "message": "Hi", "received_at": "2026-11-01T10:00:00+01:00"})
    assert m2.external_id == m3.external_id  # content hash: a re-posted identical form is the same submission


def test_eml_strips_reply_history_and_mobile_footer() -> None:
    m = parse_eml(RAW)
    assert m.external_id == "<abc@example.com>" and m.sender_email == "max@example.com"
    assert "alter Text" not in m.text and "iPhone" not in m.text and "wir wollen PV" in m.text


def test_forwarded_block_is_kept() -> None:
    m = parse_eml(dev_item("dev-040")["email"]["raw"])
    assert "Renate Peters" in m.text and "renate.peters@example.org" in m.text


def test_strip_keeps_lines_when_attribution_is_not_followed_by_quotes() -> None:
    assert "danach" in strip_quoted_history("On Mon wrote something wrote:\ndanach normaler Text")


def test_folder_mailbox_returns_only_unseen(tmp_path: Path) -> None:
    box = FolderMailbox(tmp_path / "mbox")
    box.deliver("a", RAW)
    first = box.fetch_unseen(set())
    assert len(first) == 1
    assert box.fetch_unseen({first[0].external_id}) == []


def test_whatsapp_signature_checks_raw_bytes() -> None:
    raw = json.dumps(simulate_payload("4915155500001", "Anna", "wamid.X1", "Hallo", "2026-11-20T10:00:00+01:00"))
    body = raw.encode()
    sig = sign_payload(body, "s3cret")
    assert verify_signature(body, sig, "s3cret")
    assert not verify_signature(body + b" ", sig, "s3cret")  # tampered body
    assert not verify_signature(body, sig, "other")  # wrong secret
    assert not verify_signature(body, None, "s3cret") and not verify_signature(body, "md5=abc", "s3cret")


def test_whatsapp_parse_text_only_and_status_callbacks_ignored() -> None:
    payload = simulate_payload("4915155500001", "Anna", "wamid.X1", "Hallo", "2026-11-20T10:00:00+01:00")
    msgs = parse_webhook(payload)
    assert len(msgs) == 1 and msgs[0].sender_phone == "+4915155500001" and msgs[0].external_id == "wamid.X1"
    status = {"entry": [{"changes": [{"value": {"statuses": [{"id": "wamid.X1", "status": "read"}]}}]}]}
    assert parse_webhook(status) == []
    image = json.loads(json.dumps(payload))
    image["entry"][0]["changes"][0]["value"]["messages"][0]["type"] = "image"
    assert parse_webhook(image) == []
