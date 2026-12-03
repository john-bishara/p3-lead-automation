"""Login for people, a service key for n8n.

People sign in with a user name and password (users come from LEAD_AGENT_USERS; passwords are stored as PBKDF2
hashes). A successful login returns a signed session token that expires; the UI keeps it in an httpOnly cookie and
its server-side proxy sends it as `Authorization: Session <token>`. The signed-in user is the actor in the audit log
and on approved replies, so nobody can claim to be someone else by setting a header.

n8n is not a person: it sends the reviewer key (`Authorization: Bearer <key>`) and acts as "n8n".
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any

ROLES = ("reviewer", "admin")
PBKDF2_ITERATIONS = 200_000
SESSION_TTL_SECONDS = 8 * 3600
# The offline demo has one built-in account. load_settings refuses it when a live CRM backend is selected.
DEMO_USER, DEMO_PASSWORD = "demo", "demo-password-change-me"
# Login throttling: after MAX_FAILURES wrong passwords for one user name (since its last success, or since a day
# without failures), that name is locked; each further failure doubles the lock, up to MAX_LOCK_SECONDS.
# At most MAX_CONCURRENT_LOGINS password checks run at once.
MAX_FAILURES = 5
FIRST_LOCK_SECONDS = 30
MAX_LOCK_SECONDS = 15 * 60
MAX_CONCURRENT_LOGINS = 4
FORGIVE_AFTER_SECONDS = 24 * 3600  # failures are forgotten after a day with no failure and no lock


@dataclass(frozen=True)
class User:
    name: str
    role: str
    password_hash: str


@dataclass(frozen=True)
class Principal:
    """Who is calling: a signed-in person, or the n8n service."""

    name: str
    role: str  # reviewer | admin | service

    @property
    def is_person(self) -> bool:
        return self.role != "service"


def hash_password(password: str, salt: str | None = None, iterations: int = PBKDF2_ITERATIONS) -> str:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), iterations).hex()
    return f"pbkdf2_sha256${iterations}${salt}${digest}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, digest = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    candidate = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), int(iterations)).hex()
    return hmac.compare_digest(candidate.encode(), digest.encode())


# checked when the user name is unknown, so a wrong name takes as long as a wrong password
DUMMY_HASH = hash_password("no such user", salt="lead-desk-dummy")


@dataclass
class _Name:
    failures: int = 0  # since the last success, or since a full window passed with no failure
    last_failure: float = 0.0
    locked_until: float = 0.0
    checking: bool = False  # a password check for this name is running


@dataclass
class LoginThrottle:
    """Slows down password guessing (in memory, per API process: run one worker). A locked name gets 429 without
    its password being checked. Only one check per name runs at a time, so parallel requests cannot squeeze extra
    guesses in when a lock ends. The global cap keeps parallel guesses from tying up the server with hashing."""

    clock: Any = time.monotonic
    _names: dict[str, _Name] = field(default_factory=dict)
    _slots: threading.BoundedSemaphore = field(
        default_factory=lambda: threading.BoundedSemaphore(MAX_CONCURRENT_LOGINS))
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _calls: int = 0

    @staticmethod
    def _key(username: str) -> str:
        return username.strip().lower()

    def _prune(self, now: float) -> None:
        self._calls += 1
        if self._calls % 1000 == 0:  # forget names with no failure in the last window and no lock
            self._names = {k: v for k, v in self._names.items()
                           if v.checking or max(v.last_failure, v.locked_until) > now - FORGIVE_AFTER_SECONDS}

    def begin(self, username: str) -> int:
        """Reserve this name for one password check. Returns 0 if the check may run (call end() afterwards), else
        the seconds to wait: the name is locked, or another check for it is still running."""
        now = self.clock()
        with self._lock:
            self._prune(now)
            state = self._names.setdefault(self._key(username), _Name())
            if state.locked_until > now:
                return max(1, int(state.locked_until - now + 0.999))
            if state.checking:
                return 1
            state.checking = True
            return 0

    def end(self, username: str, ok: bool) -> None:
        now = self.clock()
        with self._lock:
            state = self._names.setdefault(self._key(username), _Name())
            state.checking = False
            if ok:
                state.failures, state.locked_until = 0, 0.0
                return
            # forgiven only after a long quiet period that starts when the lock ends (longer than any lock, so waiting
            # out a lock never resets the count)
            if now - max(state.last_failure, state.locked_until) > FORGIVE_AFTER_SECONDS:
                state.failures = 0
            state.failures += 1
            state.last_failure = now
            over = state.failures - MAX_FAILURES
            if over >= 0:
                state.locked_until = now + min(FIRST_LOCK_SECONDS * 2**over, MAX_LOCK_SECONDS)

    def retry_after(self, username: str) -> int:
        """Seconds until this name may try again (0 = now)."""
        with self._lock:
            state = self._names.get(self._key(username))
            return max(0, int(state.locked_until - self.clock() + 0.999)) if state else 0

    def acquire(self) -> bool:
        return self._slots.acquire(blocking=False)

    def release(self) -> None:
        self._slots.release()


def parse_users(spec: str) -> dict[str, User]:
    """LEAD_AGENT_USERS: comma-separated `name:role:hash` entries (make a hash with scripts/hash_password.py)."""
    users: dict[str, User] = {}
    for entry in filter(None, (e.strip() for e in spec.split(","))):
        parts = entry.split(":", 2)
        if len(parts) != 3 or parts[1] not in ROLES or not parts[2].startswith("pbkdf2_sha256$"):
            raise ValueError("LEAD_AGENT_USERS entries must look like name:reviewer|admin:pbkdf2_sha256$...")
        users[parts[0]] = User(parts[0], parts[1], parts[2])
    if not users:
        raise ValueError("LEAD_AGENT_USERS is set but lists no users")
    return users


def demo_users() -> dict[str, User]:
    # fixed salt so the demo account costs one hash at start-up, not a random one per process
    return {DEMO_USER: User(DEMO_USER, "admin", hash_password(DEMO_PASSWORD, salt="lead-desk-demo"))}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _session_key(secret: str) -> bytes:
    # a key of its own, derived from the approval secret, so a session token can never pass as an approval token
    return hmac.new(secret.encode(), b"lead-desk session v1", hashlib.sha256).digest()


def issue_session(secret: str, user: User, now: float | None = None, ttl: int = SESSION_TTL_SECONDS) -> tuple[str, int]:
    exp = int((now or time.time()) + ttl)
    body = _b64(json.dumps({"u": user.name, "r": user.role, "exp": exp}, separators=(",", ":")).encode())
    sig = _b64(hmac.new(_session_key(secret), body.encode(), hashlib.sha256).digest())
    return f"s1.{body}.{sig}", exp


def read_session(secret: str, token: str, users: dict[str, User], now: float | None = None) -> Principal | None:
    """The signed-in user, or None if the token is malformed, forged, expired, or its user no longer exists."""
    try:
        version, body, sig = token.split(".")
    except ValueError:
        return None
    if version != "s1":
        return None
    expected = _b64(hmac.new(_session_key(secret), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(sig.encode(), expected.encode()):  # bytes: a non-ASCII str would raise TypeError
        return None
    try:
        claims = json.loads(_unb64(body))
    except ValueError:
        return None
    if not isinstance(claims, dict) or int(claims.get("exp", 0)) <= (now or time.time()):
        return None
    user = users.get(str(claims.get("u")))
    if user is None or user.role != claims.get("r"):  # removed, or role changed since the login
        return None
    return Principal(user.name, user.role)
