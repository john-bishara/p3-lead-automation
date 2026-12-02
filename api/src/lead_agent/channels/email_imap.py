"""Email channel. `parse_eml` turns an RFC 822 message into an InboundMessage. `FolderMailbox` stands in for an
IMAP inbox: it reads *.eml files from a folder and remembers which Message-IDs it has already fetched (the same
contract as IMAP UNSEEN + a UID store). A real IMAP client would implement the same two methods."""

from __future__ import annotations

import email
import email.policy
import html
import re
from email.message import EmailMessage
from email.utils import parsedate_to_datetime
from pathlib import Path

from ..models import InboundMessage
from ..normalize import strip_quoted_history

MAX_BODY = 50_000


def _body(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    content = str(part.get_content())
    if part.get_content_type() == "text/html":
        content = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", content, flags=re.S | re.I)
        content = re.sub(r"<br\s*/?>|</p>|</div>", "\n", content, flags=re.I)
        content = html.unescape(re.sub(r"<[^>]+>", " ", content))
    return content[:MAX_BODY]


def parse_eml(raw: str | bytes) -> InboundMessage:
    data = raw.encode("utf-8") if isinstance(raw, str) else raw
    msg = email.message_from_bytes(data, policy=email.policy.default)
    assert isinstance(msg, EmailMessage)
    name, addr = email.utils.parseaddr(str(msg.get("From", "")))
    try:
        received = parsedate_to_datetime(str(msg.get("Date"))).isoformat(timespec="seconds")
    except (TypeError, ValueError):
        received = ""
    message_id = str(msg.get("Message-ID", "")).strip() or f"no-id-{abs(hash(data))}"
    return InboundMessage(
        channel="email",
        external_id=message_id,
        received_at=received,
        text=strip_quoted_history(_body(msg)),
        sender_name=name or None,
        sender_email=addr.lower() or None,
        subject=str(msg.get("Subject", "")) or None,
        raw=data.decode("utf-8", errors="replace"),
    )


class FolderMailbox:
    """IMAP stand-in over a folder of .eml files. `fetch_unseen(seen)` returns messages whose Message-ID is not in
    `seen`, oldest file name first."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def fetch_unseen(self, seen: set[str]) -> list[InboundMessage]:
        if not self.folder.exists():
            return []
        out = []
        for path in sorted(self.folder.glob("*.eml")):
            msg = parse_eml(path.read_bytes())
            if msg.external_id not in seen:
                out.append(msg)
        return out

    def deliver(self, name: str, raw: str) -> Path:
        """Test/demo helper: drop a message into the folder (what an MTA would do)."""
        self.folder.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:80]
        path = self.folder / f"{safe}.eml"
        path.write_text(raw, encoding="utf-8", newline="\n")
        return path
