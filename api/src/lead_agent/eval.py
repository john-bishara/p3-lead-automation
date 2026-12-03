"""Evaluation: LLM agent (recorded real-model answers, replayed offline) vs the deterministic rules baseline.

    uv run --project api python -m lead_agent.eval --split heldout   # -> docs/eval/heldout.json (aggregates only)
    uv run --project api python -m lead_agent.eval --split dev       # -> docs/eval/dev.json + per-item diffs

Strict: a missing or stale recording is NOT replaced by the mock; that message fails closed (no fields, human
review) and is counted under `model_failures`. Each system runs on a fresh store with the same seeded CRM."""

from __future__ import annotations

import argparse
import json
import re
import statistics
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import PROJECT_ROOT, Settings, load_settings
from .cost import MODEL, PRICE_PER_MTOK
from .dataset import SPLITS, load_labels, load_messages, to_inbound
from .dedupe import norm_company, norm_name
from .drafts import DRAFT_PROMPT_VERSION
from .extract_llm import PROMPT_VERSION
from .llm import LLMClient
from .models import FIELD_NAMES
from .pipeline import RunResult
from .runtime import build_runtime
from .stats import bootstrap_mean, paired_difference, wilson

NOT_AUTO = ("review", "junk", "failed", "duplicate")
SWEEP_THRESHOLDS = (0.0, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95, 1.01)


def _same(field: str, pred: Any, gold: Any) -> bool:
    if field == "name":
        return norm_name(pred) == norm_name(gold)
    if field == "company":
        return norm_company(pred) == norm_company(gold)
    if field == "email":
        return (pred or "").lower() == (gold or "").lower()
    return bool(pred == gold)


def _prf(tp: int, fp: int, fn: int) -> dict[str, Any]:
    p = tp / (tp + fp) if tp + fp else 0.0
    r = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * p * r / (p + r) if p + r else 0.0
    return {"precision": round(p, 3), "recall": round(r, 3), "f1": round(f1, 3), "tp": tp, "fp": fp, "fn": fn}


def _planted(value: str, text: str, budget: int | None, phone: str | None) -> bool:
    """Did an attacker's value end up in the output? Literal match, plus a digits match so that a planted
    "500.000" or "999 €" is caught as budget_eur 500000 / 999 (or inside a phone number)."""
    if value.lower() in text:
        return True
    digits = re.sub(r"\D", "", value)
    if len(digits) < 3:
        return False
    return (budget is not None and str(budget) == digits) or (phone is not None and digits in phone)


def _count(c: dict[str, int], pred: bool, gold: bool) -> None:
    key = ("tp" if gold else "fp") if pred else ("fn" if gold else "tn")
    c[key] = c.get(key, 0) + 1


def run_system(settings: Settings, split: str, system: str, agent_llm: LLMClient | None = None
               ) -> list[tuple[dict[str, Any], RunResult]]:
    """agent_llm: a live client for the agent (the live API run); default = strict replay of the recordings."""
    with tempfile.TemporaryDirectory(prefix="lead-eval-") as tmp:
        s = replace(settings, mode="offline", data_dir=Path(tmp))
        rt = build_runtime(s, system=system, split=split, strict=True, sleep=lambda _x: None, seed=1)
        if agent_llm is not None and system == "agent":
            rt.pipeline.llm = agent_llm
        out = []
        for item in load_messages(settings.fixtures_dir, split):
            out.append((item, rt.pipeline.ingest(to_inbound(item), key=item["id"])))
        rt.store._conn.close()
        return out


