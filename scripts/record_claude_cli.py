"""Record real model answers for a dataset split via the local Claude Code CLI (claude-cli mode, the developer's
own subscription; no API key). Resumable: answers already recorded for the SAME prompt are reused, not re-asked.
The recordings store only the answer text, model, token usage, latency and the prompt hash (no session ids, no
paths). The eval replays them offline.

    uv run --project api python scripts/record_claude_cli.py --split dev
    uv run --project api python scripts/record_claude_cli.py --split heldout --only ho-007   # re-record one item
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

from lead_agent.config import load_settings
from lead_agent.dataset import load_messages, to_inbound
from lead_agent.llm import Answer, ClaudeCodeCLILLM, prompt_sha
from lead_agent.runtime import build_runtime


class RecordingLLM:
    mode = "claude-cli"

    def __init__(self, inner: ClaudeCodeCLILLM, out_dir: Path) -> None:
        self.inner = inner
        self.out_dir = out_dir
        self.calls = 0
        self.failures: list[str] = []

    def complete(self, task: str, key: str, prompt: str) -> Answer:
        path = self.out_dir / f"{key}.json"
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        rec = data.get(task)
        sha = prompt_sha(prompt)
        if isinstance(rec, dict) and rec.get("prompt_sha256") == sha and rec.get("raw"):
            return Answer(rec["raw"], f"model (recorded): {rec['model']}", rec.get("usage"), rec.get("latency_ms", 0))
        answer = self.inner.complete(task, key, prompt)
        self.calls += 1
        if not answer:
            self.failures.append(f"{key}/{task}: {answer.source}")
            return answer
        model = answer.source.split("(")[-1].rstrip(")") if "(" in answer.source else "unknown"
        data[task] = {"raw": str(answer), "model": model, "source": "claude-code-cli", "usage": answer.usage,
                      "latency_ms": answer.latency_ms, "prompt_sha256": sha,
                      "recorded_at": datetime.now(UTC).isoformat(timespec="seconds")}
        self.out_dir.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
        return answer


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=("dev", "heldout", "gen"), required=True)
    ap.add_argument("--only", nargs="*", default=None)
    args = ap.parse_args()
    settings = load_settings()
    out_dir = settings.fixtures_dir / "llm_recordings" / "claude_cli" / args.split
    with tempfile.TemporaryDirectory(prefix="lead-record-") as tmp:
        s = replace(settings, mode="offline", data_dir=Path(tmp))
        rt = build_runtime(s, system="agent", split=args.split, strict=True, sleep=lambda _x: None, seed=1)
        rec = RecordingLLM(ClaudeCodeCLILLM(settings.model, settings.cli_timeout_s, None), out_dir)
        rt.pipeline.llm = rec
        for item in load_messages(settings.fixtures_dir, args.split):
            if args.only and item["id"] not in args.only:
                continue
            res = rt.pipeline.ingest(to_inbound(item), key=item["id"])
            print(f"{item['id']}: {res.status}", flush=True)
        rt.store._conn.close()
    print(f"model calls: {rec.calls}, failures: {len(rec.failures)}")
    for f in rec.failures:
        print("  FAILED", f)
    return 1 if rec.failures else 0


if __name__ == "__main__":
    sys.exit(main())
