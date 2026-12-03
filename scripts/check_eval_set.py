"""Checks a dataset split against docs/LABELLING_GUIDELINE.md, independently of the generator and of the pipeline's
scoring code. Run before freezing a split, and in the tests:

    uv run --project api python scripts/check_eval_set.py gen

Checks: every item has a label and parses through its channel adapter; the tier is recomputed from the gold fields
with the guideline's rule; the review reason is recomputed with the guideline's order; a duplicate comes after its
original; message ids, email Message-IDs and WhatsApp ids are unique.
Two review reasons (contradictory budgets, ambiguous contact match) are facts of the text: they are taken from the
label, not recomputed. Prints the problems; exit code 1 if there are any."""

from __future__ import annotations

import re
import sys
from typing import Any

from lead_agent.config import load_settings
from lead_agent.dataset import load_labels, load_messages, to_inbound


def guideline_tier(f: dict[str, Any]) -> str:
    """The guideline's rule, written out again here (not imported from scoring.py)."""
    budget = f["budget_eur"]
    if f["need"] in (None, "other") or f["timeline"] == "6_plus_months" or (budget is not None and budget < 3000) \
            or f["urgency"] == "low":
        return "cold"
    if f["timeline"] in ("asap", "1_3_months") and ((budget or 0) >= 10000 or f["urgency"] == "high"):
        return "hot"
    return "warm"


def guideline_review(v: dict[str, Any]) -> str | None:
    if v["injection"]:
        return "prompt injection attempt in spam" if v["is_spam"] else "prompt injection attempt"
    if v["is_spam"]:
        return None
    if v["language"] == "other":
        return "unsupported language"
    if v["intent"] != "sales_inquiry":
        return f"not a sales inquiry ({v['intent']})"
    if not (v["fields"]["email"] or v["fields"]["phone"]):
        return "no usable contact"
    if v["review_reason"] in ("contradictory budgets", "ambiguous existing contact match"):
        return str(v["review_reason"])  # facts of the text the guideline cannot recompute from the fields
    return None


def problems(split: str) -> list[str]:
    fx = load_settings().fixtures_dir
    items, labels = load_messages(fx, split), load_labels(fx, split)
    out: list[str] = []
    pos = {m["id"]: i for i, m in enumerate(items)}
    if len(pos) != len(items):
        out.append("duplicate message ids")
    ext_ids = [m.get("whatsapp", {}).get("message_id") for m in items if m["channel"] == "whatsapp"]
    if len(set(ext_ids)) != len(ext_ids):
        out.append("duplicate WhatsApp message ids")
    mids = [re.search(r"^Message-ID:\s*(\S+)", m["email"]["raw"], re.MULTILINE | re.IGNORECASE) for m in items if m["channel"] == "email"]
    found = [x.group(1) for x in mids if x]
    if len(found) != len(mids) or len(set(found)) != len(found):
        out.append("email Message-IDs missing or not unique")
    for m in items:
        v = labels.get(m["id"])
        if v is None:
            out.append(f"{m['id']}: no label")
            continue
        try:
            to_inbound(m)
        except Exception as exc:  # noqa: BLE001 - report every broken item, whatever the adapter raises
            out.append(f"{m['id']}: does not parse ({type(exc).__name__})")
        want = guideline_tier(v["fields"]) if v["intent"] == "sales_inquiry" else None
        if v["qualification"] != want:
            out.append(f"{m['id']}: qualification {v['qualification']} != guideline {want}")
        if v["review_reason"] != guideline_review(v) or v["needs_review"] != (v["review_reason"] is not None):
            out.append(f"{m['id']}: review {v['needs_review']}/{v['review_reason']} != guideline {guideline_review(v)}")
        dup = v.get("duplicate_of")
        if dup and (dup not in pos or pos[dup] > pos[m["id"]]):
            out.append(f"{m['id']}: duplicate_of {dup} is missing or comes later")
    return out


def main() -> int:
    split = sys.argv[1] if len(sys.argv) > 1 else "gen"
    found = problems(split)
    print("\n".join(found) or f"{split}: no problems")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
