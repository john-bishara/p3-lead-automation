"""Settings (environment variables LEAD_AGENT_*) and the scoring rules (config/scoring.yaml)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[3]

MODES = ("offline", "claude-cli")

# The business the demo is built for (fictional). Mail from this domain is staff mail (forwards, replies).
STAFF_DOMAIN = "sonnenfeld-energie.example"


@dataclass(frozen=True)
class ScoringRules:
    hot_budget_eur: int = 10_000
    cold_budget_eur: int = 3_000
    hot_timelines: tuple[str, ...] = ("asap", "1_3_months")
    review_confidence_below: float = 0.6


def load_scoring(path: Path) -> ScoringRules:
    raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    base = ScoringRules()
    return ScoringRules(
        hot_budget_eur=int(raw.get("hot_budget_eur", base.hot_budget_eur)),
        cold_budget_eur=int(raw.get("cold_budget_eur", base.cold_budget_eur)),
        hot_timelines=tuple(raw.get("hot_timelines", base.hot_timelines)),
        review_confidence_below=float(raw.get("review_confidence_below", base.review_confidence_below)),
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
    model: str = "claude-haiku-5-5"
    cli_timeout_s: float = 120.0
    # Demo-only values. Production: set them from a secret store; never commit real ones.
    whatsapp_app_secret: str = "demo-app-secret-not-real"  # noqa: S105 - placeholder for the local simulator
    whatsapp_verify_token: str = "demo-verify-token"  # noqa: S105
    pseudonym_salt: str = "demo-salt-change-me"
    alert_webhook_url: str = ""
    retention_days: int = 90
    retry: RetryPolicy = field(default_factory=RetryPolicy)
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


def load_settings(**overrides: Any) -> Settings:
    env = os.environ
    s = Settings()
    mode = env.get("LEAD_AGENT_MODE", s.mode).strip() or s.mode
    if mode not in MODES:
        raise ValueError(f"LEAD_AGENT_MODE must be one of {MODES}, got {mode!r}")
    s = replace(
        s,
        mode=mode,
        fixtures_dir=Path(env.get("LEAD_AGENT_FIXTURES_DIR", str(s.fixtures_dir))),
        data_dir=Path(env.get("LEAD_AGENT_DATA_DIR", str(s.data_dir))),
        scoring_file=Path(env.get("LEAD_AGENT_SCORING_FILE", str(s.scoring_file))),
        model=env.get("LEAD_AGENT_MODEL", s.model),
        whatsapp_app_secret=env.get("LEAD_AGENT_WHATSAPP_APP_SECRET", s.whatsapp_app_secret),
        whatsapp_verify_token=env.get("LEAD_AGENT_WHATSAPP_VERIFY_TOKEN", s.whatsapp_verify_token),
        pseudonym_salt=env.get("LEAD_AGENT_PSEUDONYM_SALT", s.pseudonym_salt),
        alert_webhook_url=env.get("LEAD_AGENT_ALERT_WEBHOOK_URL", s.alert_webhook_url),
        retention_days=int(env.get("LEAD_AGENT_RETENTION_DAYS", s.retention_days)),
    )
    return replace(s, **overrides) if overrides else s
