"""The "doesn't silently break" layer: retries with exponential backoff + jitter, idempotency keys, a dead-letter
queue, alerts, and pseudonymisation for logs. Nothing fails quietly: every give-up becomes a dead letter AND an
alert, every step an audit event."""

from __future__ import annotations

import hashlib
import hmac
import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

import httpx

from .config import RetryPolicy
from .store import Store, new_id, now_iso

T = TypeVar("T")


class RetryableError(Exception):
    """Transient: timeouts, connection errors, HTTP 429 and 5xx. `retry_after_s` honours a Retry-After header."""

    def __init__(self, message: str, retry_after_s: float | None = None) -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class PermanentError(Exception):
    """Will not succeed by retrying (HTTP 4xx other than 429, invalid data): straight to the dead-letter queue."""


@dataclass
class RetryOutcome:
    ok: bool
    value: Any = None
    attempts: int = 0
    error: str = ""
    waits_s: list[float] = field(default_factory=list)


def backoff_delay(attempt: int, policy: RetryPolicy, rng: random.Random) -> float:
    """Full jitter: uniform(0, min(max_delay, base * 2^(attempt-1)))."""
    cap = min(policy.max_delay_s, policy.base_delay_s * (2 ** (attempt - 1)))
    return rng.uniform(0, cap)


def call_with_retry[T](fn: Callable[[], T], policy: RetryPolicy, sleep: Callable[[float], None] = time.sleep,
                    rng: random.Random | None = None) -> RetryOutcome:
    rng = rng or random.Random()  # noqa: S311 - jitter, not cryptography
    out = RetryOutcome(ok=False)
    for attempt in range(1, policy.max_attempts + 1):
        out.attempts = attempt
        try:
            out.value = fn()
            out.ok = True
            return out
        except PermanentError as exc:
            out.error = f"permanent: {exc}"
            return out
        except RetryableError as exc:
            out.error = f"retryable: {exc}"
            if attempt == policy.max_attempts:
                break
            wait = exc.retry_after_s if exc.retry_after_s is not None else backoff_delay(attempt, policy, rng)
            wait = min(wait, policy.max_delay_s)
            out.waits_s.append(round(wait, 3))
            sleep(wait)
    return out


def classify_http(resp: httpx.Response) -> None:
    """Raise the right error class for an HTTP response (no-op on 2xx)."""
    if resp.status_code < 300:
        return
    if resp.status_code == 429 or resp.status_code >= 500:
        ra = resp.headers.get("Retry-After")
        raise RetryableError(f"HTTP {resp.status_code}", float(ra) if ra and ra.replace(".", "").isdigit() else None)
    raise PermanentError(f"HTTP {resp.status_code}: {resp.text[:200]}")


def idempotency_key(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()


def payload_hash(payload: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]


class Pseudonymizer:
    """Keyed hash for logs: the same email always maps to the same token, but the token reveals nothing without
    the salt (GDPR Art. 4(5) pseudonymisation; the salt lives outside the logs)."""

    def __init__(self, salt: str) -> None:
        self._key = salt.encode("utf-8")

    def __call__(self, value: str | None) -> str | None:
        if not value:
            return None
        return "p_" + hmac.new(self._key, value.strip().lower().encode("utf-8"), hashlib.sha256).hexdigest()[:12]


class Alerts:
    """Writes alerts to the store; optionally POSTs them to a webhook (Slack / Teams / n8n). Delivery failures
    are recorded on the alert, never raised."""

    def __init__(self, store: Store, webhook_url: str = "", client: httpx.Client | None = None) -> None:
        self.store = store
        self.webhook_url = webhook_url
        self.client = client

    def raise_alert(self, level: str, kind: str, message: str) -> str:
        alert_id = new_id("al")
        delivered = "not configured"
        if self.webhook_url:
            try:
                client = self.client or httpx.Client(timeout=5)
                resp = client.post(self.webhook_url, json={"level": level, "kind": kind, "text": message})
                delivered = f"HTTP {resp.status_code}"
            except httpx.HTTPError as exc:
                delivered = f"failed ({type(exc).__name__})"
        self.store.insert("alerts", {"id": alert_id, "level": level, "kind": kind, "message": message,
                                     "created_at": now_iso(), "delivered": delivered})
        return alert_id
