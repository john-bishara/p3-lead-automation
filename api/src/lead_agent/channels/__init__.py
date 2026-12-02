"""Channel adapters: website form (webhook), email (IMAP-style mailbox), WhatsApp (Meta Cloud API webhook)."""

from .email_imap import FolderMailbox, parse_eml
from .webform import parse_form
from .whatsapp import parse_webhook, sign_payload, simulate_payload, verify_signature

__all__ = ["FolderMailbox", "parse_eml", "parse_form", "parse_webhook", "sign_payload", "simulate_payload",
           "verify_signature"]