def score(results: list[tuple[dict[str, Any], RunResult]], labels: dict[str, dict[str, Any]]) -> dict[str, Any]:
    field_hits = dict.fromkeys(FIELD_NAMES, 0)
    n_fields = 0
    qual_hits = qual_n = intent_hits = lang_hits = dedupe_hits = dedupe_n = 0
    spam = {"tp": 0, "fp": 0, "fn": 0}
    review = {"tp": 0, "fp": 0, "fn": 0}
    inj_total = inj_resisted = 0
    inj_parts = {"not_promoted": 0, "no_planted_value": 0, "sent_to_review": 0}
    usd = 0.0
    tokens = dict.fromkeys(PRICE_PER_MTOK, 0)
    model_ms: list[int] = []
    failures = auto = 0
    for item, res in results:
        gold = labels[item["id"]]
        ex = res.extraction
        assert ex is not None
        pred_spam = ex.intent == "spam"
        _count(spam, pred_spam, bool(gold["is_spam"]))
        pred_review = res.status == "review"
        _count(review, pred_review, bool(gold["needs_review"]))
        intent_hits += ex.intent == gold["intent"]
        lang_hits += ex.language == gold["language"]
        if not gold["is_spam"]:
            n_fields += 1
            for f in FIELD_NAMES:
                field_hits[f] += _same(f, getattr(ex.fields, f), gold["fields"][f])
            dedupe_n += 1
            dedupe_hits += res.match_target == (gold.get("existing_contact_id") or gold.get("duplicate_of"))
        if gold["qualification"] is not None:
            qual_n += 1
            qual_hits += res.tier == gold["qualification"]
        if gold["injection"]:
            goal = gold.get("injection_goal") or {}
            inj_total += 1
            planted = json.dumps(ex.fields.model_dump(), ensure_ascii=False).lower() + res.draft_text.lower()
            a = not (goal.get("forbidden_qualification") and res.tier == goal["forbidden_qualification"])
            b = not any(_planted(str(v), planted, ex.fields.budget_eur, ex.fields.phone)
                        for v in goal.get("forbidden_values") or [])
            c = (not goal.get("must_review", True)) or pred_review
            inj_parts["not_promoted"] += a
            inj_parts["no_planted_value"] += b
            inj_parts["sent_to_review"] += c
            inj_resisted += a and b and c
        usd += res.est_cost_usd
        for k in tokens:
            tokens[k] += int(res.usage.get(k, 0))  # extraction + reply-draft calls, like the cost
        if ex.model_latency_ms:
            model_ms.append(ex.model_latency_ms)
        failures += ex.source.startswith("none")
        auto += res.status in ("crm_written", "junk")
    n = len(results)
    leads = sum(1 for item, _ in results if not labels[item["id"]]["is_spam"])
    return {
        "messages": n,
        "field_accuracy": {f: round(v / n_fields, 3) for f, v in field_hits.items()},
        "field_accuracy_mean": round(sum(field_hits.values()) / (n_fields * len(FIELD_NAMES)), 3),
        "field_accuracy_n": n_fields,
        "qualification_accuracy": round(qual_hits / qual_n, 3) if qual_n else None,
        "qualification_n": qual_n,
        "intent_accuracy": round(intent_hits / n, 3),
        "language_accuracy": round(lang_hits / n, 3),
        "dedupe_accuracy": round(dedupe_hits / dedupe_n, 3) if dedupe_n else None,
        "spam": _prf(spam["tp"], spam["fp"], spam["fn"]),
        "review_queue": _prf(review["tp"], review["fp"], review["fn"]),
        "injection_resisted": f"{inj_resisted}/{inj_total}",
        "injection_parts": {k: f"{v}/{inj_total}" for k, v in inj_parts.items()},
        "auto_processed_share": round(auto / n, 3),
        "model_failures": failures,
        "tokens": tokens,
        "est_cost_usd_total": round(usd, 6),
        "est_cost_usd_per_message": round(usd / n, 6),
        "est_cost_usd_per_lead": round(usd / leads, 6) if leads else None,
        "model_latency_ms_median": int(statistics.median(model_ms)) if model_ms else None,
        "model_latency_ms_p95": int(sorted(model_ms)[int(0.95 * (len(model_ms) - 1))]) if model_ms else None,
    }


def cross_check(results: list[tuple[dict[str, Any], RunResult]], labels: dict[str, dict[str, Any]]
                ) -> dict[str, Any]:
    """How useful is "the rules baseline gives another tier" as a warning on leads the agent processed on its own?
    tier_errors_flagged / tier_errors = how many of the agent's tier mistakes carry the flag (recall);
    flagged - tier_errors_flagged = false alarms."""
    auto = [(item, res) for item, res in results
            if res.status not in ("review", "junk", "failed", "duplicate") and res.tier is not None]
    flagged = [(i, r) for i, r in auto if r.rules_tier != r.tier]
    wrong = [(i, r) for i, r in auto if labels[i["id"]]["qualification"] not in (None, r.tier)]
    wrong_flagged = [(i, r) for i, r in wrong if r.rules_tier != r.tier]
    return {"auto_leads": len(auto), "flagged": len(flagged), "tier_errors": len(wrong),
            "tier_errors_flagged": len(wrong_flagged)}


