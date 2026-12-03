"""The live API evaluation path, with a fake Anthropic client: no network, no key, no cost."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from lead_agent.llm import AnthropicAPILLM

ROOT = Path(__file__).resolve().parents[2]


class FakeMessages:
    def __init__(self, text: str = "{}", stop: str = "end_turn", fail: bool = False) -> None:
        self.text, self.stop, self.fail, self.calls = text, stop, fail, []

    def create(self, **kw: Any) -> Any:
        self.calls.append(kw)
        if self.fail:
            raise TimeoutError("simulated")
        usage = SimpleNamespace(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0,
                                cache_read_input_tokens=0)
        return SimpleNamespace(content=[SimpleNamespace(type="text", text=self.text)], stop_reason=self.stop,
                               usage=usage, model="claude-haiku-5-5")


def client(**kw: Any) -> Any:
    return SimpleNamespace(messages=FakeMessages(**kw))


def test_answer_carries_measured_usage_and_splits_system_from_input() -> None:
    c = client(text='{"ok": true}')
    llm = AnthropicAPILLM("claude-haiku-5-5", max_usd=1.0, client=c)
    a = llm.complete("extract", "k1", "SYSTEM RULES\n\n### INPUT\nhello")
    assert str(a) == '{"ok": true}' and a.source.startswith("model: anthropic-api")
    assert a.usage == {"input_tokens": 1000, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
                       "output_tokens": 200}
    sent = c.messages.calls[0]
    assert sent["system"] == "SYSTEM RULES" and sent["messages"] == [{"role": "user", "content": "hello"}]
    assert abs(llm.spent_usd - (1000 * 0.10 + 200 * 0.50) / 1e6) < 1e-12


def test_cost_cap_stops_further_calls_and_fails_closed() -> None:
    c = client()
    from lead_agent.llm import worst_case_usd

    # each call reserves its worst case before it is made; after the first ($0.0002 measured) there is not room for
    # another worst case
    llm = AnthropicAPILLM("m", max_usd=0.0002 + worst_case_usd("p") * 0.99, client=c)
    llm.complete("t", "a", "p")
    capped = llm.complete("t", "b", "p")
    assert str(capped) == "" and "cost cap" in capped.source and len(c.messages.calls) == 1


def test_refusal_and_errors_fail_closed_with_empty_answers() -> None:
    refused = AnthropicAPILLM("m", 1.0, client=client(stop="refusal")).complete("t", "k", "p")
    assert str(refused) == "" and refused.source == "none: model refused"
    failed = AnthropicAPILLM("m", 1.0, client=client(fail=True)).complete("t", "k", "p")
    assert str(failed) == "" and failed.source == "none: API call failed (TimeoutError)"


def _script() -> Any:
    spec = importlib.util.spec_from_file_location("live_eval_api", ROOT / "scripts" / "live_eval_api.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_script_refuses_without_approval_or_cap(tmp_path: Path) -> None:
    mod = _script()
    out = str(tmp_path / "x.json")
    assert mod.main(["--max-usd", "0.5", "--out", out]) == 2
    assert mod.main(["--i-have-approval", "--out", out]) == 2
    assert mod.main(["--i-have-approval", "--max-usd", "5", "--out", out]) == 2
    assert not (tmp_path / "x.json").exists()


def test_script_end_to_end_with_fake_client_writes_aggregates_only(tmp_path: Path) -> None:
    mod = _script()
    out = tmp_path / "live.json"
    assert mod.main(["--i-have-approval", "--max-usd", "0.5", "--out", str(out)], client=client(text="not json")) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["split"] == "heldout" and "MEASURED" in report["cost_note"]
    assert report["live_run"]["api_calls"] > 0 and report["live_run"]["cap_reached"] is False
    assert report["systems"]["agent"]["tokens"]["input_tokens"] > 0
    assert "items" not in report and "diffs" not in json.dumps(report)


def test_live_client_also_answers_the_reply_draft_calls(tmp_path: Path) -> None:
    """The live run must measure BOTH calls per hot lead: the pipeline uses one client for extraction and drafts."""
    from lead_agent.config import load_settings
    from lead_agent.eval import run_system

    seen: list[str] = []

    class Spy:
        mode = "anthropic-api"

        def __init__(self, inner: Any) -> None:
            self.inner = inner

        def complete(self, task: str, key: str, prompt: str) -> Any:
            seen.append(task)
            return self.inner.complete(task, key, prompt)

    from lead_agent.llm import RecordedLLM  # replay the real recordings through the spy: valid hot extractions
    s = load_settings()
    rec = RecordedLLM(s.fixtures_dir / "llm_recordings" / "claude_cli" / "dev", None, fallback=None)
    run_system(s, "dev", "agent", agent_llm=Spy(rec))
    assert "draft" in seen and any(t != "draft" for t in seen)


def test_key_comes_from_the_environment_first_then_only_that_variable_from_dotenv(tmp_path: Path, monkeypatch: Any
                                                                                   ) -> None:
    mod = _script()
    env_file = tmp_path / ".env"
    env_file.write_text("ANTHROPIC_API_KEY" + "=from-file\nOTHER_SECRET=nope\n", encoding="utf-8")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "from-env")
    assert mod.load_key_from_dotenv(env_file) and mod.os.environ["ANTHROPIC_API_KEY"] == "from-env"
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.delenv("OTHER_SECRET", raising=False)
    assert mod.load_key_from_dotenv(env_file) and mod.os.environ["ANTHROPIC_API_KEY"] == "from-file"
    assert "OTHER_SECRET" not in mod.os.environ
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert mod.load_key_from_dotenv(tmp_path / "missing.env") is False
