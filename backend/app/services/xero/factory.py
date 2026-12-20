"""One process-wide :class:`XeroClient` (connection pool + the auth manager's token cache).

Building the client per request would rebuild the ``httpx.Client`` (TLS) every time; the auth
manager itself re-reads the stored token and refreshes it under its process-wide lock, so a
shared client is all this needs.

Tests swap this out through ``app.dependency_overrides`` (see
:func:`app.api.deps.xero_client_dependency`), so no test ever opens a socket.
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.services.xero.client import XeroClient

_INSTANCE: XeroClient | None = None


def get_xero_client(settings: Settings | None = None) -> XeroClient:
    """Return the shared client, building it on first use."""
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = XeroClient(settings or get_settings())
    return _INSTANCE


def reset_xero_client() -> None:
    """Close and forget the shared client (tests, shutdown, credential changes)."""
    global _INSTANCE
    if _INSTANCE is not None:
        _INSTANCE.close()
    _INSTANCE = None


__all__ = ["get_xero_client", "reset_xero_client"]
