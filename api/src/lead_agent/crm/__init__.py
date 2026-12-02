"""CRM adapters. Each takes one `CrmRecord` and an idempotency key and returns the external record id, raising
RetryableError / PermanentError (see reliability.py). Writes go through `CrmWriter`, which adds retries, the
idempotency ledger and the dead-letter queue."""

from .base import CrmAdapter, CrmRecord, CrmWriter
from .hubspot import HubSpotAdapter, MockHubSpot
from .sheets_csv import SheetsCsvAdapter

__all__ = ["CrmAdapter", "CrmRecord", "CrmWriter", "HubSpotAdapter", "MockHubSpot", "SheetsCsvAdapter"]
