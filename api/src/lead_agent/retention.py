"""Retention job: `python -m lead_agent.retention` (schedule daily with cron or an n8n Schedule node).

Blanks message payloads and texts, extracted fields, draft bodies and closed dead-letter payloads older than
LEAD_AGENT_RETENTION_DAYS, and deletes outbox files older than that. The pseudonymised audit trail and run metrics
stay. Records already written to the CRM / lead sheet follow the CRM's own retention settings."""

from __future__ import annotations

import time
from pathlib import Path

from .config import load_settings
from .store import Store


def purge_outbox(outbox: Path, days: int, now: float | None = None) -> int:
    if not outbox.exists():
        return 0
    cutoff = (now or time.time()) - days * 86400
    removed = 0
    for f in [*outbox.glob("*.eml"), *outbox.glob("followups/*.eml")]:  # approved replies and follow-ups
        if f.stat().st_mtime < cutoff:
            f.unlink()
            removed += 1
    return removed


def main() -> None:
    s = load_settings()
    messages = Store(s.db_path).purge_older_than(s.retention_days)
    files = purge_outbox(s.outbox_dir, s.retention_days)
    print(f"purged {messages} message(s) and {files} outbox file(s) older than {s.retention_days} days")


if __name__ == "__main__":
    main()
