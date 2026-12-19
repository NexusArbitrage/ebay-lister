"""eBay integrations: OAuth, the call-metered HTTP client, cache sync and the publisher.

Everything in this package is synchronous. ``httpx.Client`` (not ``AsyncClient``) is used so
the same code path runs inside a FastAPI route *and* inside a background thread — which is
exactly how Phase 1 executes publish runs (PLAN.md §4.6: ``202`` + a run id to poll).
"""

from __future__ import annotations

from app.services.ebay.auth import AccessToken, EbayAuthManager
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import (
    EbayApiError,
    EbayAuthError,
    EbayDigitalSignatureError,
    EbayError,
    EbayNotConfiguredError,
)
from app.services.ebay.metering import CallTracker

__all__ = [
    "AccessToken",
    "CallTracker",
    "EbayApiError",
    "EbayAuthError",
    "EbayAuthManager",
    "EbayClient",
    "EbayDigitalSignatureError",
    "EbayError",
    "EbayNotConfiguredError",
]
