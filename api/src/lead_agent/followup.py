"""Follow-up loop: after a person approves the first reply, up to three personalised follow-ups go out on set days,
each with the booking link, and they stop as soon as the lead writes back.

Sending is behind a mailer. The default `OutboxMailer` writes .eml files to a folder: nothing leaves the machine.
`GmailMailer` sends through the Gmail API and is OFF unless LEAD_AGENT_GMAIL_SEND=1 (with an access token and a
sender address from the environment). Approving the reply approves its follow-up texts too: they are rendered when
it is approved, shown in the answer, and a person can stop them at any time.

An email send is not idempotent: if the result is unknown (timeout, server error, dropped connection), the mail is
marked 'unknown' with an alert and never re-sent automatically, so a lead never gets the same mail twice. Only an
error that proves nothing was sent (could not connect, rate limited, token refused) is retried, with backoff, up to
three times; after that it is 'failed' and a person can requeue it."""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import httpx
import yaml

from .store import Store, new_id, now_iso

# German labels are in the dative: every German template uses {need} after "zu".
NEED_LABEL = {
    "de": {"solar_pv": "Ihrer Solaranlage", "heat_pump": "Ihrer Wärmepumpe", "battery_storage": "Ihrem Stromspeicher",
           "ev_charger": "Ihrer Wallbox", "service_repair": "Ihrem Service-Termin", "other": "Ihrem Anliegen"},
    "en": {"solar_pv": "your solar system", "heat_pump": "your heat pump", "battery_storage": "your battery storage",
           "ev_charger": "your EV charger", "service_repair": "your service visit", "other": "your request"},
}


@dataclass(frozen=True)
class FollowupPlan:
    days: tuple[int, ...]
    booking_link: str
    sender: str
    templates: dict[str, tuple[dict[str, str], ...]]  # language -> one {subject, body} per step


def load_plan(client_file: Path) -> FollowupPlan:
    raw = (yaml.safe_load(client_file.read_text(encoding="utf-8")) or {}).get("followups", {})
    days = tuple(int(d) for d in raw.get("days", []))
    templates = {lang: tuple({"subject": str(t["subject"]), "body": str(t["body"])} for t in steps)
                 for lang, steps in raw.get("templates", {}).items()}
    if len(days) > 3 or (days and not templates) or any(len(steps) < len(days) for steps in templates.values()):
        raise ValueError(f"{client_file.name}: at most 3 follow-ups, and a template for every step and language")
    if days and not str(raw.get("booking_link", "")).startswith("https://"):
        raise ValueError(f"{client_file.name}: followups.booking_link must be an https:// link")
    return FollowupPlan(days, str(raw.get("booking_link", "")), str(raw.get("sender", "")), templates)


# ----------------------------------------------------------------------------------------------- mailers
class Mailer(Protocol):
    transport: str

    def send(self, to: str, subject: str, body: str, ref: str) -> str: ...


class SendUnknownError(Exception):
    """The mail may or may not have gone out (timeout, lost answer): never retried automatically."""


class NotSentError(Exception):
    """The mail certainly did not go out (no connection, rate limit, token refused): safe to retry later."""


def one_line(value: str, limit: int = 200) -> str:
    """Header-safe text: no CR/LF (header injection), no tabs, trimmed."""
    return " ".join(str(value).split())[:limit]


def first_name(name: str | None) -> str | None:
    """A plain first name or None: never a placeholder, link or anything else a lead typed into the name field."""
    if not name:
        return None
    first = name.split()[0]
    return first if re.fullmatch(r"[A-Za-zÄÖÜäöüßéèçñ'-]{2,30}", first) else None


