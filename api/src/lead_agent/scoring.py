"""Deterministic qualification (hot / warm / cold + human-readable reasons) from VALIDATED fields only."""

from __future__ import annotations

from .config import ScoringRules
from .models import LeadFields


def qualify(fields: LeadFields, rules: ScoringRules) -> tuple[str, list[str]]:
    reasons: list[str] = []
    cold = []
    if fields.need in (None, "other"):
        cold.append("no product need we sell")
    if fields.timeline == "6_plus_months":
        cold.append("timeline 6+ months")
    if fields.budget_eur is not None and fields.budget_eur < rules.cold_budget_eur:
        cold.append(f"budget below €{rules.cold_budget_eur:,}".replace(",", "."))
    if fields.urgency == "low":
        cold.append("low urgency (researching)")
    if cold:
        return "cold", cold
    soon = fields.timeline in rules.hot_timelines
    big = fields.budget_eur is not None and fields.budget_eur >= rules.hot_budget_eur
    urgent = fields.urgency == "high"
    if soon and (big or urgent):
        reasons.append(f"timeline {fields.timeline.replace('_', ' ')}")
        if big:
            reasons.append(f"budget ≥ €{rules.hot_budget_eur:,}".replace(",", "."))
        if urgent:
            reasons.append("high urgency")
        return "hot", reasons
    if not soon:
        reasons.append("timeline not within 3 months" if fields.timeline != "unknown" else "timeline unknown")
    if not (big or urgent):
        reasons.append("budget unknown or below hot threshold, not urgent")
    return "warm", reasons
