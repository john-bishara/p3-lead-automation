"""B2B lead handling on top of the tier: fit score, owner by territory (round-robin), speed-to-lead escalation.

The tier (hot / warm / cold) says how ready the person is to buy, from what they wrote. The fit score says how well
the buyer matches the client's target customers: business email domain, country, company size. They are kept
apart on purpose: fit never changes the tier or the routing, so the measured tier accuracy stays comparable.

Company size comes from an enrichment lookup. Here it is MOCKED: a local fixture keyed by email domain, no network.
A real enrichment API would be called with the domain only after `is_public_domain` (no IPs, localhost or internal
names, so a crafted email address cannot make the server call an internal host).

Business settings (free-mail domains, target countries, size band, territories and owners, the speed-to-lead
limit) live in config/clients/<client>.yaml, selected with LEAD_AGENT_CLIENT."""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from .models import LeadFields
from .store import Store, now_iso


@dataclass(frozen=True)
class Territory:
    name: str
    owners: tuple[str, ...]
    countries: tuple[str, ...] = ()
    postcode_prefixes: tuple[str, ...] = ()  # German PLZ prefixes; empty = the whole country


@dataclass(frozen=True)
class ClientConfig:
    name: str
    label: str
    free_mail_domains: frozenset[str]
    target_countries: tuple[str, ...]
    size_min: int
    size_max: int
    fit_high: int
    fit_medium: int
    territories: tuple[Territory, ...]
    fallback_owners: tuple[str, ...]
    speed_to_lead_minutes: int
    enrichment_file: Path | None = None
    weights: dict[str, int] = field(default_factory=lambda: {"business_email": 40, "country": 30, "size": 30})


def load_client(path: Path, root: Path) -> ClientConfig:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    fit = raw.get("fit", {})
    routing = raw.get("routing", {})
    enrichment = fit.get("enrichment_file")
    cfg = ClientConfig(
        name=str(raw["name"]), label=str(raw.get("label", raw["name"])),
        free_mail_domains=frozenset(d.lower() for d in fit.get("free_mail_domains", [])),
        target_countries=tuple(fit.get("target_countries", [])),
        size_min=int(fit.get("company_size", {}).get("min", 0)),
        size_max=int(fit.get("company_size", {}).get("max", 10**9)),
        fit_high=int(fit.get("bands", {}).get("high", 70)), fit_medium=int(fit.get("bands", {}).get("medium", 40)),
        territories=tuple(Territory(str(t["name"]), tuple(t["owners"]), tuple(t.get("countries", [])),
                                    tuple(str(p) for p in t.get("postcode_prefixes", [])))
                          for t in routing.get("territories", [])),
        fallback_owners=tuple(routing.get("fallback_owners", [])),
        speed_to_lead_minutes=int(raw.get("speed_to_lead_minutes", 15)),
        enrichment_file=root / enrichment if enrichment else None,
        weights={**{"business_email": 40, "country": 30, "size": 30}, **fit.get("weights", {})},
    )
    if not cfg.fallback_owners or any(not t.owners for t in cfg.territories):
        raise ValueError(f"{path.name}: every territory and the fallback need at least one owner")
    if sum(cfg.weights.values()) != 100:
        raise ValueError(f"{path.name}: fit weights must add up to 100")
    return cfg


# ------------------------------------------------------------------------------------------- enrichment
_HOSTNAME = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9-]{1,62}$")
_INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home", ".corp", ".intranet")


def is_public_domain(domain: str) -> bool:
    """Only a public-looking host name may ever be sent to an enrichment service (SSRF guard)."""
    d = domain.strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(d.strip("[]"))
        return False  # an IP literal, public or not
    except ValueError:
        pass
    return bool(_HOSTNAME.match(d)) and d != "localhost" and not d.endswith(_INTERNAL_SUFFIXES)


def email_domain(email: str | None) -> str | None:
    if not email or "@" not in email:
        return None
    return email.rsplit("@", 1)[1].strip().lower() or None


class MockEnrichment:
    """Company size by email domain from a local fixture. Never calls the network."""

    def __init__(self, path: Path | None) -> None:
        self._table: dict[str, dict[str, Any]] = (
            json.loads(path.read_text(encoding="utf-8")) if path and path.exists() else {})

    def company(self, domain: str) -> dict[str, Any] | None:
        if not is_public_domain(domain):
            return None
        return self._table.get(domain)


# ------------------------------------------------------------------------------------------- fit score
_PHONE_COUNTRY = {"+49": "DE", "+43": "AT", "+41": "CH", "+31": "NL", "+33": "FR", "+44": "GB", "+1": "US"}
_TLD_COUNTRY = {"de": "DE", "at": "AT", "ch": "CH", "nl": "NL", "fr": "FR", "uk": "GB"}


