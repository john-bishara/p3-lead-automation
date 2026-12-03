"""First-reply drafts for HOT leads. Drafted, never sent: a human approves each one, and an approved draft is only
written to the outbox folder (data/outbox/*.eml) for the mail system / n8n to pick up.

Injection surface: the draft prompt contains ONLY the validated structured fields (first name, need, timeline,
language), never the raw message, so text inside a message cannot steer the reply. A deterministic guard then
rejects any draft that contains prices, amounts, percentages, discounts, links, phone numbers or foreign email
addresses, and falls back to a fixed template."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import STAFF_DOMAIN
from .extract_llm import parse_json_object
from .followup import FollowupPlan, build_message, first_name, one_line, plan_rows, stop_other_sequences, summary
from .llm import Answer, LLMClient
from .models import LeadFields
from .store import Store, new_id, now_iso

DRAFT_PROMPT_VERSION = "draft-v1"
TOKEN_TTL_MIN = 15

DRAFT_SYSTEM = f"""You write the FIRST reply email of Sonnenfeld Energietechnik GmbH to a new sales lead.
Input: a few validated facts about the lead (JSON). Write a short, warm, professional reply (60-120 words) in the \
given language ("de" = German with "Sie", "en" = English) that thanks them, restates what they asked about, and \
proposes a call or an on-site visit to plan the installation. Sign as "Ihr Team der Sonnenfeld Energietechnik" / \
"The Sonnenfeld Energietechnik team".
Never mention prices, amounts, budgets, percentages, discounts, subsidies, delivery dates or guarantees. No links, \
no phone numbers, no email addresses except anfrage@{STAFF_DOMAIN}.
Return ONLY a JSON object: {{"subject": string, "body": string}}"""

_NEED_TEXT = {
    "de": {"solar_pv": "Ihre geplante Photovoltaikanlage", "heat_pump": "Ihre geplante Wärmepumpe",
           "battery_storage": "Ihren geplanten Batteriespeicher", "ev_charger": "Ihre geplante Wallbox",
           "service_repair": "Ihr Serviceanliegen", "other": "Ihre Anfrage"},
    "en": {"solar_pv": "your planned solar PV system", "heat_pump": "your planned heat pump",
           "battery_storage": "your planned battery storage", "ev_charger": "your planned EV charger",
           "service_repair": "your service request", "other": "your enquiry"},
}

_FORBIDDEN = [
    (r"\d[\d.,\s]*\s*(€|eur\b|euro|k\b|tsd|tausend)|(€|eur)\s*\d", "amount"),
    (r"\d+\s*%|prozent|percent", "percentage"),
    (r"rabatt|discount|nachlass|gratis|kostenlos|free of charge|festpreis|fixed price|price|preis", "price/discount"),
    (r"https?://|www\.", "link"),
    (r"\+?\d[\d\s()/.-]{7,}\d", "phone number"),
]


def guard_draft(text: str) -> list[str]:
    low = text.lower()
    problems = [label for pat, label in _FORBIDDEN if re.search(pat, low)]
    for em in re.findall(r"[\w.+-]+@[\w.-]+\.\w+", low):
        if not em.endswith("@" + STAFF_DOMAIN):
            problems.append("foreign email address")
    return problems


_first_name = first_name  # one rule for drafts and follow-ups


def template_draft(fields: LeadFields, language: str) -> tuple[str, str]:
    lang = "de" if language == "de" else "en"
    need = _NEED_TEXT[lang][fields.need or "other"]
    first = _first_name(fields.name)
    if lang == "de":
        greet = f"Hallo {first}," if first else "Guten Tag,"
        return ("Ihre Anfrage bei Sonnenfeld Energietechnik",
                f"{greet}\n\nvielen Dank für Ihre Nachricht zu {need}. Gern beraten wir Sie persönlich. "
                "Wann passt Ihnen ein kurzes Telefonat oder ein Termin vor Ort, damit wir alles Weitere "
                "gemeinsam planen können?\n\nViele Grüße\nIhr Team der Sonnenfeld Energietechnik")
    greet = f"Hello {first}," if first else "Hello,"
    return ("Your enquiry with Sonnenfeld Energietechnik",
            f"{greet}\n\nthank you for your message about {need}. We would be glad to advise you personally. "
            "When would suit you for a short call or an on-site visit so we can plan the next steps together?"
            "\n\nKind regards\nThe Sonnenfeld Energietechnik team")


def build_draft_prompt(fields: LeadFields, language: str) -> str:
    facts = {"first_name": _first_name(fields.name), "language": "de" if language == "de" else "en",
             "need": fields.need, "timeline": fields.timeline, "company": fields.company}
    return f"{DRAFT_SYSTEM}\n\n### INPUT\n{json.dumps(facts, ensure_ascii=False)}"


def make_draft(fields: LeadFields, language: str, llm: LLMClient | None, key: str) -> dict[str, Any]:
    """Returns subject, body, source, problems, usage, est_cost_usd."""
    usage: dict[str, int] = {}
    cost = 0.0
    if llm is not None:
        answer: Answer = llm.complete("draft", key, build_draft_prompt(fields, language))
        usage, cost = answer.usage, answer.est_cost_usd
        data = parse_json_object(answer) if answer else None
        if data and isinstance(data.get("subject"), str) and isinstance(data.get("body"), str):
            subject, body = data["subject"][:200], data["body"][:4000]
            problems = guard_draft(subject + "\n" + body)
            if not problems:
                return {"subject": subject, "body": body, "source": answer.source, "problems": [],
                        "usage": usage, "est_cost_usd": cost}
            subject, body = template_draft(fields, language)
            return {"subject": subject, "body": body, "source": "template (model draft rejected by guard)",
                    "problems": problems, "usage": usage, "est_cost_usd": cost}
    subject, body = template_draft(fields, language)
    return {"subject": subject, "body": body, "source": "template", "problems": [], "usage": usage,
            "est_cost_usd": cost}


def content_hash(subject: str, body: str) -> str:
    return hashlib.sha256(f"{subject}\n{body}".encode()).hexdigest()


# --------------------------------------------------------------------------------------- human approval
class ApprovalError(Exception):
    pass


MAX_TOKEN_LEN = 512


def _sig(secret: str, draft_id: str, content: str, exp: int, nonce: str) -> str:
    msg = f"v1|{draft_id}|{content}|{exp}|{nonce}".encode()
    mac = hmac.new(secret.encode(), msg, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(mac).rstrip(b"=").decode()


def sign(secret: str, draft_id: str, content: str, exp: int, nonce: str) -> str:
    """Token = v1.<draft id>.<expiry, unix s>.<nonce>.<HMAC-SHA256 over all of it AND the draft's content hash>.
    The content hash is not in the token, so editing the draft after signing breaks the signature."""
    return f"v1.{draft_id}.{exp}.{nonce}.{_sig(secret, draft_id, content, exp, nonce)}"


def verify(secret: str, token: str, draft_id: str, content: str) -> str:
    """Returns the nonce if the token is authentic, for this draft and content, and not expired."""
    parts = (token or "")[:MAX_TOKEN_LEN + 1].split(".")
    if len(token or "") > MAX_TOKEN_LEN or len(parts) != 5 or parts[0] != "v1" or not parts[2].isdigit():
        raise ApprovalError("invalid approval token")
    _, tok_draft, exp_s, nonce, sig = parts
    if tok_draft != draft_id:
        raise ApprovalError("invalid approval token (other draft)")
    if not hmac.compare_digest(sig, _sig(secret, draft_id, content, int(exp_s), nonce)):
        raise ApprovalError("invalid approval token signature")
    if int(exp_s) <= int(datetime.now(UTC).timestamp()):
        raise ApprovalError("approval token expired")
    return nonce


def mint_token(store: Store, secret: str, draft_id: str, actor: str, ttl_minutes: int = TOKEN_TTL_MIN) -> str:
    """Called only for an authenticated reviewer (the API checks the reviewer key). Signed, expiring, single-use,
    bound to the draft's content. The ledger row makes it single-use and records who asked for it."""
    draft = store.one("SELECT * FROM drafts WHERE id = ?", (draft_id,))
    if draft is None:
        raise ApprovalError("draft not found")
    if draft["status"] != "pending_approval":
        raise ApprovalError(f"draft is {draft['status']}")
    expires = datetime.now(UTC) + timedelta(minutes=ttl_minutes)
    nonce = secrets.token_urlsafe(16).replace(".", "_")
    token = sign(secret, draft_id, draft["content_hash"], int(expires.timestamp()), nonce)
    store.insert("approval_tokens", {
        "token_hash": hashlib.sha256(token.encode()).hexdigest(), "draft_id": draft_id,
        "content_hash": draft["content_hash"], "expires_at": expires.isoformat(timespec="seconds")})
    store.audit("approval_token_issued", {"draft_id": draft_id, "expires_at": expires.isoformat(timespec="seconds")},
                actor=actor)
    return token