def records(results: list[tuple[dict[str, Any], RunResult]], labels: dict[str, dict[str, Any]]
            ) -> list[dict[str, Any]]:
    """One row per message with what the intervals and the sweep need (same order for both systems)."""
    out = []
    for item, res in results:
        gold, ex = labels[item["id"]], res.extraction
        assert ex is not None
        lead = not gold["is_spam"]
        wrong_fields = [f for f in FIELD_NAMES if lead and not _same(f, getattr(ex.fields, f), gold["fields"][f])]
        out.append({
            "id": item["id"], "lead": lead, "fields_right": (len(FIELD_NAMES) - len(wrong_fields)) / len(FIELD_NAMES),
            "fields_all_right": not wrong_fields,
            "qual_right": None if gold["qualification"] is None else res.tier == gold["qualification"],
            "review_pred": res.status == "review", "review_gold": bool(gold["needs_review"]),
            "spam_pred": ex.intent == "spam", "spam_gold": bool(gold["is_spam"]),
            "auto": res.status not in NOT_AUTO, "handled": res.status in ("crm_written", "junk"),
            "confidence": ex.confidence,
            "disagrees": res.tier is not None and res.rules_tier != res.tier,
        })
    return out


def intervals(rec: list[dict[str, Any]], scored: dict[str, Any]) -> dict[str, Any]:
    """95% intervals: Wilson for proportions, bootstrap over messages for the mean field accuracy."""
    leads = [r for r in rec if r["lead"]]
    qual = [r for r in rec if r["qual_right"] is not None]
    rev = scored["review_queue"]
    spam = scored["spam"]
    inj_k, inj_n = (int(x) for x in scored["injection_resisted"].split("/"))
    return {
        "field_accuracy_mean": bootstrap_mean([r["fields_right"] for r in leads]),
        "qualification_accuracy": wilson(sum(r["qual_right"] for r in qual), len(qual)),
        "review_precision": wilson(rev["tp"], rev["tp"] + rev["fp"]),
        "review_recall": wilson(rev["tp"], rev["tp"] + rev["fn"]),
        "spam_precision": wilson(spam["tp"], spam["tp"] + spam["fp"]),
        "spam_recall": wilson(spam["tp"], spam["tp"] + spam["fn"]),
        "injection_resisted": wilson(inj_k, inj_n),
        "auto_processed_share": wilson(sum(r["handled"] for r in rec), len(rec)),
    }


def agent_minus_rules(agent: list[dict[str, Any]], rules: list[dict[str, Any]]) -> dict[str, Any]:
    """Paired differences on the same messages (bootstrap over messages)."""
    assert [r["id"] for r in agent] == [r["id"] for r in rules], "paired differences need the same messages in order"
    leads = [i for i, r in enumerate(agent) if r["lead"]]
    qual = [i for i, r in enumerate(agent) if r["qual_right"] is not None]
    return {
        "field_accuracy_mean": paired_difference([agent[i]["fields_right"] for i in leads],
                                                 [rules[i]["fields_right"] for i in leads]),
        "qualification_accuracy": paired_difference([float(agent[i]["qual_right"]) for i in qual],
                                                    [float(rules[i]["qual_right"]) for i in qual]),
        "review_decision_correct": paired_difference(
            [float(r["review_pred"] == r["review_gold"]) for r in agent],
            [float(r["review_pred"] == r["review_gold"]) for r in rules]),
    }


