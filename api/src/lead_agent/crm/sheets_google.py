"""Real Google Sheets adapter (LEAD_AGENT_SHEETS=live): appends one row per lead with the same columns as the CSV
stand-in, through the Sheets v4 values API, authenticated as a Google Cloud service account.

Auth: a service-account JSON key file (path in LEAD_AGENT_GOOGLE_SA_FILE, kept outside the repo). We sign a short
JWT with its private key (RS256) and swap it for a 1-hour access token, cached until shortly before it expires.
The sheet must be shared with the service account's client_email (as Editor).

Idempotent like the CSV adapter: column A holds the idempotency key; a key already in column A is not appended
again. Errors: 429, 5xx and timeouts are retryable (the CrmWriter retries them); 401/403/404 and a rejected key are
permanent, with a message that says what to fix."""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from ..reliability import PermanentError, RetryableError, classify_http
from .base import CrmRecord
from .sheets_csv import COLUMNS

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 - a URL, not a secret
SHEETS_API = "https://sheets.googleapis.com/v4/spreadsheets"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _request(client: httpx.Client, method: str, url: str, **kw: Any) -> httpx.Response:
    try:
        return client.request(method, url, **kw)
    except httpx.TimeoutException as exc:
        raise RetryableError(f"timeout ({type(exc).__name__})") from exc
    except httpx.TransportError as exc:
        raise RetryableError(f"transport error ({type(exc).__name__})") from exc


class ServiceAccountTokens:
    def __init__(self, info: dict[str, str], client: httpx.Client, now: Callable[[], float] = time.time) -> None:
        self.email = info["client_email"]
        self.token_uri = info.get("token_uri") or TOKEN_URI
        key = serialization.load_pem_private_key(info["private_key"].encode(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise ValueError("service account key must be an RSA private key")
        self._key = key
        self.client = client
        self.now = now
        self._token = ""
        self._expires = 0.0
        self._lock = threading.Lock()

    @classmethod
    def from_file(cls, path: str, client: httpx.Client) -> ServiceAccountTokens:
        if not path or not Path(path).is_file():
            raise ValueError("LEAD_AGENT_SHEETS=live needs LEAD_AGENT_GOOGLE_SA_FILE (path to a service-account key)")
        return cls(json.loads(Path(path).read_text(encoding="utf-8")), client)

    def _assertion(self) -> str:
        iat = int(self.now())
        header = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        claims = _b64(json.dumps({"iss": self.email, "scope": SCOPE, "aud": self.token_uri, "iat": iat,
                                  "exp": iat + 3600}).encode())
        sig = self._key.sign(f"{header}.{claims}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{header}.{claims}.{_b64(sig)}"

    def get(self) -> str:
        with self._lock:
            if self._token and self.now() < self._expires - 60:
                return self._token
            resp = _request(self.client, "POST", self.token_uri, data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": self._assertion()})
            if resp.status_code == 429 or resp.status_code >= 500:
                classify_http(resp)
            if resp.status_code >= 300:
                raise PermanentError(f"Google token request failed (HTTP {resp.status_code}): check the "
                                     "service-account key in LEAD_AGENT_GOOGLE_SA_FILE")
            data = resp.json()
            self._token = str(data["access_token"])
            self._expires = self.now() + float(data.get("expires_in", 3600))
            return self._token


class GoogleSheetsAdapter:
    name = "sheets"

    def __init__(self, spreadsheet_id: str, range_: str, tokens: ServiceAccountTokens, client: httpx.Client) -> None:
        if not spreadsheet_id:
            raise ValueError("LEAD_AGENT_SHEETS=live needs LEAD_AGENT_SHEETS_ID (the id in the sheet's URL)")
        self.spreadsheet_id = spreadsheet_id
        self.range = range_
        self.tab = range_.split("!", 1)[0]
        self.tokens = tokens
        self.client = client
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, spreadsheet_id: str, range_: str, sa_file: str, timeout_s: float = 10
                      ) -> GoogleSheetsAdapter:
        client = httpx.Client(timeout=timeout_s)
        return cls(spreadsheet_id, range_, ServiceAccountTokens.from_file(sa_file, client), client)

    def _call(self, method: str, url: str, **kw: Any) -> httpx.Response:
        resp = _request(self.client, method, url, headers={"Authorization": f"Bearer {self.tokens.get()}"}, **kw)
        if resp.status_code in (401, 403):
            raise PermanentError(f"Google Sheets refused access (HTTP {resp.status_code}): share the sheet with "
                                 f"{self.tokens.email} as Editor")
        if resp.status_code == 404:
            raise PermanentError(f"spreadsheet {self.spreadsheet_id!r} or tab {self.tab!r} not found")
        classify_http(resp)
        return resp

    def _url(self, rng: str, suffix: str = "") -> str:
        return f"{SHEETS_API}/{self.spreadsheet_id}/values/{quote(rng, safe='!:')}{suffix}"

    def _append(self, row: list[str]) -> str:
        resp = self._call("POST", self._url(self.range, ":append"), json={"values": [row]},
                          params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"})
        return str(resp.json().get("updates", {}).get("updatedRange", "appended"))

    def upsert(self, record: CrmRecord, idem_key: str) -> str:
        with self._lock:
            keys = [r[0] if r else "" for r in self._call("GET", self._url(f"{self.tab}!A:A")).json().get("values", [])]
            if idem_key in keys:
                return f"row-{keys.index(idem_key) + 1}"
            if not keys:
                self._append(list(COLUMNS))
            p = record.payload()
            row = [idem_key, *("" if p.get(c) is None else str(p.get(c)) for c in COLUMNS[1:])]
            return self._append(row)
