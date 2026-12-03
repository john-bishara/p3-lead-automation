"""Model clients. Three modes:

- offline (default; tests, CI, Docker): replays answers recorded from the real model
  (fixtures/llm_recordings/claude_cli/<split>/<key>.json). For a message without a recording, the demo uses a
  deterministic stand-in (the rules extractor dressed as a model answer, labelled "mock"), unless `strict=True`
  (the evaluation), where a missing recording is an empty answer and the message fails closed to human review.
- claude-cli: one non-interactive `claude -p --output-format json` call per request on the developer's own
  Claude Code subscription (local only; no tools, no MCP, no settings, no session files).
- anthropic-api: direct Messages API calls with the official SDK, used only for the live cost-measured evaluation
  (scripts/live_eval_api.py); never the default, never in CI.

Every answer carries its source, token usage and latency. Any failure returns an empty answer (fails closed).
The request log stores a prompt HASH and sizes only, never the message text (data minimisation)."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from .cost import estimate_usd

Runner = Callable[..., Any]


class Answer(str):
    source: str
    usage: dict[str, int]
    latency_ms: int

    def __new__(cls, text: str, source: str, usage: dict[str, int] | None = None, latency_ms: int = 0) -> Answer:
        obj = super().__new__(cls, text)
        obj.source = source
        obj.usage = dict(usage or {})
        obj.latency_ms = latency_ms
        return obj

    @property
    def est_cost_usd(self) -> float:
        return estimate_usd(self.usage)


class LLMClient(Protocol):
    mode: str

    def complete(self, task: str, key: str, prompt: str) -> Answer: ...


def split_prompt(prompt: str) -> tuple[str, str]:
    system, _, user = prompt.partition("\n\n### INPUT\n")
    return system, (user or prompt)


def prompt_sha(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()


class RequestLog:
    _lock = threading.Lock()

    def __init__(self, path: Path | None) -> None:
        self.path = path

    def log(self, task: str, key: str, mode: str, prompt: str, answer: Answer) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({"ts": datetime.now(UTC).isoformat(timespec="seconds"), "task": task, "key": key,
                           "mode": mode, "prompt_sha256": prompt_sha(prompt), "prompt_chars": len(prompt),
                           "answer_chars": len(answer), "source": answer.source, "usage": answer.usage})
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def _usage_from_envelope(data: dict[str, Any]) -> dict[str, int]:
    u = data.get("usage") or {}
    return {
        "input_tokens": int(u.get("input_tokens") or 0),
        "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens") or 0),
        "cache_read_input_tokens": int(u.get("cache_read_input_tokens") or 0),
        "output_tokens": int(u.get("output_tokens") or 0),
    }


class ClaudeCodeCLILLM:
    """claude-cli mode (local testing on the developer's own subscription). The system prompt goes in a temp
    file, the user text on stdin, in an empty temp working directory; the model can only return text."""

    mode = "claude-cli"

    def __init__(self, model: str, timeout_s: float, log_path: Path | None = None,
                 runner: Runner = subprocess.run, exe: str | None = None) -> None:
        self._exe = exe or shutil.which("claude") or "claude"
        self._model = model
        self._timeout = timeout_s
        self._runner = runner
        self._log = RequestLog(log_path)

    def complete(self, task: str, key: str, prompt: str) -> Answer:
        answer = self._call(prompt)
        self._log.log(task, key, self.mode, prompt, answer)
        return answer

    def _call(self, prompt: str) -> Answer:
        system, user = split_prompt(prompt)
        with tempfile.TemporaryDirectory(prefix="lead-agent-cli-") as wd:
            system_file = Path(wd) / "system.txt"
            system_file.write_text(system, encoding="utf-8")
            cmd = [self._exe, "-p", "--output-format", "json", "--model", self._model,
                   "--system-prompt-file", str(system_file), "--tools", "", "--strict-mcp-config",
                   "--disable-slash-commands", "--no-session-persistence", "--setting-sources", ""]
            try:
                proc = self._runner(cmd, input=user, capture_output=True, text=True, encoding="utf-8",
                                    timeout=self._timeout, cwd=wd, check=False)
            except subprocess.TimeoutExpired:
                return Answer("", f"none: claude CLI timed out after {self._timeout:g}s")
            except OSError as exc:
                return Answer("", f"none: claude CLI could not start ({type(exc).__name__})")
        if proc.returncode != 0:
            return Answer("", f"none: claude CLI exit code {proc.returncode}")
        try:
            data = json.loads(proc.stdout)
        except ValueError:
            return Answer("", "none: claude CLI returned non-JSON output")
        if not isinstance(data, dict) or data.get("is_error") or data.get("subtype") != "success":
            return Answer("", "none: claude CLI reported an error")
        model = next(iter(data.get("modelUsage") or {}), self._model)
        return Answer(str(data.get("result", "")), f"model: claude-code-cli ({model})",
                      _usage_from_envelope(data), int(data.get("duration_ms") or 0))


class MemoryLedger:
    """Spend cap for one process run (the live eval script): forgotten on exit."""

    def __init__(self, max_usd: float) -> None:
        self.max_usd = max_usd
        self.spent_usd = 0.0
        self._lock = threading.Lock()

    def reserve(self, usd: float) -> object | None:
        """A receipt to pass to settle(), or None if the reservation would break the cap."""
        with self._lock:
            if self.spent_usd + usd > self.max_usd:
                return None
            self.spent_usd += usd
            return usd

    def settle(self, receipt: object, actual: float) -> None:
        with self._lock:
            self.spent_usd += actual - float(receipt)  # type: ignore[arg-type]


MAX_OUTPUT_TOKENS = 4000
FRAMING_TOKENS = 64  # role markers and message structure around the prompt


def worst_case_usd(prompt: str) -> float:
    """What a call can cost at most: one token per UTF-8 byte of the prompt (no tokenizer produces more tokens than
    bytes; real prompts are 3-4 bytes per token), plus message framing, plus the full output allowance. Reserved
    before the call, so the cap holds even if every call runs long."""
    return estimate_usd({"input_tokens": len(prompt.encode("utf-8")) + FRAMING_TOKENS,
                         "output_tokens": MAX_OUTPUT_TOKENS})


def _may_have_been_billed(exc: Exception) -> bool:
    """A timeout or dropped connection may still have been processed (and billed) on the server; a 4xx was not."""
    try:
        import anthropic  # type: ignore[import-not-found,unused-ignore]

        if isinstance(exc, anthropic.APIConnectionError):  # APITimeoutError is a subclass
            return True
    except ImportError:
        pass
    name = type(exc).__name__  # fakes in tests, and builtin TimeoutError / ConnectionError
    return "Timeout" in name or "Connection" in name


class AnthropicAPILLM:
    """anthropic-api mode: one direct Messages API call per request (official `anthropic` SDK, optional dependency;
    key from ANTHROPIC_API_KEY in the environment, never from a file in this repo). Token counts come from the
    API's own `usage` field.
    Spend cap: before each call the worst-case cost is reserved against the ledger; after it, the reservation is
    replaced by the measured cost. A call that could break the cap is not made. The service uses a ledger kept in
    the database (a monthly cap that survives restarts); the eval script uses an in-memory one. Any refusal, error
    or cap hit returns an empty answer, so the message fails closed to human review (and raises an alert)."""

    mode = "anthropic-api"

    def __init__(self, model: str, max_usd: float = 0.0, timeout_s: float = 60, log_path: Path | None = None,
                 client: Any = None, ledger: Any = None) -> None:
        if client is None:
            try:
                # Optional, not a project dependency: install with `uv sync --project api --group live` or run with
                # `uv run --project api --with anthropic ...`; CI has no anthropic installed.
                import anthropic  # type: ignore[import-not-found,unused-ignore]
            except ImportError as exc:
                raise ValueError("LEAD_AGENT_MODE=anthropic-api needs the anthropic package: "
                                 "uv run --project api --with anthropic ...") from exc
            client = anthropic.Anthropic(timeout=timeout_s, max_retries=2)
        self._client = client
        self._model = model
        self.ledger = ledger if ledger is not None else MemoryLedger(max_usd)
        self.calls = 0
        self._lock = threading.Lock()
        self._log = RequestLog(log_path)

    @property
    def spent_usd(self) -> float:
        return float(self.ledger.spent_usd)

    @property
    def max_usd(self) -> float:
        return float(self.ledger.max_usd)

    def complete(self, task: str, key: str, prompt: str) -> Answer:
        answer = self._call(prompt)
        self._log.log(task, key, self.mode, prompt, answer)
        return answer

    def _call(self, prompt: str) -> Answer:
        reserved = worst_case_usd(prompt)
        receipt = self.ledger.reserve(reserved)
        if receipt is None:
            return Answer("", f"none: cost cap of ${self.max_usd:.2f} reached, call not made")
        with self._lock:
            self.calls += 1
        system, user = split_prompt(prompt)
        started = datetime.now(UTC)
        try:
            resp = self._client.messages.create(model=self._model, max_tokens=MAX_OUTPUT_TOKENS, system=system,
                                                messages=[{"role": "user", "content": user}])
        except Exception as exc:  # any SDK/network error fails closed; the type is kept, never the payload
            # a rejected request costs nothing; a timeout may have run anyway, so its worst case stays booked
            self.ledger.settle(receipt, reserved if _may_have_been_billed(exc) else 0.0)
            return Answer("", f"none: API call failed ({type(exc).__name__})")
        latency = int((datetime.now(UTC) - started).total_seconds() * 1000)
        try:
            u = resp.usage
            usage = {"input_tokens": int(u.input_tokens or 0),
                     "cache_creation_input_tokens": int(getattr(u, "cache_creation_input_tokens", 0) or 0),
                     "cache_read_input_tokens": int(getattr(u, "cache_read_input_tokens", 0) or 0),
                     "output_tokens": int(u.output_tokens or 0)}
        except Exception:  # no readable usage: keep the worst case booked
            self.ledger.settle(receipt, reserved)
            return Answer("", "none: API answer had no usage data")
        self.ledger.settle(receipt, estimate_usd(usage))
        if resp.stop_reason == "refusal":
            return Answer("", "none: model refused", usage, latency)
        text = "".join(b.text for b in resp.content if getattr(b, "type", "") == "text")
        return Answer(text, f"model: anthropic-api ({resp.model})", usage, latency)


class RecordedLLM:
    """Replays recorded real-model answers. `fallback` answers for keys without a recording (demo only)."""

    mode = "offline"

    def __init__(self, recordings_dir: Path, log_path: Path | None = None,
                 fallback: Callable[[str, str, str], Answer] | None = None) -> None:
        self.recordings_dir = recordings_dir
        self._fallback = fallback
        self._log = RequestLog(log_path)

    def _recording(self, key: str) -> dict[str, Any]:
        path = (self.recordings_dir / f"{key}.json")
        if not path.resolve().is_relative_to(self.recordings_dir.resolve()) or not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}

    def complete(self, task: str, key: str, prompt: str) -> Answer:
        rec = self._recording(key).get(task)
        if isinstance(rec, dict) and rec.get("prompt_sha256") == prompt_sha(prompt):
            answer = Answer(str(rec.get("raw", "")), f"model (recorded): {rec.get('model', '?')}",
                            {k: int(v) for k, v in (rec.get("usage") or {}).items()}, int(rec.get("latency_ms") or 0))
        elif isinstance(rec, dict):
            answer = Answer("", "none: recording exists but the prompt changed since it was recorded")
        elif self._fallback is not None:
            answer = self._fallback(task, key, prompt)
        else:
            answer = Answer("", "none: no recorded model answer for this message")
        self._log.log(task, key, self.mode, prompt, answer)
        return answer


def build_llm(mode: str, *, model: str, timeout_s: float, recordings_dir: Path, log_path: Path | None,
              fallback: Callable[[str, str, str], Answer] | None, ledger: Any = None) -> LLMClient:
    if mode == "anthropic-api":
        return AnthropicAPILLM(model, timeout_s=timeout_s, log_path=log_path, ledger=ledger)
    if mode == "claude-cli":
        return ClaudeCodeCLILLM(model, timeout_s, log_path)
    return RecordedLLM(recordings_dir, log_path, fallback)
