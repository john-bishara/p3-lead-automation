"""Model clients. No API keys and no SDK: two modes only.

- offline (default; tests, CI, Docker): replays answers recorded from the real model
  (fixtures/llm_recordings/claude_cli/<split>/<key>.json). For a message without a recording, the demo uses a
  deterministic stand-in (the rules extractor dressed as a model answer, labelled "mock"), unless `strict=True`
  (the evaluation), where a missing recording is an empty answer and the message fails closed to human review.
- claude-cli: one non-interactive `claude -p --output-format json` call per request on the developer's own
  Claude Code subscription (local only; no tools, no MCP, no settings, no session files).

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
              fallback: Callable[[str, str, str], Answer] | None) -> LLMClient:
    if mode == "claude-cli":
        return ClaudeCodeCLILLM(model, timeout_s, log_path)
    return RecordedLLM(recordings_dir, log_path, fallback)
