"""Wires one complete system: store, CRM adapters (mock HubSpot + CSV sheet by default; the real HubSpot and Google
Sheets clients when LEAD_AGENT_HUBSPOT / LEAD_AGENT_SHEETS = live), writer, alerts, model client, pipeline.
Used by the API, the evaluation and the scripts, so all three run exactly the same code."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .config import Settings
from .crm import CrmAdapter, CrmWriter, HubSpotAdapter, MockHubSpot, SheetsCsvAdapter
from .crm.sheets_google import GoogleSheetsAdapter
from .dataset import load_contacts
from .extract_llm import mock_answer_from_rules
from .llm import Answer, LLMClient, build_llm
from .models import InboundMessage
from .pipeline import Pipeline, RunResult, seed_contacts
from .reliability import Alerts
from .store import Store


def mock_fallback(messages: dict[str, InboundMessage]) -> Callable[[str, str, str], Answer]:
    """Offline demo stand-in for messages without a recording: rules output in the model's JSON shape, with an
    estimated token count (chars / 4) so the cost panel is not blank. Labelled 'mock' everywhere it shows."""
    from .cost import chars_to_tokens

    def answer(task: str, key: str, prompt: str) -> Answer:
        if task != "extract" or key not in messages:
            return Answer("", "none: no recording (offline mock answers extraction only)")
        text = mock_answer_from_rules(messages[key])
        usage = {"input_tokens": chars_to_tokens(len(prompt)), "output_tokens": chars_to_tokens(len(text))}
        return Answer(text, "mock: deterministic rules stand-in, no model (offline mode)", usage)

    return answer


def crm_hubspot(settings: Settings) -> tuple[MockHubSpot | None, HubSpotAdapter]:
    if settings.hubspot_backend == "live":
        return None, HubSpotAdapter.for_live(settings.hubspot_token, settings.hubspot_custom_properties)
    mock = MockHubSpot()
    return mock, HubSpotAdapter.for_mock(mock)


def crm_sheet(settings: Settings) -> CrmAdapter:
    if settings.sheets_backend == "live":
        return GoogleSheetsAdapter.from_settings(settings.sheets_id, settings.sheets_range, settings.google_sa_file)
    return SheetsCsvAdapter(settings.csv_path)


@dataclass
class N8nReplay:
    """Replays an n8n dead letter: POSTs its saved input back to the n8n form webhook (LEAD_AGENT_N8N_REPLAY_URL)."""

    url: str
    client: httpx.Client

    def send(self, payload: dict[str, object]) -> int:
        if not self.url:
            raise ValueError("set LEAD_AGENT_N8N_REPLAY_URL (the n8n form webhook) to replay n8n dead letters")
        return self.client.post(self.url, json=payload).status_code


@dataclass
class Runtime:
    settings: Settings
    store: Store
    hubspot: MockHubSpot | None  # None when the real HubSpot client is used
    sheet: CrmAdapter
    alerts: Alerts
    writer: CrmWriter
    llm: LLMClient
    pipeline: Pipeline
    pending: dict[str, InboundMessage]  # messages handed to the offline mock fallback, by key
    n8n_replay: N8nReplay


def build_runtime(settings: Settings, *, system: str = "agent", split: str = "dev", strict: bool = False,
                  db_path: Path | str | None = None, sleep: Callable[[float], None] = time.sleep,
                  seed: int | None = None) -> Runtime:
    store = Store(db_path or settings.db_path)
    seed_contacts(store, load_contacts(settings.fixtures_dir))
    hubspot, hub_adapter = crm_hubspot(settings)
    sheet = crm_sheet(settings)
    alerts = Alerts(store, settings.alert_webhook_url)
    writer = CrmWriter(store, [hub_adapter, sheet], settings.retry, alerts, sleep=sleep,
                       rng=random.Random(seed) if seed is not None else None)  # noqa: S311
    pending: dict[str, InboundMessage] = {}
    llm = build_llm(settings.mode, model=settings.model, timeout_s=settings.cli_timeout_s,
                    recordings_dir=settings.fixtures_dir / "llm_recordings" / "claude_cli" / split,
                    log_path=settings.llm_log_path, fallback=None if strict else mock_fallback(pending))
    pipeline = Pipeline(settings, store, writer, alerts, llm, system=system)
    replay = N8nReplay(settings.n8n_replay_url, httpx.Client(timeout=10))
    return Runtime(settings, store, hubspot, sheet, alerts, writer, llm, pipeline, pending, replay)


def ingest(rt: Runtime, msg: InboundMessage, key: str | None = None, actor: str = "system") -> dict[str, object]:
    return run_pipeline(rt, msg, key, actor).public()


def run_pipeline(rt: Runtime, msg: InboundMessage, key: str | None = None, actor: str = "system",
                 crm_writes: bool = True) -> RunResult:
    from .store import new_id

    key = key or new_id("msg")
    rt.pending[key] = msg
    try:
        return rt.pipeline.ingest(msg, key=key, actor=actor, crm_writes=crm_writes)
    finally:
        rt.pending.pop(key, None)


def replay_pipeline_dead_letter(rt: Runtime, dead_letter_id: str, actor: str) -> RunResult:
    """Replay a 'pipeline' dead letter. The stored message is handed to the offline fallback like a new one."""
    import json

    row = rt.store.one("SELECT payload FROM dead_letters WHERE id = ?", (dead_letter_id,))
    message_id = json.loads(row["payload"]).get("message_id") if row else None
    msg = rt.pipeline.stored_message(message_id) if message_id else None
    if message_id and msg:
        rt.pending[message_id] = msg
    try:
        return rt.pipeline.replay_failed(dead_letter_id, actor)
    finally:
        if message_id:
            rt.pending.pop(message_id, None)


def resolve_review(rt: Runtime, review_id: str, action: str, actor: str,
                   overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve a review item. A lead that came in through n8n is handed back to the n8n webhook, so n8n stays the
    only writer to HubSpot and the sheet. If n8n cannot be reached, the hand-off becomes a replayable dead letter."""
    from .store import new_id, now_iso

    out = rt.pipeline.resolve_review(review_id, action, actor, overrides)
    payload = out.pop("n8n_payload", None)
    if payload is None:
        return out
    error = ""
    try:
        status = rt.n8n_replay.send(payload)
        error = "" if status < 300 else f"n8n answered HTTP {status}"
    except ValueError as exc:  # no LEAD_AGENT_N8N_REPLAY_URL
        error = str(exc)
    except httpx.HTTPError as exc:
        error = f"n8n unreachable ({type(exc).__name__})"
    lead = rt.store.one("SELECT lead_id FROM review_queue WHERE id = ?", (review_id,))
    lead_id = lead["lead_id"] if lead else None
    out["crm"]["handed_off"] = not error
    if error:
        dl_id = new_id("dl")
        rt.store.insert("dead_letters", {
            "id": dl_id, "lead_id": lead_id, "message_id": None, "target": "n8n: review hand-off", "error": error,
            "attempts": 1, "payload": payload, "idem_key": f"n8n-review:{review_id}", "status": "open",
            "created_at": now_iso(), "updated_at": now_iso()})
        rt.alerts.raise_alert("error", "n8n_failure", f"reviewed lead {lead_id} could not be handed to n8n: {error}")
        out["crm"]["dead_letter_id"] = dl_id
    rt.store.audit("review_handed_to_n8n", {"review_id": review_id, "lead_id": lead_id, "ok": not error}, actor=actor)
    return out
