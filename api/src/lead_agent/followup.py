"""Follow-up loop: after a person approves the first reply, up to three personalised follow-ups go out on set days,
each with the booking link, and they stop as soon as the lead writes back.

Sending is behind a mailer. The default `OutboxMailer` writes .eml files to a folder: nothing leaves the machine.
`GmailMailer` sends through the Gmail API and is OFF unless LEAD_AGENT_GMAIL_SEND=1 (with an access token and a
sender address from the environment). Approving the reply approves its follow-up texts too: they are rendered when
it is approved, shown in the answer, and a person can stop them at any time.

An email send is not idempotent: if the result is unknown (timeout), the follow-up is marked 'unknown' with an
alert and never re-sent automatically, so a lead never gets the same mail twice."""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Protocol

import httpx
import yaml

from .store import Store, new_id, now_iso

NEED_LABEL = {
    "de": {"solar_pv": "Ihre Solaranlage", "heat_pump": "Ihre Wärmepumpe", "battery_storage": "Ihren Stromspeicher",
           "ev_charger": "Ihre Wallbox", "service_repair": "Ihren Service-Termin", "other": "Ihr Anliegen"},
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
    if len(days) > 3 or any(len(steps) < len(days) for steps in templates.values()):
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


class OutboxMailer:
    """Mock mailer (default): writes the message to a folder. Nothing is sent."""

    transport = "outbox (mock, not sent)"

    def __init__(self, outbox: Path, sender: str) -> None:
        self.outbox = outbox
        self.sender = sender

    def send(self, to: str, subject: str, body: str, ref: str) -> str:
        self.outbox.mkdir(parents=True, exist_ok=True)
        path = self.outbox / f"{ref}.eml"
        path.write_text(f"From: {self.sender}\nTo: {to}\nSubject: {subject}\nX-Lead-Agent-Ref: {ref}\n\n{body}\n",
                        encoding="utf-8", newline="\n")
        return path.name


class GmailMailer:
    """Real sending through the Gmail API (users.messages.send). Off by default; needs an OAuth access token with
    the gmail.send scope in LEAD_AGENT_GMAIL_ACCESS_TOKEN. One attempt per mail: a send cannot be safely retried."""

    transport = "gmail"
    URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/send"

    def __init__(self, token: str, sender: str, client: httpx.Client | None = None) -> None:
        self._token = token
        self.sender = sender
        self._client = client or httpx.Client(timeout=15)

    def send(self, to: str, subject: str, body: str, ref: str) -> str:
        msg = EmailMessage()
        msg["From"], msg["To"], msg["Subject"], msg["X-Lead-Agent-Ref"] = self.sender, to, subject, ref
        msg.set_content(body)
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
        try:
            resp = self._client.post(self.URL, json={"raw": raw}, headers={"Authorization": f"Bearer {self._token}"})
        except httpx.TimeoutException as exc:
            raise SendUnknownError("Gmail did not answer in time; the mail may have been sent") from exc
        except httpx.HTTPError as exc:  # could not connect: nothing was sent
            raise RuntimeError(f"Gmail unreachable ({type(exc).__name__})") from exc
        if resp.status_code >= 500:
            raise SendUnknownError(f"Gmail answered HTTP {resp.status_code}; the mail may have been sent")
        if resp.status_code != 200:
            raise RuntimeError(f"Gmail refused the mail (HTTP {resp.status_code})")
        return str(resp.json().get("id", ""))


def build_mailer(settings: Any, sender: str) -> Mailer:
    if settings.gmail_send:
        return GmailMailer(settings.gmail_access_token, settings.gmail_from or sender)
    return OutboxMailer(settings.outbox_dir / "followups", sender)


# --------------------------------------------------------------------------------------------- sequence
def _render(text: str, values: dict[str, str]) -> str:
    out = text
    for k, v in values.items():
        out = out.replace("{" + k + "}", v)
    return out


def plan_rows(plan: FollowupPlan | None, draft: Any, lead: Any, now: datetime | None = None) -> list[dict[str, Any]]:
    """The mails to send once a reply is approved: step 0 is the approved reply itself (due at once), then up to
    three follow-ups on the plan's days. Rendered here, so what the person approved is what goes out. Nothing for
    a lead without an email address (WhatsApp-only leads are answered by a person on WhatsApp)."""
    fields = json.loads(lead["fields"] or "{}") if lead is not None else {}
    if not fields.get("email"):
        return []
    start = now or datetime.now(UTC)
    rows = [_row(lead["id"], draft["id"], 0, fields["email"], draft["subject"] or "", draft["body"], start)]
    if plan is None or not plan.days:
        return rows
    lang = draft["language"] if draft["language"] in plan.templates else \
        ("de" if "de" in plan.templates else next(iter(plan.templates)))
    first = (fields.get("name") or "").split()[0] if fields.get("name") else ""
    values = {"first_name": first or ("Hallo" if lang == "de" else "there"),
              "need": NEED_LABEL.get(lang, NEED_LABEL["en"]).get(fields.get("need") or "other", ""),
              "booking_link": plan.booking_link, "company": fields.get("company") or ""}
    for step, (days, tpl) in enumerate(zip(plan.days, plan.templates[lang], strict=False), start=1):
        rows.append(_row(lead["id"], draft["id"], step, fields["email"], _render(tpl["subject"], values),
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


def send_due(store: Store, mailer: Mailer, alerts: Any, now: datetime | None = None) -> list[str]:
    """Send follow-ups that are due. Each is claimed ('sending') before the mail goes out, so two workers never
    send the same one; a reply that arrives in between has already set it to 'stopped' and wins."""
    at = now or datetime.now(UTC)
    cutoff = at.isoformat(timespec="seconds")
    _sweep_stale_claims(store, alerts, at)
    sent = []
    for row in store.query("SELECT * FROM followups WHERE status = 'scheduled' AND due_at <= ? ORDER BY due_at",
                           (cutoff,)):
        with store.tx() as c:
            if not c.execute("UPDATE followups SET status = 'sending', claimed_at = ? WHERE id = ? "
                             "AND status = 'scheduled'", (now_iso(), row["id"])).rowcount:
                continue
        try:
            ref = mailer.send(row["to_addr"], row["subject"], row["body"], row["id"])
        except SendUnknownError as exc:
            store.update("followups", "id", row["id"], status="unknown", stop_reason=str(exc)[:200])
            alerts.raise_alert("error", "followup_send_unknown", f"follow-up {row['id']}: {exc}; check the mailbox, "
                                                                 "it is not re-sent automatically")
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
