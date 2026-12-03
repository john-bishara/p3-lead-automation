"""B2B layer: fit score (mocked enrichment), territory round-robin, speed-to-lead escalation, client configs."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from conftest import HOT_FORM

from lead_agent.b2b import (
    MockEnrichment,
    assign_owner,
    escalate_slow_hot_leads,
    fit_score,
    is_public_domain,
    load_client,
    route_owner,
)
from lead_agent.config import PROJECT_ROOT
from lead_agent.models import LeadFields
from lead_agent.runtime import Runtime, build_runtime, ingest
from lead_agent.store import Store

B2B = load_client(PROJECT_ROOT / "config" / "clients" / "b2b-commercial.yaml", PROJECT_ROOT)
SOLAR = load_client(PROJECT_ROOT / "config" / "clients" / "solar-residential.yaml", PROJECT_ROOT)
ENRICH = MockEnrichment(B2B.enrichment_file)


def test_a_mid_sized_business_buyer_in_the_area_fits_and_a_private_buyer_does_not() -> None:
    business = fit_score(LeadFields(email="einkauf@gessner-holzbau.example", phone="+4961319999"), None, B2B, ENRICH)
    assert business.score == 100 and business.band == "high" and business.employees == 35
    private = fit_score(LeadFields(email="anna@example.com", phone="+4961319999"), None, B2B, ENRICH)
    assert private.band == "low" and "private email address (example.com)" in private.reasons
    too_big = fit_score(LeadFields(email="x@wolff-gruppe.example", phone="+4930111"), None, B2B, ENRICH)
    assert too_big.score == 50 and any("outside the target band" in r for r in too_big.reasons)
    abroad = fit_score(LeadFields(email="x@gessner-holzbau.example", phone="+33140000000"), None, B2B, ENRICH)
    assert abroad.country == "FR" and abroad.score == 80


def test_enrichment_never_looks_up_internal_or_ip_hosts() -> None:
    for bad in ("localhost", "127.0.0.1", "[::1]", "10.0.0.5", "metadata.internal", "printer.local", "intranet"):
        assert not is_public_domain(bad), bad
    assert is_public_domain("gessner-holzbau.example") and is_public_domain("example.com")
    assert ENRICH.company("169.254.169.254") is None


def test_owners_rotate_inside_a_territory_and_unknown_places_go_to_the_fallback(tmp_path: Path) -> None:
    store = Store(tmp_path / "db.sqlite")
    picks = [route_owner(store, B2B, "DE", "65428") for _ in range(4)]
    assert picks == [("de-south-west", "Mara Schulz"), ("de-south-west", "Tom Becker")] * 2
    assert route_owner(store, B2B, "DE", "10115") == ("de-other", "Jonas Weber")
    assert route_owner(store, B2B, "CH", None) == ("austria-switzerland", "Nina Gruber")
    assert route_owner(store, B2B, None, None) == ("fallback", "Inside sales queue")
    assert assign_owner(store, "de-other", ("Jonas Weber", "Lea Hartmann")) == "Lea Hartmann"  # counter persisted


def test_a_lead_gets_a_fit_score_and_an_owner_but_its_tier_and_route_do_not_change(client: Any, rt: Runtime) -> None:
    out = client.post("/api/webhooks/form", json=HOT_FORM).json()
    lead = rt.store.one("SELECT tier, fit_band, owner, territory FROM leads WHERE id = ?", (out["lead_id"],))
    assert lead["tier"] == "hot" and out["status"] != "review"
    assert lead["fit_band"] == "low"  # a household (example.com stands in for a private mail provider)
    assert lead["territory"] == "rhein-main-ost" and lead["owner"] == "Jonas Weber"  # PLZ 60311


def test_hubspot_gets_the_fit_and_owner_properties_only_with_custom_properties() -> None:
    from lead_agent.crm.base import CrmRecord
    from lead_agent.crm.hubspot import to_properties

    r = CrmRecord("lead-1", "Ida Test", "Gessner Holzbau", "i@gessner-holzbau.example", None, "heat_pump", None,
                  "asap", "high", "hot", "", "form", "2026-12-03", None, fit_score=100, fit_band="high",
                  owner="Mara Schulz")
    assert to_properties(r)["lead_fit_score"] == "100" and to_properties(r)["lead_owner_name"] == "Mara Schulz"
    assert "lead_fit_score" not in to_properties(r, custom=False)


def test_a_hot_lead_waiting_too_long_is_escalated_once_with_its_owner(rt: Runtime) -> None:
    from lead_agent.channels import parse_form

    out = ingest(rt, parse_form(HOT_FORM))
    assert out["tier"] == "hot" and out["draft_id"]
    soon = datetime.now(UTC) + timedelta(minutes=5)
    assert escalate_slow_hot_leads(rt.store, rt.alerts, 15, now=soon) == []
    late = datetime.now(UTC) + timedelta(minutes=16)
    assert escalate_slow_hot_leads(rt.store, rt.alerts, 15, now=late) == [out["lead_id"]]
    assert escalate_slow_hot_leads(rt.store, rt.alerts, 15, now=late) == []  # only once
    alert = rt.store.one("SELECT message FROM alerts WHERE kind = 'speed_to_lead'")
    assert alert is not None and "Jonas Weber" in alert["message"]


def test_an_approved_reply_is_not_escalated(client: Any, rt: Runtime) -> None:
    out = client.post("/api/webhooks/form", json=HOT_FORM).json()
    token = client.post(f"/api/drafts/{out['draft_id']}/approval-token", json={}).json()["token"]
    assert client.post(f"/api/drafts/{out['draft_id']}/approve", json={"token": token}).status_code == 200
    assert escalate_slow_hot_leads(rt.store, rt.alerts, 15, now=datetime.now(UTC) + timedelta(hours=1)) == []


def test_the_b2b_client_is_selected_by_name_and_bad_names_are_refused(settings: Any) -> None:
    rt = build_runtime(replace(settings, client="b2b-commercial"), sleep=lambda _s: None)
    assert rt.pipeline.client.label.startswith("Sonnenfeld Gewerbe")
    for bad in ("../secrets", "nope"):
        with pytest.raises(ValueError, match="client"):
            replace(settings, client=bad).client_config()


def test_client_files_are_checked(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yaml"
    bad.write_text("name: bad\nfit: {weights: {business_email: 50, country: 30, size: 30}}\n"
                   "routing: {fallback_owners: [a]}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="add up to 100"):
        load_client(bad, tmp_path)
    assert SOLAR.speed_to_lead_minutes == 15

    for body, msg in (("name: other\n", "'name' must be"),
                      ("name: bad\nfit: {weights: {business_email: 40, country: 30, size: 30, typo: 0}}\n", "unknown"),
                      ("name: bad\nfit: {weights: {business_email: 110, country: -40, size: 30}}\n"
                       "routing: {fallback_owners: [a]}\n", "negative"),
                      ("name: bad\nfit: {bands: {high: 30, medium: 60}}\nrouting: {fallback_owners: [a]}\n", "bands"),
                      ("name: bad\nrouting: {fallback_owners: [a], territories: [{name: t}]}\n", "malformed")):
        bad.write_text(body, encoding="utf-8")
        with pytest.raises(ValueError, match=msg):
            load_client(bad, tmp_path)


def test_a_non_public_email_domain_gets_no_business_points_and_a_spaced_postcode_counts() -> None:
    fit = fit_score(LeadFields(email="a@localhost"), " 60311", B2B, ENRICH)
    assert "business email" not in " ".join(fit.reasons) and fit.country == "DE"


def test_upgrading_an_old_database_does_not_escalate_its_old_leads(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with Store(db).tx() as con:  # make the database look like one from before the B2B columns
        con.execute("ALTER TABLE leads DROP COLUMN escalated_at")
        con.execute("INSERT INTO leads (id, message_id, run_id, fields, tier, crm_status, created_at) VALUES "
                    "('old', 'm-old', 'r', '{}', 'hot', 'written', '2020-01-01T00:00:00+00:00')")
        con.execute("INSERT INTO drafts (id, lead_id, body, content_hash, status, created_at) VALUES "
                    "('d-old', 'old', 'b', 'h', 'pending_approval', '2020-01-01T00:00:00+00:00')")
    store = Store(db)
    assert escalate_slow_hot_leads(store, _Alerts(), 15) == []


class _Alerts:
    def __init__(self, fail: bool = False) -> None:
        self.fail, self.sent = fail, 0

    def raise_alert(self, *_a: Any) -> None:
        if self.fail:
            raise RuntimeError("webhook down")
        self.sent += 1


def test_a_failed_escalation_alert_is_retried_on_the_next_check(rt: Runtime) -> None:
    from lead_agent.channels import parse_form

    out = ingest(rt, parse_form(HOT_FORM))
    late = datetime.now(UTC) + timedelta(minutes=16)
    assert escalate_slow_hot_leads(rt.store, _Alerts(fail=True), 15, now=late) == []
    assert rt.store.one("SELECT 1 FROM audit WHERE event = 'speed_to_lead_alert_failed'") is not None
    assert escalate_slow_hot_leads(rt.store, _Alerts(), 15, now=late) == [out["lead_id"]]
