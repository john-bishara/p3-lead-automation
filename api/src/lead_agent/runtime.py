"""Wires one complete system: store, CRM adapters (mock HubSpot + CSV sheet by default; the real HubSpot and Google
Sheets clients when LEAD_AGENT_HUBSPOT / LEAD_AGENT_SHEETS = live), writer, alerts, model client, pipeline.
Used by the API, the evaluation and the scripts, so all three run exactly the same code."""

from __future__ import annotations

import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .config import RetryPolicy, Settings
from .crm import CrmAdapter, CrmWriter, HubSpotAdapter, MockHubSpot, SheetsCsvAdapter
from .crm.sheets_google import GoogleSheetsAdapter
from .dataset import load_contacts
from .extract_llm import mock_answer_from_rules
from .llm import Answer, LLMClient, build_llm
from .models import InboundMessage
from .pipeline import Pipeline, RunResult, seed_contacts
from .reliability import Alerts, PermanentError, RetryableError, RetryOutcome, call_with_retry
from .spend import StoreLedger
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
    """Sends a lead's original input back to the n8n form webhook (LEAD_AGENT_N8N_REPLAY_URL): replays of n8n dead
    letters, and leads that n8n must write after a review or a pipeline replay."""

    url: str
    client: httpx.Client
    policy: RetryPolicy = field(default_factory=RetryPolicy)
    sleep: Callable[[float], None] = time.sleep

    def send(self, payload: dict[str, object]) -> int:
        if not self.url:
            raise ValueError("set LEAD_AGENT_N8N_REPLAY_URL (the n8n form webhook) to replay n8n dead letters")
        return self.client.post(self.url, json=payload).status_code

    def send_with_retry(self, payload: dict[str, object]) -> RetryOutcome:
        """Retries timeouts, connection errors, 429 and 5xx with backoff; a 4xx or a missing URL fails at once."""
        def once() -> int:
            try:
                status = self.send(payload)
            except httpx.HTTPError as exc:
                raise RetryableError(f"n8n unreachable ({type(exc).__name__})") from exc
            except ValueError as exc:
                raise PermanentError(str(exc)) from exc
            if status == 429 or status >= 500:
                raise RetryableError(f"n8n answered HTTP {status}")
            if status >= 300:
                raise PermanentError(f"n8n answered HTTP {status}")
            return status

        return call_with_retry(once, self.policy, sleep=self.sleep)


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
                    log_path=settings.llm_log_path, fallback=None if strict else mock_fallback(pending),
                    ledger=StoreLedger(store, settings.max_usd_per_month) if settings.mode == "anthropic-api" else None)
    pipeline = Pipeline(settings, store, writer, alerts, llm, system=system)
    replay = N8nReplay(settings.n8n_replay_url, httpx.Client(timeout=10), settings.retry, sleep)
    return Runtime(settings, store, hubspot, sheet, alerts, writer, llm, pipeline, pending, replay)


def ingest(rt: Runtime, msg: InboundMessage, key: str | None = None, actor: str = "system") -> dict[str, object]:
    return run_pipeline(rt, msg, key, actor).public()


def receive(rt: Runtime, msg: InboundMessage, key: str | None = None, actor: str = "system") -> dict[str, object]:
    """An inbound channel message. Inline mode (default): processed in this request. Background mode: stored with
    its job and answered at once ("queued"); the worker does the model call and the CRM writes."""
    if rt.settings.worker_mode == "background":
        return rt.pipeline.accept(msg, key, actor).public()
    return ingest(rt, msg, key, actor)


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
    row = rt.store.one("SELECT payload FROM dead_letters WHERE id = ?", (dead_letter_id,))
    message_id = json.loads(row["payload"]).get("message_id") if row else None
    msg = rt.pipeline.stored_message(message_id) if message_id else None
    if message_id and msg:
        rt.pending[message_id] = msg
    try:
        result = rt.pipeline.replay_failed(dead_letter_id, actor)
    finally:
        if message_id:
            rt.pending.pop(message_id, None)
    if result.handoff_dead_letter_id:  # n8n writes this lead: send it there (stays a dead letter if that fails)
        deliver_n8n_handoff(rt, result.handoff_dead_letter_id, actor)
    return result


def deliver_n8n_handoff(rt: Runtime, dead_letter_id: str, actor: str) -> dict[str, Any]:
    """Send a queued hand-off (an open 'n8n: ...' dead letter) to n8n, with retries. Delivered: the row is removed.
    Not delivered: it stays an open dead letter with the error and an alert, and can be replayed from the list."""
    from .store import now_iso

    row = rt.store.one("SELECT * FROM dead_letters WHERE id = ?", (dead_letter_id,))
    if row is None:
        raise KeyError(dead_letter_id)
    outcome = rt.n8n_replay.send_with_retry(json.loads(row["payload"]))
    attempts = (row["attempts"] or 0) + outcome.attempts
    if outcome.ok:
        with rt.store.tx() as c:
            c.execute("DELETE FROM dead_letters WHERE id = ?", (dead_letter_id,))
    else:
        rt.store.update("dead_letters", "id", dead_letter_id, error=outcome.error or "not delivered",
                        attempts=attempts, updated_at=now_iso())
        rt.alerts.raise_alert("error", "n8n_failure", f"lead {row['lead_id']} could not be handed to n8n "
                                                      f"after {outcome.attempts} attempt(s): {outcome.error}")
    rt.store.audit("handed_to_n8n", {"dead_letter_id": dead_letter_id, "lead_id": row["lead_id"],
                                     "target": row["target"], "ok": outcome.ok, "attempts": outcome.attempts},
                   actor=actor)
    out: dict[str, Any] = {"handed_off": outcome.ok, "attempts": outcome.attempts}
    if not outcome.ok:
        out["dead_letter_id"] = dead_letter_id
        out["error"] = outcome.error
    return out


def resolve_review(rt: Runtime, review_id: str, action: str, actor: str,
                   overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Resolve a review item. A lead that came in through n8n is handed back to the n8n webhook, so n8n stays the
    only writer to HubSpot and the sheet. The hand-off is queued as a dead letter first, so it cannot be lost."""
    out = rt.pipeline.resolve_review(review_id, action, actor, overrides)
    dl_id = out.pop("n8n_dead_letter_id", None)
    if dl_id:
        out["crm"].update(deliver_n8n_handoff(rt, dl_id, actor))
    return out
