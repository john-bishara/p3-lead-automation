"""Loads the synthetic evaluation / demo dataset (fixtures/dataset/<split>/) and turns each item into the payload
its real channel would deliver, so every message goes through the same channel adapter as live traffic."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .channels import parse_eml, parse_form, parse_webhook, simulate_payload
from .models import InboundMessage

SPLITS = ("dev", "heldout", "gen")


def load_messages(fixtures_dir: Path, split: str) -> list[dict[str, Any]]:
    if split not in SPLITS:
        raise ValueError(f"unknown split {split!r}")
    data = json.loads((fixtures_dir / "dataset" / split / "messages.json").read_text(encoding="utf-8"))
    return list(data)


def load_labels(fixtures_dir: Path, split: str) -> dict[str, dict[str, Any]]:
    if split not in SPLITS:
        raise ValueError(f"unknown split {split!r}")
    return dict(json.loads((fixtures_dir / "dataset" / split / "labels.json").read_text(encoding="utf-8")))


def load_contacts(fixtures_dir: Path) -> list[dict[str, Any]]:
    return list(json.loads((fixtures_dir / "crm_seed" / "contacts.json").read_text(encoding="utf-8")))


def form_payload(item: dict[str, Any]) -> dict[str, Any]:
    return {**item["form"], "submission_id": item["id"], "received_at": item["received_at"]}


def whatsapp_payload(item: dict[str, Any]) -> dict[str, Any]:
    w = item["whatsapp"]
    return simulate_payload(w["wa_id"], w.get("profile_name", ""), w["message_id"], w["text"], item["received_at"])


def to_inbound(item: dict[str, Any]) -> InboundMessage:
    """Channel-native parse of one dataset item (no signature check here; the API path does that)."""
    if item["channel"] == "form":
        msg = parse_form(form_payload(item))
    elif item["channel"] == "email":
        msg = parse_eml(item["email"]["raw"])
    else:
        msgs = parse_webhook(whatsapp_payload(item))
        assert len(msgs) == 1
        msg = msgs[0]
    msg.received_at = item["received_at"]  # keep the local (+01:00) timestamp the dataset was written against
    return msg
