"""One process-wide :class:`DotbVintedClient` (connection pool + the call ledger).

Building the client per request would rebuild the ``httpx.Client`` (TLS) every time; the
client is stateless beyond its connection pool and call counter, so a shared instance is all
this needs.

Tests swap this out through ``app.dependency_overrides`` (see
:func:`app.api.deps.vinted_client_dependency`), so no test ever opens a socket.
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.services.vinted.dotb import DotbVintedClient

_INSTANCE: DotbVintedClient | None = None


def get_vinted_client(settings: Settings | None = None) -> DotbVintedClient:
    """Return the shared client, building it on first use."""
    global _INSTANCE
    if _INSTANCE is None:
        _INSTANCE = DotbVintedClient(settings or get_settings())
    return _INSTANCE


def reset_vinted_client() -> None:
    """Close and forget the shared client (tests, shutdown, credential changes)."""
    global _INSTANCE
    if _INSTANCE is not None:
        _INSTANCE.close()
    _INSTANCE = None


__all__ = ["get_vinted_client", "reset_vinted_client"]
