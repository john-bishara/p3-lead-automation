from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from lead_agent.config import PROJECT_ROOT, RetryPolicy, Settings, load_settings
from lead_agent.runtime import Runtime, build_runtime

FIXTURES = PROJECT_ROOT / "fixtures"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = load_settings()
    return replace(s, mode="offline", data_dir=tmp_path / "data",
                   retry=RetryPolicy(max_attempts=3, base_delay_s=0.01, max_delay_s=0.05))


@pytest.fixture
def rt(settings: Settings) -> Runtime:
    return build_runtime(settings, sleep=lambda _s: None, seed=7)


@pytest.fixture
def anon(settings: Settings, rt: Runtime) -> Any:
    """A client that has not signed in."""
    from fastapi.testclient import TestClient

    from lead_agent.app import create_app

    return TestClient(create_app(settings, rt))


@pytest.fixture
def client(anon: Any) -> Any:
    """A client signed in as the offline demo's admin user (what the review UI's proxy sends)."""
    from fastapi.testclient import TestClient

    from lead_agent.auth import DEMO_PASSWORD, DEMO_USER

    r = anon.post("/api/login", json={"username": DEMO_USER, "password": DEMO_PASSWORD})
    assert r.status_code == 200, r.text
    return TestClient(anon.app, headers={"Authorization": f"Session {r.json()['token']}"})


def dev_item(item_id: str) -> dict[str, Any]:
    items = json.loads((FIXTURES / "dataset" / "dev" / "messages.json").read_text(encoding="utf-8"))
    return next(i for i in items if i["id"] == item_id)


HOT_FORM = {
    "name": "Lena Beispiel", "email": "lena.beispiel@example.com", "phone": "0151 5550 1111", "company": "",
    "postcode": "60311", "consent": True, "received_at": "2026-11-20T10:00:00+01:00",
    "message": "Unsere Gasheizung ist defekt, wir brauchen so schnell wie möglich eine Wärmepumpe. Budget ca. 25.000 €.",
}
