"""Mail sent by machines (no-reply, bounces) is never a lead."""

from __future__ import annotations

import pytest

from lead_agent.normalize import is_automated_sender


@pytest.mark.parametrize("email", ["no-reply@accounts.provider.example", "noreply@provider.example", "NoReply@x.example",
                                   "do-not-reply@shop.example", "donotreply@bank.example",
                                   "mailer-daemon@mail.provider.example", "postmaster@x.example", "bounce+abc@mail.example",
                                   "bounces-123@lists.example", "no_reply@x.example"])
def test_automated_senders(email: str) -> None:
    assert is_automated_sender(email)


@pytest.mark.parametrize("email", [None, "", "max.muster@example.org", "noreen@example.org", "replyguy@x.example",
                                   "info@sonnenfeld-energie.example", "bouncer.anna@example.org"])
def test_people_are_not_automated_senders(email: str | None) -> None:
    assert not is_automated_sender(email)
