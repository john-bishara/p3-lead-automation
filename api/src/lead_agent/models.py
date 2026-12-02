"""Data shapes. `LeadFields` / `ModelExtraction` are the STRICT schema a model answer must satisfy."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Channel = Literal["form", "email", "whatsapp"]
Need = Literal["solar_pv", "heat_pump", "battery_storage", "ev_charger", "service_repair", "other"]
Timeline = Literal["asap", "1_3_months", "3_6_months", "6_plus_months", "unknown"]
Urgency = Literal["high", "medium", "low"]
Intent = Literal["sales_inquiry", "spam", "support", "job_application", "other"]
Language = Literal["en", "de", "other"]
Tier = Literal["hot", "warm", "cold"]

FIELD_NAMES = ("name", "company", "email", "phone", "need", "budget_eur", "timeline", "urgency")


class LeadFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str | None = Field(default=None, max_length=120)
    company: str | None = Field(default=None, max_length=160)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    need: Need | None = None
    budget_eur: int | None = Field(default=None, ge=0, le=10_000_000)
    timeline: Timeline = "unknown"
    urgency: Urgency = "medium"


class ModelExtraction(BaseModel):
    """What the model must return (JSON only). Anything else, or a missing key, fails validation."""

    model_config = ConfigDict(extra="forbid", strict=True)

    intent: Intent
    language: Language
    injection_suspected: bool
    confidence: float = Field(ge=0.0, le=1.0)
    fields: LeadFields


@dataclass
class InboundMessage:
    """One normalised inbound message, whatever channel it came from."""

    channel: str
    external_id: str
    received_at: str
    text: str  # body as the lead wrote it (quoted reply history removed, forwards kept)
    sender_name: str | None = None
    sender_email: str | None = None
    sender_phone: str | None = None
    subject: str | None = None
    form_fields: dict[str, str] = field(default_factory=dict)
    raw: str = ""  # original payload as received (stored, subject to retention)

    def evidence_text(self) -> str:
        """Everything a field value may legitimately come from: headers, form fields, wa_id, body."""
        parts = [self.sender_name or "", self.sender_email or "", self.sender_phone or "", self.subject or ""]
        parts += [f"{v}" for v in self.form_fields.values()]
        parts.append(self.text)
        return "\n".join(p for p in parts if p)

    def metadata_lines(self) -> list[str]:
        lines = [f"channel: {self.channel}", f"received_at: {self.received_at}"]
        if self.channel == "email":
            lines.append(f"from_header: {self.sender_name or ''} <{self.sender_email or ''}>")
            lines.append(f"subject: {self.subject or ''}")
        elif self.channel == "whatsapp":
            lines.append(f"whatsapp_sender_phone: {self.sender_phone or ''}")
            lines.append(f"whatsapp_profile_name: {self.sender_name or ''}")
        else:
            for key in ("name", "email", "phone", "company", "postcode"):
                lines.append(f"form_{key}: {self.form_fields.get(key, '')}")
        return lines


@dataclass
class Extraction:
    fields: LeadFields
    intent: str
    language: str
    injection_suspected: bool
    confidence: float
    source: str  # "rules" | "model: ..." | "none: ..."
    issues: list[str] = field(default_factory=list)  # validation / grounding problems
    usage: dict[str, int] = field(default_factory=dict)
    est_cost_usd: float = 0.0
    model_latency_ms: int = 0
