"""Settings (environment variables LEAD_AGENT_*) and the scoring rules (config/scoring.yaml)."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from .auth import User, demo_users, parse_users
from .cost import MODEL as PRICED_MODEL

if TYPE_CHECKING:
    from .b2b import ClientConfig

PROJECT_ROOT = Path(__file__).resolve().parents[3]

MODES = ("offline", "claude-cli", "anthropic-api")
HUBSPOT_BACKENDS = ("mock", "live")
SHEETS_BACKENDS = ("csv", "live")

# The business the demo is built for (fictional). Mail from this domain is staff mail (forwards, replies).
STAFF_DOMAIN = "sonnenfeld-energie.example"


@dataclass(frozen=True)
class ScoringRules:
    hot_budget_eur: int = 10_000
    cold_budget_eur: int = 3_000
    hot_timelines: tuple[str, ...] = ("asap", "1_3_months")


def load_scoring(path: Path) -> ScoringRules:
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    base = ScoringRules()
    return ScoringRules(
        hot_budget_eur=int(raw.get("hot_budget_eur", base.hot_budget_eur)),
        cold_budget_eur=int(raw.get("cold_budget_eur", base.cold_budget_eur)),
        hot_timelines=tuple(raw.get("hot_timelines", base.hot_timelines)),
    )


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 4
    base_delay_s: float = 0.5
    max_delay_s: float = 8.0


@dataclass(frozen=True)
class Settings:
    mode: str = "offline"
    fixtures_dir: Path = PROJECT_ROOT / "fixtures"
    data_dir: Path = PROJECT_ROOT / "data"
    scoring_file: Path = PROJECT_ROOT / "config" / "scoring.yaml"
    client: str = "solar-residential"  # config/clients/<client>.yaml: fit score, territories, owners, speed to lead
    model: str = "claude-haiku-5-5"
    cli_timeout_s: float = 120.0
    # Follow-ups: written to data/outbox/followups (mock) unless LEAD_AGENT_GMAIL_SEND=1 (real mail via Gmail API)
    gmail_send: bool = False
    gmail_access_token: str = ""
    gmail_from: str = ""
    worker_mode: str = "inline"  # inline: channel messages are processed in the request | background: by a worker
    worker_threads: int = 2
    max_usd_per_month: float = 5.0  # anthropic-api mode: hard cap on model spend per calendar month (UTC)
    # Demo-only values. Production: set them from a secret store; never commit real ones.
    whatsapp_app_secret: str = "demo-app-secret-not-real"  # noqa: S105 - placeholder for the local simulator
    whatsapp_verify_token: str = "demo-verify-token"  # noqa: S105
    pseudonym_salt: str = "demo-salt-change-me"
    # Signs approval tokens (HMAC). Reviewer key: who may ask for one (the UI's server side, n8n's credential).
    approval_secret: str = "demo-approval-secret-change-me"  # noqa: S105
    reviewer_key: str = "demo-reviewer-key-change-me"
    # People who may sign in: "name:role:pbkdf2_sha256$..." entries (scripts/hash_password.py). Empty: the offline
    # demo's built-in account (auth.DEMO_USER), which is refused when a live CRM backend is selected.
    users_spec: str = ""
    alert_webhook_url: str = ""
    retention_days: int = 90
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    # CRM targets. Defaults are the offline stand-ins (mock HubSpot, local CSV sheet); "live" needs the values below.
    hubspot_backend: str = "mock"
    hubspot_token: str = ""
    hubspot_custom_properties: bool = False  # true once lead_tier etc. exist on the portal (docs/N8N-IMPORT.md)
    sheets_backend: str = "csv"
    sheets_id: str = ""
    sheets_range: str = "Leads!A:O"
    google_sa_file: str = ""
    n8n_replay_url: str = ""  # the n8n form webhook; replaying an n8n dead letter re-sends its input there
    host_allowlist: tuple[str, ...] = ("127.0.0.1:8004", "localhost:8004", "api:8004")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "lead_agent.sqlite3"

    @property
    def outbox_dir(self) -> Path:
        return self.data_dir / "outbox"

    @property
    def mailbox_dir(self) -> Path:
        return self.data_dir / "mailbox"

    @property
    def csv_path(self) -> Path:
        return self.data_dir / "crm_sheet.csv"

    @property
    def llm_log_path(self) -> Path:
        return self.data_dir / "llm_requests.jsonl"

    def scoring(self) -> ScoringRules:
        return load_scoring(self.scoring_file)

    def client_config(self) -> ClientConfig:
        from .b2b import load_client  # imported here: b2b imports models, which import config

        if not re.fullmatch(r"[a-z0-9-]{1,40}", self.client):
            raise ValueError(f"LEAD_AGENT_CLIENT must be a client file name, got {self.client!r}")
        path = PROJECT_ROOT / "config" / "clients" / f"{self.client}.yaml"
        if not path.exists():
            raise ValueError(f"no client config {path.name} in config/clients/")
        return load_client(path, PROJECT_ROOT)

    def client_file(self) -> Path:
        self.client_config()  # validates the name
        return PROJECT_ROOT / "config" / "clients" / f"{self.client}.yaml"

    def users(self) -> dict[str, User]:
        return parse_users(self.users_spec) if self.users_spec else demo_users()


def _int(name: str, raw: str, default: int) -> int:
    try:
        return int(raw.strip()) if raw.strip() else default
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {raw!r}") from None


def _usd(raw: str, default: float) -> float:
    try:
        return float(raw.strip()) if raw.strip() else default
    except ValueError:
        raise ValueError(f"LEAD_AGENT_MAX_USD_PER_MONTH must be a number of US dollars, got {raw!r}") from None


def load_settings(**overrides: Any) -> Settings:
    env = os.environ
    s = Settings()
    mode = env.get("LEAD_AGENT_MODE", s.mode).strip() or s.mode
    if mode not in MODES:
        raise ValueError(f"LEAD_AGENT_MODE must be one of {MODES}, got {mode!r}")
    hubspot = env.get("LEAD_AGENT_HUBSPOT", s.hubspot_backend).strip() or s.hubspot_backend
    if hubspot not in HUBSPOT_BACKENDS:
        raise ValueError(f"LEAD_AGENT_HUBSPOT must be one of {HUBSPOT_BACKENDS}, got {hubspot!r}")
    sheets = env.get("LEAD_AGENT_SHEETS", s.sheets_backend).strip() or s.sheets_backend
    if sheets not in SHEETS_BACKENDS:
        raise ValueError(f"LEAD_AGENT_SHEETS must be one of {SHEETS_BACKENDS}, got {sheets!r}")
    s = replace(
        s,
        mode=mode,
        fixtures_dir=Path(env.get("LEAD_AGENT_FIXTURES_DIR", str(s.fixtures_dir))),
        data_dir=Path(env.get("LEAD_AGENT_DATA_DIR", str(s.data_dir))),
        scoring_file=Path(env.get("LEAD_AGENT_SCORING_FILE", str(s.scoring_file))),
        client=env.get("LEAD_AGENT_CLIENT", "").strip() or s.client,
        model=env.get("LEAD_AGENT_MODEL", s.model),
        gmail_send=env.get("LEAD_AGENT_GMAIL_SEND", "").strip() == "1",
        gmail_access_token=env.get("LEAD_AGENT_GMAIL_ACCESS_TOKEN", "").strip(),
        gmail_from=env.get("LEAD_AGENT_GMAIL_FROM", "").strip(),
        worker_mode=env.get("LEAD_AGENT_WORKER", "").strip() or s.worker_mode,
        worker_threads=_int("LEAD_AGENT_WORKER_THREADS", env.get("LEAD_AGENT_WORKER_THREADS", ""), s.worker_threads),
        max_usd_per_month=_usd(env.get("LEAD_AGENT_MAX_USD_PER_MONTH", ""), s.max_usd_per_month),
        whatsapp_app_secret=env.get("LEAD_AGENT_WHATSAPP_APP_SECRET", s.whatsapp_app_secret),
        whatsapp_verify_token=env.get("LEAD_AGENT_WHATSAPP_VERIFY_TOKEN", s.whatsapp_verify_token),
        pseudonym_salt=env.get("LEAD_AGENT_PSEUDONYM_SALT", "").strip() or s.pseudonym_salt,
        approval_secret=env.get("LEAD_AGENT_APPROVAL_SECRET", "").strip() or s.approval_secret,
        reviewer_key=env.get("LEAD_AGENT_REVIEWER_KEY", "").strip() or s.reviewer_key,
        users_spec=env.get("LEAD_AGENT_USERS", "").strip(),
        alert_webhook_url=env.get("LEAD_AGENT_ALERT_WEBHOOK_URL", s.alert_webhook_url),
        retention_days=int(env.get("LEAD_AGENT_RETENTION_DAYS", s.retention_days)),
        hubspot_backend=hubspot,
        hubspot_token=env.get("LEAD_AGENT_HUBSPOT_TOKEN", ""),
        hubspot_custom_properties=env.get("LEAD_AGENT_HUBSPOT_CUSTOM_PROPERTIES", "") in ("1", "true", "yes"),
        sheets_backend=sheets,
        sheets_id=env.get("LEAD_AGENT_SHEETS_ID", ""),
        sheets_range=env.get("LEAD_AGENT_SHEETS_RANGE", s.sheets_range),
        google_sa_file=env.get("LEAD_AGENT_GOOGLE_SA_FILE", ""),
        n8n_replay_url=env.get("LEAD_AGENT_N8N_REPLAY_URL", ""),
    )
    s = replace(s, **overrides) if overrides else s
    # real Gmail sending counts as live too: mail to real people must not hang on the public demo login
    live = s.hubspot_backend == "live" or s.sheets_backend == "live" or s.gmail_send
    demo = s.approval_secret == Settings.approval_secret or s.reviewer_key == Settings.reviewer_key
    if (live or s.users_spec) and demo:
        why = "a live CRM backend or real Gmail is selected" if live else "LEAD_AGENT_USERS is set"
        raise ValueError(f"{why}: set your own LEAD_AGENT_APPROVAL_SECRET and LEAD_AGENT_REVIEWER_KEY "
                         "(the demo values are public, so anyone could forge a session or call as n8n)")
    if s.users_spec and s.pseudonym_salt == Settings.pseudonym_salt:
        raise ValueError("LEAD_AGENT_USERS is set: set your own LEAD_AGENT_PSEUDONYM_SALT (with the public demo "
                         "salt, a name typed at a failed login could be recovered from the audit trail)")
    if live and not s.users_spec:
        raise ValueError("a live CRM backend or real Gmail is selected: set LEAD_AGENT_USERS (the demo login is "
                         "public)")
    if s.gmail_send and not (s.gmail_access_token and "@" in s.gmail_from):
        raise ValueError("LEAD_AGENT_GMAIL_SEND=1 needs LEAD_AGENT_GMAIL_ACCESS_TOKEN and LEAD_AGENT_GMAIL_FROM")
    if s.worker_mode not in ("inline", "background"):
        raise ValueError(f"LEAD_AGENT_WORKER must be inline or background, got {s.worker_mode!r}")
    if not 1 <= s.worker_threads <= 16:
        raise ValueError("LEAD_AGENT_WORKER_THREADS must be between 1 and 16")
    if s.mode == "anthropic-api":
        if not env.get("ANTHROPIC_API_KEY", "").strip():  # only checked for presence; the SDK reads it itself
            raise ValueError("LEAD_AGENT_MODE=anthropic-api needs ANTHROPIC_API_KEY in the environment")
        if s.model != PRICED_MODEL:
            raise ValueError(f"the spend cap only knows the prices of {PRICED_MODEL}; set LEAD_AGENT_MODEL to it")
        if not 0 < s.max_usd_per_month <= 100:
            raise ValueError("LEAD_AGENT_MAX_USD_PER_MONTH must be above 0 and at most 100")
    s.client_config()  # fail at start-up on an unknown or malformed client file
    s.users()  # fail at start-up on a malformed LEAD_AGENT_USERS, not at the first login
    return s
