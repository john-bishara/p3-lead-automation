"""anthropic-api mode: the monthly spend cap is reserved before each call, kept in the database, and fails closed."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from lead_agent.config import load_settings
from lead_agent.llm import AnthropicAPILLM, MemoryLedger, worst_case_usd
from lead_agent.spend import StoreLedger
from lead_agent.store import Store

PROMPT = "SYSTEM\nYou extract fields.\nUSER\nHallo, wir brauchen eine Waermepumpe."


class FakeMessages:
    def __init__(self, output_tokens: int = 100, fail: bool = False) -> None:
        self.calls = 0
        self.output_tokens = output_tokens
        self.fail = fail

    def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        if self.fail:
            raise TimeoutError("simulated")
        usage = SimpleNamespace(input_tokens=200, output_tokens=self.output_tokens, cache_creation_input_tokens=0,
                                cache_read_input_tokens=0)
        return SimpleNamespace(usage=usage, stop_reason="end_turn", model=kwargs["model"],
                               content=[SimpleNamespace(type="text", text='{"ok": true}')])


def client(messages: FakeMessages) -> Any:
    return SimpleNamespace(messages=messages)


def test_a_call_that_could_break_the_cap_is_not_made() -> None:
    fake = FakeMessages()
    llm = AnthropicAPILLM("claude-haiku-5-5", client=client(fake), ledger=MemoryLedger(worst_case_usd(PROMPT) * 1.5))
    first = llm.complete("extract", "k1", PROMPT)
    assert first and fake.calls == 1
    assert 0 < llm.spent_usd < worst_case_usd(PROMPT)  # the reservation was replaced by the measured cost
    llm.ledger.max_usd = llm.spent_usd + worst_case_usd(PROMPT) * 0.99  # room for less than one worst case
    second = llm.complete("extract", "k2", PROMPT)
    assert second == "" and "cost cap" in second.source and fake.calls == 1


def test_a_timed_out_call_keeps_its_reservation() -> None:
    fake = FakeMessages(fail=True)
    llm = AnthropicAPILLM("claude-haiku-5-5", client=client(fake), ledger=MemoryLedger(1.0))
    answer = llm.complete("extract", "k1", PROMPT)
    assert answer == "" and "TimeoutError" in answer.source
    assert llm.spent_usd == pytest.approx(worst_case_usd(PROMPT))  # a timeout may have been billed: kept booked


def test_the_monthly_cap_survives_a_restart_and_resets_next_month(tmp_path: Path) -> None:
    month = ["2026-12"]
    cap = worst_case_usd(PROMPT) * 2.5
    store = Store(tmp_path / "db.sqlite")
    ledger = StoreLedger(store, cap, month=lambda: month[0])
    first = ledger.reserve(worst_case_usd(PROMPT))
    assert first is not None and ledger.reserve(worst_case_usd(PROMPT)) is not None
    again = StoreLedger(Store(tmp_path / "db.sqlite"), cap, month=lambda: month[0])  # a restarted process
    assert again.reserve(worst_case_usd(PROMPT)) is None
    again.settle(first, 0.0001)  # one call turned out cheap: room again
    assert again.reserve(worst_case_usd(PROMPT)) is not None
    month[0] = "2027-01"
    assert again.spent_usd == 0 and again.reserve(worst_case_usd(PROMPT)) is not None


def test_a_call_that_spans_a_month_change_settles_in_the_month_it_was_booked(tmp_path: Path) -> None:
    month = ["2026-12"]
    ledger = StoreLedger(Store(tmp_path / "db.sqlite"), 1.0, month=lambda: month[0])
    receipt = ledger.reserve(0.01)
    month[0] = "2027-01"
    january = ledger.reserve(0.01)
    ledger.settle(receipt, 0.001)  # the December call finishes in January
    assert ledger.spent_usd == pytest.approx(0.01)  # January keeps its own reservation untouched
    month[0] = "2026-12"
    assert ledger.spent_usd == pytest.approx(0.001)
    assert january is not None


def test_the_worst_case_covers_multibyte_text_and_framing() -> None:
    from lead_agent.cost import estimate_usd
    from lead_agent.llm import FRAMING_TOKENS, MAX_OUTPUT_TOKENS

    text = "مرحبا 你好 👋"
    expected = estimate_usd({"input_tokens": len(text.encode("utf-8")) + FRAMING_TOKENS,
                             "output_tokens": MAX_OUTPUT_TOKENS})
    assert worst_case_usd(text) == expected and len(text.encode("utf-8")) > 2 * len(text)


def test_a_timeout_keeps_its_worst_case_booked_but_a_rejected_call_does_not() -> None:
    class APITimeoutError(Exception):
        pass

    class BadRequestError(Exception):
        pass

    for exc, kept in ((APITimeoutError(), True), (BadRequestError(), False)):
        fake = FakeMessages()
        fake.create = lambda _exc=exc, **kw: (_ for _ in ()).throw(_exc)  # type: ignore[method-assign]
        llm = AnthropicAPILLM("claude-haiku-5-5", client=client(fake), ledger=MemoryLedger(1.0))
        assert llm.complete("extract", "k", PROMPT) == ""
        assert (llm.spent_usd == pytest.approx(worst_case_usd(PROMPT))) is kept


def test_a_non_numeric_cap_is_named_in_the_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEAD_AGENT_MAX_USD_PER_MONTH", "five")
    with pytest.raises(ValueError, match="LEAD_AGENT_MAX_USD_PER_MONTH must be a number"):
        load_settings()


def test_the_mode_needs_a_key_a_priced_model_and_a_sane_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEAD_AGENT_MODE", "anthropic-api")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(ValueError, match="ANTHROPIC_API_KEY"):
        load_settings()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    monkeypatch.setenv("LEAD_AGENT_MODEL", "claude-opus-5-5")
    with pytest.raises(ValueError, match="prices"):
        load_settings()
    monkeypatch.delenv("LEAD_AGENT_MODEL")
    monkeypatch.setenv("LEAD_AGENT_MAX_USD_PER_MONTH", "0")
    with pytest.raises(ValueError, match="MAX_USD_PER_MONTH"):
        load_settings()
    monkeypatch.setenv("LEAD_AGENT_MAX_USD_PER_MONTH", "2.5")
    s = load_settings()
    assert s.mode == "anthropic-api" and s.max_usd_per_month == 2.5


def test_a_cap_hit_sends_the_message_to_review_with_an_alert(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from conftest import HOT_FORM

    from lead_agent.channels import parse_form
    from lead_agent.runtime import build_runtime, ingest

    monkeypatch.setenv("LEAD_AGENT_MODE", "anthropic-api")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-not-a-key")
    monkeypatch.setenv("LEAD_AGENT_MAX_USD_PER_MONTH", "0.000001")  # smaller than any call
    monkeypatch.setenv("LEAD_AGENT_DATA_DIR", str(tmp_path))
    fake = FakeMessages()
    import lead_agent.llm as llm_mod

    real_init = llm_mod.AnthropicAPILLM.__init__

    def init(self: Any, *a: Any, **kw: Any) -> None:
        kw["client"] = client(fake)
        real_init(self, *a, **kw)

    monkeypatch.setattr(llm_mod.AnthropicAPILLM, "__init__", init)
    rt = build_runtime(load_settings(), db_path=tmp_path / "db.sqlite", strict=True)
    out = ingest(rt, parse_form(HOT_FORM))
    assert out["status"] == "review" and fake.calls == 0
    assert rt.store.one("SELECT COUNT(*) AS n FROM alerts WHERE kind = 'model_unavailable'")["n"] == 1
