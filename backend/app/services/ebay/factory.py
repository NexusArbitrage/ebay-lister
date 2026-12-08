"""One process-wide :class:`EbayClient` (connection pool + cached access token).

Both halves matter: an ``httpx.Client`` reuses TLS connections across a run's twelve bulk
calls, and the auth manager keeps the OAuth token alive between requests. Rebuilding either
per request would silently turn "3 × ⌈N/25⌉ calls" into "4 × ⌈N/25⌉ + one token exchange".

Tests swap this out through ``app.dependency_overrides`` (see
:func:`app.api.deps.ebay_client_dependency`), so no test ever opens a socket.
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.services.ebay.client import EbayClient

_INSTANCE: EbayClient | None = None


def get_ebay_client(settings: Settings | None = None) -> EbayClient:
    """Return the shared client, building it on first use."""
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = EbayClient(settings or get_settings())
    return _INSTANCE


def reset_ebay_client() -> None:
    """Close and forget the shared client (tests, shutdown, credential changes)."""
    global _INSTANCE
    if _INSTANCE is not None:
        _INSTANCE.close()
    _INSTANCE = None


__all__ = ["get_ebay_client", "reset_ebay_client"]
