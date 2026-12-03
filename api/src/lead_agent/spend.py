"""Monthly model spend cap kept in the database, so a restart does not reset it.

Each call first reserves its worst-case cost with one conditional UPDATE (it fails if the month's total would go
over the cap), then replaces the reservation with the measured cost. Two API processes sharing the database cannot
both slip past the cap, because the check and the reservation are one statement."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import NamedTuple

from .store import Store


def this_month() -> str:
    return datetime.now(UTC).strftime("%Y-%m")


class Receipt(NamedTuple):
    month: str
    usd: float


class StoreLedger:
    def __init__(self, store: Store, max_usd: float, month: Callable[[], str] = this_month) -> None:
        self.store = store
        self.max_usd = max_usd
        self._month = month

    @property
    def spent_usd(self) -> float:
        row = self.store.one("SELECT usd FROM model_spend WHERE month = ?", (self._month(),))
        return float(row["usd"]) if row else 0.0

    def reserve(self, usd: float) -> object | None:
        """A receipt (the month and amount booked) for settle(), or None if the month's cap would be broken."""
        month = self._month()
        with self.store.tx() as c:
            c.execute("INSERT OR IGNORE INTO model_spend (month, usd) VALUES (?, 0)", (month,))
            cur = c.execute("UPDATE model_spend SET usd = usd + ? WHERE month = ? AND usd + ? <= ?",
                            (usd, month, usd, self.max_usd))
            return Receipt(month, usd) if cur.rowcount == 1 else None

    def settle(self, receipt: object, actual: float) -> None:
        """Replace the reservation with the measured cost, in the month it was booked in (also after a month
        change during the call)."""
        if not isinstance(receipt, Receipt):
            raise TypeError("settle() needs the receipt reserve() returned")
        month, reserved = receipt
        with self.store.tx() as c:
            c.execute("UPDATE model_spend SET usd = MAX(0, usd + ?) WHERE month = ?", (actual - reserved, month))
