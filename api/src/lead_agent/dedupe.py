"""Contact de-duplication against the CRM's existing contacts and against earlier inbound messages.

Order: exact email, then exact phone (E.164), then name + company. A name-only match is never merged
automatically: it is reported as ambiguous and the lead goes to human review."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .models import LeadFields
from .normalize import fold

_LEGAL = re.compile(r"\b(gmbh|ag|ug|kg|ohg|gbr|ek|ltd|llc|inc|se)\b\.?")


def norm_name(value: str | None) -> str:
    return " ".join(re.findall(r"[a-z]+", fold(value or "")))


def norm_company(value: str | None) -> str:
    return " ".join(_LEGAL.sub(" ", norm_name(value)).split())


# Indexed columns on the leads table, so a new message is compared only with earlier leads that share an email,
# a phone number or a full name, not with every lead ever stored (that made ingest O(N) per message, O(N^2) overall).
LEAD_MATCH_COLUMNS = ("match_email", "match_phone", "match_name")


def match_keys(fields: dict[str, Any]) -> dict[str, str | None]:
    """The values find_match compares, in the form it compares them."""
    email, phone, name = fields.get("email"), fields.get("phone"), norm_name(fields.get("name"))
    return {"match_email": str(email).lower() if email else None, "match_phone": phone or None,
            "match_name": name if len(name.split()) >= 2 else None}


@dataclass
class Match:
    target: str | None  # contact id ("C-001") or earlier message id
    method: str  # email | phone | name+company | name-only (ambiguous) | none
    ambiguous: bool = False


def find_match(fields: LeadFields, contacts: list[dict[str, Any]]) -> Match:
    """`contacts`: dicts with id, name, company, email, phone (CRM contacts first, then earlier messages)."""
    if fields.email:
        for c in contacts:
            if c.get("email") and str(c["email"]).lower() == fields.email:
                return Match(c["id"], "email")
    if fields.phone:
        for c in contacts:
            if c.get("phone") and c["phone"] == fields.phone:
                return Match(c["id"], "phone")
    name = norm_name(fields.name)
    if name and len(name.split()) >= 2:
        same_name = [c for c in contacts if norm_name(c.get("name")) == name]
        company = norm_company(fields.company)
        if company:
            for c in same_name:
                if norm_company(c.get("company")) == company:
                    return Match(c["id"], "name+company")
        if same_name:
            return Match(same_name[0]["id"], "name-only (ambiguous)", ambiguous=True)
    return Match(None, "none")