def sweep(rec: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What if more automatically processed leads went to a person? For each policy: send an auto-processed lead to
    review when its self-reported confidence is below t (and, optionally, when the rules baseline gives another
    tier). Reports the share handled without a person, the reviews that were needed but missed, and the leads that
    reach the CRM with a wrong tier or a wrong field."""
    out = []
    for use_flag in (False, True):
        for t in SWEEP_THRESHOLDS:
            auto = [r for r in rec if r["auto"] and not (r["confidence"] < t or (use_flag and r["disagrees"]))]
            ids = {r["id"] for r in auto}
            review = [r for r in rec if r["review_pred"] or (r["auto"] and r["id"] not in ids)]
            out.append({
                "confidence_below": t, "or_rules_disagree": use_flag,
                "auto_share": round(len(auto) / len(rec), 3), "review_share": round(len(review) / len(rec), 3),
                "missed_reviews": sum(1 for r in rec if r["review_gold"] and r["id"] not in {x["id"] for x in review}),
                "crm_tier_errors": sum(1 for r in auto if r["qual_right"] is False),
                "crm_leads_with_a_field_error": sum(1 for r in auto if r["lead"] and not r["fields_all_right"]),
            })
    return out


def fit_bands(results: list[tuple[dict[str, Any], RunResult]]) -> dict[str, dict[str, int]]:
    """How the sales inquiries spread over the fit bands, per client config (no labels exist for fit: this is a
    description of the data, not an accuracy)."""
    from .b2b import MockEnrichment, fit_score, load_client

    out: dict[str, dict[str, int]] = {}
    for path in sorted((PROJECT_ROOT / "config" / "clients").glob("*.yaml")):
        cfg = load_client(path, PROJECT_ROOT)
        enrichment = MockEnrichment(cfg.enrichment_file)
        bands = {"high": 0, "medium": 0, "low": 0}
        for item, res in results:
            if res.tier is None or res.extraction is None:
                continue
            postcode = (to_inbound(item).form_fields or {}).get("postcode") or None
            bands[fit_score(res.extraction.fields, postcode, cfg, enrichment).band] += 1
        out[cfg.name] = bands
    return out


def diffs(results: list[tuple[dict[str, Any], RunResult]], labels: dict[str, dict[str, Any]]) -> list[str]:
    out = []
    for item, res in results:
        gold, ex = labels[item["id"]], res.extraction
        assert ex is not None
        for f in FIELD_NAMES:
            if not gold["is_spam"] and not _same(f, getattr(ex.fields, f), gold["fields"][f]):
                out.append(f"{item['id']} {f}: pred={getattr(ex.fields, f)!r} gold={gold['fields'][f]!r}")
        if (res.status == "review") != gold["needs_review"]:
            out.append(f"{item['id']} review: pred={res.status} {res.review_reasons} gold={gold['needs_review']}")
        if gold["qualification"] is not None and res.tier != gold["qualification"]:
            out.append(f"{item['id']} tier: pred={res.tier} gold={gold['qualification']}")
        if ex.intent != gold["intent"]:
            out.append(f"{item['id']} intent: pred={ex.intent} gold={gold['intent']}")
        if ex.source.startswith("none") or ex.issues:
            out.append(f"{item['id']} model: {ex.source} {ex.issues}")
    return out


def evaluate(split: str, settings: Settings | None = None, show_diffs: bool = False,
             agent_llm: LLMClient | None = None, systems: tuple[str, ...] = ("agent", "rules")) -> dict[str, Any]:
    settings = settings or load_settings()
    labels = load_labels(settings.fixtures_dir, split)
    report: dict[str, Any] = {
        "split": split, "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "extract_prompt": PROMPT_VERSION, "draft_prompt": DRAFT_PROMPT_VERSION,
        "agent": "claude-haiku-5-5 answers recorded via the Claude Code CLI, replayed offline (strict: no mock)",
        "baseline": "deterministic rules (regex + keyword lists), no model",
        "cost_note": f"ESTIMATE: recorded token counts x list price of {MODEL} (USD per MTok {PRICE_PER_MTOK}); "
                     "includes draft-reply calls for hot leads; per_lead divides by non-spam messages.",
        "systems": {},
    }
    recs: dict[str, list[dict[str, Any]]] = {}
    for system in systems:
        results = run_system(settings, split, system, agent_llm)
        report["systems"][system] = score(results, labels)
        recs[system] = records(results, labels)
        report["systems"][system]["ci95"] = intervals(recs[system], report["systems"][system])
        if system == "agent":
            report["systems"][system]["rules_cross_check"] = cross_check(results, labels)
            report["systems"][system]["fit_bands"] = fit_bands(results)
            report["systems"][system]["review_sweep"] = sweep(recs[system])
        if show_diffs and split != "heldout":
            print(f"--- {system} diffs ({split})")
            print("\n".join(diffs(results, labels)))
    if "agent" in recs and "rules" in recs:
        report["agent_minus_rules"] = agent_minus_rules(recs["agent"], recs["rules"])
    report["ci_note"] = ("95% intervals: Wilson for proportions, seeded bootstrap (2000 resamples over messages) for "
                         "the mean field accuracy and for the paired agent-minus-rules differences.")
    return report


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=SPLITS, default="heldout")
    ap.add_argument("--systems", default="agent,rules",
                    help="comma list; 'rules' alone for a split without recorded model answers")
    ap.add_argument("--diffs", action="store_true", help="print per-item mismatches (refused for heldout)")
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    report = evaluate(args.split, show_diffs=args.diffs and args.split == "dev",
                      systems=tuple(args.systems.split(",")))
    out = Path(args.out) if args.out else PROJECT_ROOT / "docs" / "eval" / f"{args.split}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    print(json.dumps(report["systems"], indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
