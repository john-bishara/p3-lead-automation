"""Wires one complete system: store, CRM adapters (mock HubSpot + CSV sheet), writer, alerts, model client,
pipeline. Used by the API, the evaluation and the scripts, so all three run exactly the same code."""

from __future__ import annotations

import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .config import Settings
from .crm import CrmWriter, HubSpotAdapter, MockHubSpot, SheetsCsvAdapter
from .dataset import load_contacts
from .extract_llm import mock_answer_from_rules
from .llm import Answer, LLMClient, build_llm
from .models import InboundMessage
from .pipeline import Pipeline, seed_contacts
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


@dataclass
class Runtime:
    settings: Settings
    store: Store
    hubspot: MockHubSpot
    sheet: SheetsCsvAdapter
    alerts: Alerts
    writer: CrmWriter
    llm: LLMClient
    pipeline: Pipeline
    pending: dict[str, InboundMessage]  # messages handed to the offline mock fallback, by key


def build_runtime(settings: Settings, *, system: str = "agent", split: str = "dev", strict: bool = False,
                  db_path: Path | str | None = None, sleep: Callable[[float], None] = time.sleep,
                  seed: int | None = None) -> Runtime:
    store = Store(db_path or settings.db_path)
    seed_contacts(store, load_contacts(settings.fixtures_dir))
    hubspot = MockHubSpot()
    sheet = SheetsCsvAdapter(settings.csv_path)
    alerts = Alerts(store, settings.alert_webhook_url)
    writer = CrmWriter(store, [HubSpotAdapter.for_mock(hubspot), sheet], settings.retry, alerts, sleep=sleep,
                       rng=random.Random(seed) if seed is not None else None)  # noqa: S311
    pending: dict[str, InboundMessage] = {}
    llm = build_llm(settings.mode, model=settings.model, timeout_s=settings.cli_timeout_s,
                    recordings_dir=settings.fixtures_dir / "llm_recordings" / "claude_cli" / split,
                    log_path=settings.llm_log_path, fallback=None if strict else mock_fallback(pending))
    pipeline = Pipeline(settings, store, writer, alerts, llm, system=system)
    return Runtime(settings, store, hubspot, sheet, alerts, writer, llm, pipeline, pending)


def ingest(rt: Runtime, msg: InboundMessage, key: str | None = None, actor: str = "system") -> dict[str, object]:
    from .store import new_id

    key = key or new_id("msg")
    rt.pending[key] = msg
    try:
        return rt.pipeline.ingest(msg, key=key, actor=actor).public()
    finally:
        rt.pending.pop(key, None)