def build_message(sender: str, to: str, subject: str, body: str, ref: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = one_line(sender), one_line(to), one_line(subject)
    msg["X-Lead-Agent-Ref"] = one_line(ref)
    msg.set_content(body)
    return msg


class OutboxMailer:
    """Mock mailer (default): writes the message to a folder. Nothing is sent."""

    transport = "outbox (mock, not sent)"

    def __init__(self, outbox: Path, sender: str) -> None:
        self.outbox = outbox
        self.sender = sender

    def send(self, to: str, subject: str, body: str, ref: str) -> str:
        self.outbox.mkdir(parents=True, exist_ok=True)
        path = self.outbox / f"{ref}.eml"
        path.write_bytes(build_message(self.sender, to, subject, body, ref).as_bytes())
        return path.name


class GmailMailer:
    """Real sending through the Gmail API (users.messages.send). Off by default; needs an OAuth access token with
    the gmail.send scope in LEAD_AGENT_GMAIL_ACCESS_TOKEN. Such a token expires after about an hour, so this is
    for a supervised send test, not for unattended day-2/5/9 sends (that needs a refresh-token flow, not built).
    One attempt per call; only errors that prove nothing was sent raise NotSentError (retried by send_due)."""

    transport = "gmail"
    URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

    def __init__(self, token: str, sender: str, client: httpx.Client | None = None) -> None:
        self._token = token
        self.sender = sender
        self._client = client or httpx.Client(timeout=15)

    def send(self, to: str, subject: str, body: str, ref: str) -> str:
        raw = base64.urlsafe_b64encode(build_message(self.sender, to, subject, body, ref).as_bytes()).decode()
        try:
            resp = self._client.post(self.URL, json={"raw": raw}, headers={"Authorization": f"Bearer {self._token}"})
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:  # never reached Gmail
            raise NotSentError(f"could not connect to Gmail ({type(exc).__name__})") from exc
        except httpx.HTTPError as exc:  # sent, then the answer was lost (read timeout, dropped connection)
            raise SendUnknownError(f"no answer from Gmail ({type(exc).__name__}); the mail may have been sent") from exc
        if resp.status_code >= 500:
            raise SendUnknownError(f"Gmail answered HTTP {resp.status_code}; the mail may have been sent")
        if resp.status_code in (401, 403, 429):
            raise NotSentError(f"Gmail refused the request (HTTP {resp.status_code}); nothing was sent")
        if resp.status_code != 200:
            raise RuntimeError(f"Gmail refused the mail (HTTP {resp.status_code})")
        try:
            return str(resp.json().get("id", ""))
        except ValueError:
            return ""  # HTTP 200: it was sent, the answer just had no readable id


def build_mailer(settings: Any, sender: str) -> Mailer:
    if settings.gmail_send:
        return GmailMailer(settings.gmail_access_token, settings.gmail_from or sender)
    return OutboxMailer(settings.outbox_dir / "followups", sender)


# --------------------------------------------------------------------------------------------- sequence
_PLACEHOLDER = re.compile(r"\{(\w+)\}")


def _render(text: str, values: dict[str, str]) -> str:
    """One pass: a value that itself contains "{company}" is never expanded again."""
    return _PLACEHOLDER.sub(lambda m: values.get(m[1], m[0]), text)


def plan_rows(plan: FollowupPlan | None, draft: Any, lead: Any, now: datetime | None = None) -> list[dict[str, Any]]:
    """The mails to send once a reply is approved: step 0 is the approved reply itself (due at once), then up to
    three follow-ups on the plan's days. Rendered here, so what the person approved is what goes out. Nothing for
    a lead without an email address (WhatsApp-only leads are answered by a person on WhatsApp)."""
    fields = json.loads(lead["fields"] or "{}") if lead is not None else {}
    if not fields.get("email"):
        return []
    start = now or datetime.now(UTC)
    rows = [_row(lead["id"], draft["id"], 0, fields["email"], one_line(draft["subject"] or ""), draft["body"], start)]
    if plan is None or not plan.days:
        return rows
    lang = draft["language"] if draft["language"] in plan.templates else \
        ("de" if "de" in plan.templates else next(iter(plan.templates)))
    first = first_name(fields.get("name"))
    greeting = (f"Hallo {first}," if first else "Guten Tag,") if lang == "de" else (f"Hi {first}," if first
                                                                                    else "Hello,")
    labels = NEED_LABEL.get(lang, NEED_LABEL["en"])
    values = {"greeting": greeting, "need": labels.get(fields.get("need") or "other", labels["other"]),
              "booking_link": plan.booking_link, "company": one_line(fields.get("company") or "", 80)}
    for step, (days, tpl) in enumerate(zip(plan.days, plan.templates[lang], strict=False), start=1):
        rows.append(_row(lead["id"], draft["id"], step, fields["email"], one_line(_render(tpl["subject"], values)),
                         _render(tpl["body"], values), start + timedelta(days=days)))
    return rows


def _row(lead_id: str, draft_id: str, step: int, to: str, subject: str, body: str, due: datetime
         ) -> dict[str, Any]:
    return {"id": new_id("fu"), "lead_id": lead_id, "draft_id": draft_id, "step": step, "to_addr": to,
            "subject": subject, "body": body, "due_at": due.isoformat(timespec="seconds"), "status": "scheduled",
            "created_at": now_iso()}


def summary(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"step": r["step"], "due_at": r["due_at"], "subject": r["subject"]} for r in rows]


