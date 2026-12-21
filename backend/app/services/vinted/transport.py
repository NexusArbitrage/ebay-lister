"""The one ``httpx`` client factory used for *real* Dotb traffic.

Dotb (``dotb.io``) sits behind the same IPv4-first DNS reality as eBay: on macOS CPython
often hands back an ``AAAA`` record first and the connect stalls until the socket times out.
The transport therefore reuses :mod:`app.services.ebay.transport` — one implementation of
the IPv4 pin and the connection-level retry — with the Vinted timeout default.

Tests never reach this module: they inject ``httpx.Client(transport=httpx.MockTransport(...))``
(see ``tests/vinted_factory.py``), so the factory only runs when the client owns its own pool.
"""

from __future__ import annotations

import httpx

from app.services.ebay.transport import (
    CONNECTION_RETRIES,
    LOCAL_ADDRESS,
    build_transport,
)

#: Seconds allowed per HTTP phase when the caller does not ask for something else.
DEFAULT_TIMEOUT_SECONDS = 30.0


def build_http_client(
    *,
    timeout_seconds: float | None = None,
    follow_redirects: bool = False,
) -> httpx.Client:
    """A sync client with the IPv4-pinned transport and a 30s per-phase timeout."""
    seconds = DEFAULT_TIMEOUT_SECONDS if timeout_seconds is None else float(timeout_seconds)
    return httpx.Client(
        timeout=httpx.Timeout(seconds),
        transport=build_transport(),
        follow_redirects=follow_redirects,
    )


__all__ = [
    "CONNECTION_RETRIES",
    "DEFAULT_TIMEOUT_SECONDS",
    "LOCAL_ADDRESS",
    "build_http_client",
    "build_transport",
]