def approve(store: Store, secret: str, outbox: Path, draft_id: str, token: str, actor: str,
            plan: FollowupPlan | None = None) -> tuple[Path, list[dict[str, Any]]]:
    """Approve a draft with a valid single-use token. In the same transaction the reply (step 0) and its follow-ups
    are queued for the mailer, so an approved reply is never left unsent. Returns the outbox copy and the queue."""
    th = hashlib.sha256((token or "").encode()).hexdigest()
    with store.tx() as c:
        draft = c.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()
        if draft is None:
            raise ApprovalError("draft not found")
        verify(secret, token, draft_id, draft["content_hash"])
        tok = c.execute("SELECT * FROM approval_tokens WHERE token_hash = ?", (th,)).fetchone()
        if tok is None:
            raise ApprovalError("approval token was not issued by this system")
        if tok["used"]:
            raise ApprovalError("approval token already used")
        if draft["status"] != "pending_approval":
            raise ApprovalError("draft is not pending approval")
        c.execute("UPDATE approval_tokens SET used = 1 WHERE token_hash = ?", (th,))
        c.execute("UPDATE drafts SET status = 'approved', decided_at = ?, decided_by = ? WHERE id = ?",
                  (now_iso(), actor, draft_id))
        lead = c.execute("SELECT id, fields FROM leads WHERE id = ?", (draft["lead_id"],)).fetchone()
        rows = plan_rows(plan, draft, lead)
        if rows:
            stop_other_sequences(c, rows[0]["to_addr"], draft_id)
        for r in rows:
            c.execute(f"INSERT INTO followups ({', '.join(r)}) VALUES ({', '.join('?' for _ in r)})",  # noqa: S608
                      tuple(r.values()))
    to = json.loads(lead["fields"]).get("email") if lead else None
    outbox.mkdir(parents=True, exist_ok=True)
    path = outbox / f"{draft_id}.eml"
    msg = build_message(f"anfrage@{STAFF_DOMAIN}", to or "[no email: reply via original channel]",
                        draft["subject"] or "", draft["body"], draft_id)
    msg["X-Approved-By"] = one_line(actor)
    path.write_bytes(msg.as_bytes())
    store.audit("draft_approved_to_outbox", {"draft_id": draft_id, "file": path.name, "queued_mails": len(rows)},
                actor=actor)
    return path, summary(rows)


def reject(store: Store, draft_id: str, actor: str) -> None:
    draft = store.one("SELECT status FROM drafts WHERE id = ?", (draft_id,))
    if draft is None or draft["status"] != "pending_approval":
        raise ApprovalError("draft is not pending approval")
    store.update("drafts", "id", draft_id, status="rejected", decided_at=now_iso(), decided_by=actor)
    store.audit("draft_rejected", {"draft_id": draft_id}, actor=actor)


def save_draft(store: Store, lead_id: str, language: str, d: dict[str, Any]) -> str:
    draft_id = new_id("dr")
    d = {**d, "subject": one_line(d["subject"])}  # a subject is one header line: no CR/LF
    store.insert("drafts", {"id": draft_id, "lead_id": lead_id, "language": language, "subject": d["subject"],
                            "body": d["body"], "source": d["source"],
                            "content_hash": content_hash(d["subject"], d["body"]),
                            "status": "pending_approval", "created_at": now_iso()})
    return draft_id