def stop_for_contact(store: Store, email: str | None, reason: str) -> int:
    """The lead wrote back (or a person stopped it): no further follow-ups to this address."""
    if not email:
        return 0
    with store.tx() as c:
        n = c.execute("UPDATE followups SET status = 'stopped', stop_reason = ? WHERE status = 'scheduled' "
                      "AND step > 0 AND lower(to_addr) = ?", (reason, email.strip().lower())).rowcount
    if n:
        store.audit("followups_stopped", {"count": n, "reason": reason})
    return n


def stop_for_lead(store: Store, lead_id: str, actor: str) -> int:
    with store.tx() as c:
        n = c.execute("UPDATE followups SET status = 'stopped', stop_reason = 'stopped by a person' "
                      "WHERE status = 'scheduled' AND step > 0 AND lead_id = ?", (lead_id,)).rowcount
    store.audit("followups_stopped", {"lead_id": lead_id, "count": n, "reason": "stopped by a person"}, actor=actor)
    return n


MAX_SEND_ATTEMPTS = 3
RETRY_BASE_MINUTES = 5


def send_due(store: Store, mailer: Mailer, alerts: Any, now: datetime | None = None) -> list[str]:
    """Send the mails that are due, in order: step N of a sequence only after step N-1 was sent, and at most one
    step per lead per pass (so a worker that was down does not fire the whole sequence at once).

    Each mail is claimed ('sending') before it goes out, so two workers never send the same one; a reply that
    arrives first has already set it to 'stopped' and wins. Outcomes: sent | unknown (never re-sent) |
    scheduled again later (certainly not sent, attempts left) | failed (a person can requeue it)."""
    at = now or datetime.now(UTC)
    cutoff = at.isoformat(timespec="seconds")
    _sweep_stale_claims(store, alerts, at)
    sent: list[str] = []
    seen: set[str] = set()
    for row in store.query(
            "SELECT f.* FROM followups f WHERE f.status = 'scheduled' AND f.due_at <= ? AND (f.step = 0 OR EXISTS "
            "(SELECT 1 FROM followups p WHERE p.draft_id = f.draft_id AND p.step = f.step - 1 AND p.status = 'sent')) "
            "ORDER BY f.due_at, f.step", (cutoff,)):
        if row["lead_id"] in seen:
            continue
        seen.add(row["lead_id"])
        with store.tx() as c:
            if not c.execute("UPDATE followups SET status = 'sending', claimed_at = ? WHERE id = ? "
                             "AND status = 'scheduled'", (cutoff, row["id"])).rowcount:
                continue
        try:
            ref = mailer.send(row["to_addr"], row["subject"], row["body"], row["id"])
        except SendUnknownError as exc:
            store.update("followups", "id", row["id"], status="unknown", stop_reason=str(exc)[:200])
            alerts.raise_alert("error", "followup_send_unknown", f"follow-up {row['id']}: {exc}; check the mailbox, "
                                                                 "it is not re-sent automatically")
            continue
        except NotSentError as exc:
            _retry_or_fail(store, alerts, row, at, str(exc))
            continue
        except Exception as exc:
            store.update("followups", "id", row["id"], status="failed", stop_reason=str(exc)[:200])
            alerts.raise_alert("error", "followup_send_failed", f"follow-up {row['id']} failed: {exc}")
            continue
        store.update("followups", "id", row["id"], status="sent", sent_at=now_iso(), transport=mailer.transport,
                     transport_ref=ref)
        store.audit("followup_sent", {"followup_id": row["id"], "lead_id": row["lead_id"], "step": row["step"],
                                      "transport": mailer.transport})
        sent.append(row["id"])
    return sent