def country_of(fields: LeadFields, postcode: str | None) -> str | None:
    for prefix, country in sorted(_PHONE_COUNTRY.items(), key=lambda kv: -len(kv[0])):
        if fields.phone and fields.phone.startswith(prefix):
            return country
    domain = email_domain(fields.email)
    if domain and domain.rsplit(".", 1)[-1] in _TLD_COUNTRY:
        return _TLD_COUNTRY[domain.rsplit(".", 1)[-1]]
    if postcode and re.fullmatch(r"\d{5}", postcode):
        return "DE"  # the web form is the client's German site; a 5-digit postcode is a German PLZ
    return None


@dataclass
class Fit:
    score: int
    band: str  # high | medium | low
    reasons: list[str]
    country: str | None
    employees: int | None


def fit_score(fields: LeadFields, postcode: str | None, cfg: ClientConfig, enrichment: MockEnrichment) -> Fit:
    w, score, reasons = cfg.weights, 0, []
    domain = email_domain(fields.email)
    if domain is None:
        reasons.append("no email address")
    elif domain in cfg.free_mail_domains:
        reasons.append(f"private email address ({domain})")
    else:
        score += w["business_email"]
        reasons.append(f"business email domain ({domain})")
    country = country_of(fields, postcode)
    if country and country in cfg.target_countries:
        score += w["country"]
        reasons.append(f"country in the sales area ({country})")
    else:
        reasons.append(f"country {country or 'unknown'} is outside the sales area"
                       if country else "country unknown")
    company = enrichment.company(domain) if domain and domain not in cfg.free_mail_domains else None
    employees = int(company["employees"]) if company and "employees" in company else None
    if employees is None:
        reasons.append("company size unknown (no enrichment record)")
    elif cfg.size_min <= employees <= cfg.size_max:
        score += w["size"]
        reasons.append(f"{employees} employees: in the target band {cfg.size_min}-{cfg.size_max}")
    else:
        reasons.append(f"{employees} employees: outside the target band {cfg.size_min}-{cfg.size_max}")
    band = "high" if score >= cfg.fit_high else "medium" if score >= cfg.fit_medium else "low"
    return Fit(score, band, reasons, country, employees)


# --------------------------------------------------------------------------------------- owner routing
def pick_territory(country: str | None, postcode: str | None, cfg: ClientConfig) -> Territory | None:
    for t in cfg.territories:
        if t.countries and country not in t.countries:
            continue
        if t.postcode_prefixes and not (postcode and postcode.startswith(t.postcode_prefixes)):
            continue
        return t
    return None


def assign_owner(store: Store, territory: str, owners: tuple[str, ...]) -> str:
    """Round-robin inside a territory. The counter lives in the database and moves in one statement, so two
    workers never hand the same turn out twice."""
    with store.tx() as c:
        c.execute("INSERT OR IGNORE INTO owner_rotation (territory, turns) VALUES (?, 0)", (territory,))
        row = c.execute("UPDATE owner_rotation SET turns = turns + 1 WHERE territory = ? RETURNING turns",
                        (territory,)).fetchone()
    return owners[(int(row[0]) - 1) % len(owners)]


def route_owner(store: Store, cfg: ClientConfig, country: str | None, postcode: str | None) -> tuple[str, str]:
    t = pick_territory(country, postcode, cfg)
    if t is None:
        return "fallback", assign_owner(store, "fallback", cfg.fallback_owners)
    return t.name, assign_owner(store, t.name, t.owners)


# ------------------------------------------------------------------------------------------ speed to lead
def slow_hot_leads(store: Store, minutes: int, now: datetime | None = None) -> list[dict[str, Any]]:
    """Hot leads whose reply is still waiting for approval after `minutes`, not escalated yet."""
    cutoff = ((now or datetime.now(UTC)) - timedelta(minutes=minutes)).isoformat(timespec="seconds")
    return store.query(
        "SELECT l.id, l.owner, l.created_at FROM leads l WHERE l.tier = 'hot' AND l.escalated_at IS NULL "
        "AND l.created_at <= ? AND EXISTS (SELECT 1 FROM drafts d WHERE d.lead_id = l.id "
        "AND d.status = 'pending_approval') "
        "AND NOT EXISTS (SELECT 1 FROM review_queue r WHERE r.lead_id = l.id AND r.status = 'open')", (cutoff,))


def escalate_slow_hot_leads(store: Store, alerts: Any, minutes: int, now: datetime | None = None) -> list[str]:
    """Raise one alert per hot lead that waited too long (speed to lead), naming its owner. Runs in the worker."""
    done = []
    for lead in slow_hot_leads(store, minutes, now):
        with store.tx() as c:  # claim it first, so two workers never alert twice
            claimed = c.execute("UPDATE leads SET escalated_at = ? WHERE id = ? AND escalated_at IS NULL",
                                (now_iso(), lead["id"])).rowcount
        if claimed:
            alerts.raise_alert("warning", "speed_to_lead",
                               f"hot lead {lead['id']} has waited over {minutes} min for a reply "
                               f"(owner: {lead['owner'] or 'unassigned'})")
            store.audit("speed_to_lead_escalated", {"lead_id": lead["id"], "owner": lead["owner"]})
            done.append(lead["id"])
    return done
