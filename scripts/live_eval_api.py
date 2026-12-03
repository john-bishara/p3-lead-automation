"""ONE live, cost-measured evaluation run of the agent on the held-out split, through the Anthropic API.

This spends real money (expected about $0.03-0.05 for the 60 held-out messages with claude-haiku-5-5; the hard cap
below stops it long before anything larger). It needs John's explicit yes and an API key, so it refuses to run
unless both flags are given:

    uv run --project api --with anthropic python scripts/live_eval_api.py --i-have-approval --max-usd 0.50

The key comes from ANTHROPIC_API_KEY in the environment; if it is not set there, the script takes that one variable
(and nothing else) from the git-ignored .env in the repo root. The key is never printed or written anywhere. Output: docs/eval/heldout-live-api.json, aggregates only (no per-item answers), with the
measured token counts from the API's `usage` field and the cost at list price. The rules baseline is unchanged.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "docs" / "eval" / "heldout-live-api.json"


def parse(argv: list[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--i-have-approval", action="store_true", help="John approved this paid run")
    ap.add_argument("--max-usd", type=float, default=None, help="hard cost cap in USD (required, at most 2.00)")
    ap.add_argument("--split", choices=("dev", "heldout", "gen"), default="heldout")
    ap.add_argument("--out", type=Path, default=None, help="default: docs/eval/<split>-live-api.json")
    args = ap.parse_args(argv)
    args.out = args.out or ROOT / "docs" / "eval" / f"{args.split}-live-api.json"
    return args


def load_key_from_dotenv(env_file: Path = ROOT / ".env") -> bool:
    """Sets ANTHROPIC_API_KEY from .env only if the environment does not already have it. Returns True if found.
    A plain KEY=VALUE reader (no python-dotenv dependency); every other line of .env is ignored."""
    if os.environ.get("ANTHROPIC_API_KEY"):
        return True
    if not env_file.exists():
        return False
    key = ""
    for line in env_file.read_text(encoding="utf-8").splitlines():  # only this one variable is taken
        name, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and name.strip() == "ANTHROPIC_API_KEY":
            key = value.strip().strip('"').strip("'")
    if key:
        os.environ["ANTHROPIC_API_KEY"] = key
    return bool(key)


def run(args: argparse.Namespace, client: Any = None) -> dict[str, Any]:
    from lead_agent.cost import MODEL
    from lead_agent.eval import evaluate
    from lead_agent.llm import AnthropicAPILLM

    llm = AnthropicAPILLM(MODEL, max_usd=args.max_usd, client=client)
    report = evaluate(getattr(args, "split", "heldout"), agent_llm=llm)
    report["agent"] = f"{MODEL} called live through the Anthropic Messages API (no recordings, no mock)"
    report["cost_note"] = (f"MEASURED tokens from the API usage field x list price of {MODEL}; "
                           "includes draft-reply calls for hot leads; per_lead divides by non-spam messages.")
    report["live_run"] = {"api_calls": llm.calls, "spent_usd_at_list_price": round(llm.spent_usd, 6),
                          "cap_usd": args.max_usd, "cap_reached": llm.spent_usd >= args.max_usd}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return report


def main(argv: list[str], client: Any = None) -> int:
    args = parse(argv)
    if not args.i_have_approval:
        print("Refused: this is a paid API run. Re-run with --i-have-approval once John has said yes.")
        return 2
    if args.max_usd is None or not 0 < args.max_usd <= 2.0:
        print("Refused: give a hard cap with --max-usd (more than 0, at most 2.00).")
        return 2
    if client is None and not load_key_from_dotenv():
        print("Refused: ANTHROPIC_API_KEY is not set (environment or .env).")
        return 2
    report = run(args, client)
    print(json.dumps({"agent": report["systems"]["agent"], "live_run": report["live_run"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