def _retry_or_fail(store: Store, alerts: Any, row: Any, at: datetime, error: str) -> None:
    attempts = int(row["attempts"] or 0) + 1
    if attempts < MAX_SEND_ATTEMPTS:
        later = at + timedelta(minutes=RETRY_BASE_MINUTES * 2 ** (attempts - 1))
        store.update("followups", "id", row["id"], status="scheduled", attempts=attempts,
                     due_at=later.isoformat(timespec="seconds"), stop_reason=error[:200])
        store.audit("followup_send_retry", {"followup_id": row["id"], "attempt": attempts, "error": error[:200]})
        return
    store.update("followups", "id", row["id"], status="failed", attempts=attempts, stop_reason=error[:200])
    alerts.raise_alert("error", "followup_send_failed", f"follow-up {row['id']} not sent after {attempts} attempts: "
                                                        f"{error}; a person can requeue it")


def requeue(store: Store, followup_id: str, actor: str) -> bool:
    """A person decided a 'failed' or 'unknown' mail should go out (e.g. checked the mailbox: it was not sent)."""
    with store.tx() as c:
        n = c.execute("UPDATE followups SET status = 'scheduled', attempts = 0, claimed_at = NULL, due_at = ? "
                      "WHERE id = ? AND status IN ('failed', 'unknown')", (now_iso(), followup_id)).rowcount
    if n:
        store.audit("followup_requeued", {"followup_id": followup_id}, actor=actor)
    return bool(n)


def stop_other_sequences(c: Any, to_addr: str, draft_id: str) -> None:
    """One sequence per address: approving a new reply ends the follow-ups of an earlier one (inside approve's tx)."""
    c.execute("UPDATE followups SET status = 'stopped', stop_reason = 'a newer reply was approved' "
              "WHERE status = 'scheduled' AND step > 0 AND lower(to_addr) = ? AND draft_id != ?",
              (to_addr.strip().lower(), draft_id))


STALE_CLAIM_MINUTES = 10


def _sweep_stale_claims(store: Store, alerts: Any, now: datetime) -> None:
    """A worker that died between claiming a mail and recording the result leaves it 'sending'. Whether it went out
    is unknown, so it becomes 'unknown' with an alert, never re-sent."""
    cutoff = (now - timedelta(minutes=STALE_CLAIM_MINUTES)).isoformat(timespec="seconds")
    with store.tx() as c:
        stale = [r["id"] for r in c.execute(
            "UPDATE followups SET status = 'unknown', stop_reason = 'worker stopped while sending' "
            "WHERE status = 'sending' AND claimed_at <= ? RETURNING id", (cutoff,)).fetchall()]
    for fid in stale:
        alerts.raise_alert("error", "followup_send_unknown",
                           f"follow-up {fid}: the worker stopped while sending; check the mailbox, not re-sent")
