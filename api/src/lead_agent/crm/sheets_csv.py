"""Google-Sheets-style adapter writing to a local CSV with the same columns a lead sheet would have. Idempotent:
a row whose idempotency key is already present is not appended again. A real Google Sheets append
(spreadsheets.values.append) needs a Google Cloud service account; see docs/ARCHITECTURE.md, "Going live"."""

from __future__ import annotations

import csv
import threading
from pathlib import Path

from ..reliability import PermanentError, RetryableError
from .base import CrmRecord

COLUMNS = ["idempotency_key", "lead_id", "received_at", "channel", "tier", "tier_reasons", "name", "company", "email",
           "phone", "need", "budget_eur", "timeline", "urgency", "existing_contact_id"]


class SheetsCsvAdapter:
    name = "sheets"

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self.fail_next = 0  # failure injection for tests / demo: next N writes raise a retryable error

    def _keys(self) -> dict[str, int]:
        if not self.path.exists():
            return {}
        with self.path.open(encoding="utf-8", newline="") as f:
            return {row["idempotency_key"]: i + 2 for i, row in enumerate(csv.DictReader(f))}

    def upsert(self, record: CrmRecord, idem_key: str) -> str:
        with self._lock:
            if self.fail_next > 0:
                self.fail_next -= 1
                raise RetryableError("sheet temporarily unavailable (simulated)")
            if record.lead_id.strip() == "":
                raise PermanentError("missing lead id")
            keys = self._keys()
            if idem_key in keys:
                return f"row-{keys[idem_key]}"
            new = not self.path.exists()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=COLUMNS)
                if new:
                    w.writeheader()
                p = record.payload()
                w.writerow({"idempotency_key": idem_key, "tier_reasons": record.tier_reasons,
                            **{k: ("" if p.get(k) is None else p.get(k)) for k in COLUMNS[1:] if k != "tier_reasons"}})
            return f"row-{len(keys) + 2}"
