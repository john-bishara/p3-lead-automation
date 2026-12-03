"""Signed, expiring, single-use approval tokens (drafts.py): forged, tampered, expired and reused are rejected."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from conftest import HOT_FORM

from lead_agent.drafts import ApprovalError, approve, mint_token, sign, verify
from lead_agent.runtime import Runtime

SECRET = "unit-test-secret"


def hot_draft(client: Any) -> str:
    return str(client.post("/api/webhooks/form", json=HOT_FORM).json()["draft_id"])


def test_sign_verify_roundtrip_and_tamper() -> None:
    exp = int((datetime.now(UTC) + timedelta(minutes=5)).timestamp())
    tok = sign(SECRET, "dr_1", "hash", exp, "nonce1")
    assert verify(SECRET, tok, "dr_1", "hash") == "nonce1"
    with pytest.raises(ApprovalError, match="signature"):
        verify("other-secret", tok, "dr_1", "hash")  # forged with another key
    with pytest.raises(ApprovalError, match="signature"):
        verify(SECRET, tok, "dr_1", "changed-content")  # draft edited after signing
    with pytest.raises(ApprovalError):
        verify(SECRET, tok, "dr_2", "hash")  # token for another draft
    parts = tok.split(".")
    parts[2] = str(exp + 3600)  # stretched expiry
    with pytest.raises(ApprovalError, match="signature"):
        verify(SECRET, ".".join(parts), "dr_1", "hash")
    for junk in ("", "v1", "v1.a.b.c", "v2." + tok[3:], "x" * 5000):
        with pytest.raises(ApprovalError):
            verify(SECRET, junk, "dr_1", "hash")


def test_expired_token_is_rejected() -> None:
    exp = int((datetime.now(UTC) - timedelta(seconds=1)).timestamp())
    with pytest.raises(ApprovalError, match="expired"):
        verify(SECRET, sign(SECRET, "dr_1", "hash", exp, "n"), "dr_1", "hash")


def test_approve_rejects_expired_reused_and_forged(client: Any, rt: Runtime) -> None:
    s = rt.settings
    draft_id = hot_draft(client)
    expired = mint_token(rt.store, s.approval_secret, draft_id, "reviewer", ttl_minutes=-1)
    with pytest.raises(ApprovalError, match="expired"):
        approve(rt.store, s.approval_secret, s.outbox_dir, draft_id, expired, "reviewer")
    row = rt.store.one("SELECT content_hash FROM drafts WHERE id = ?", (draft_id,))
    forged = sign("attacker-guess", draft_id, row["content_hash"],
                  int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()), "n")
    with pytest.raises(ApprovalError, match="signature"):
        approve(rt.store, s.approval_secret, s.outbox_dir, draft_id, forged, "reviewer")
    # validly signed with the real secret but never issued (no ledger row): refused
    unissued = sign(s.approval_secret, draft_id, row["content_hash"],
                    int((datetime.now(UTC) + timedelta(minutes=5)).timestamp()), "never-issued")
    with pytest.raises(ApprovalError, match="not issued"):
        approve(rt.store, s.approval_secret, s.outbox_dir, draft_id, unissued, "reviewer")
    good = mint_token(rt.store, s.approval_secret, draft_id, "reviewer")
    approve(rt.store, s.approval_secret, s.outbox_dir, draft_id, good, "reviewer")
    with pytest.raises(ApprovalError):
        approve(rt.store, s.approval_secret, s.outbox_dir, draft_id, good, "reviewer")


def test_edited_draft_invalidates_token(client: Any, rt: Runtime) -> None:
    s = rt.settings
    draft_id = hot_draft(client)
    tok = mint_token(rt.store, s.approval_secret, draft_id, "reviewer")
    rt.store.update("drafts", "id", draft_id, content_hash="edited")
    with pytest.raises(ApprovalError, match="signature"):
        approve(rt.store, s.approval_secret, s.outbox_dir, draft_id, tok, "reviewer")
    assert not s.outbox_dir.exists()
