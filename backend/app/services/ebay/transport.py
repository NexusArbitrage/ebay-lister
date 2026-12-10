"""The one ``httpx`` client factory used for *real* eBay traffic.

Two details are fixed here, once, so the OAuth exchange (:mod:`app.services.ebay.auth`) and the
API client (:mod:`app.services.ebay.client`) can never drift apart:

* **IPv4 only.** ``api.ebay.com`` / ``api.sandbox.ebay.com`` publish both ``A`` and ``AAAA``
  records. On macOS CPython's ``getaddrinfo`` often hands back the IPv6 address first, and when
  the machine has no usable IPv6 route the connect attempt stalls until the socket times out — on
  a publish run that looks exactly like "eBay is down". Binding the outgoing socket to
  :data:`LOCAL_ADDRESS` (``0.0.0.0`` = "any local IPv4 address") skips that dead end.
* **One 30 second budget for every phase** (connect/read/write/pool), so no single phase can
  hang longer than the others. ``Settings.ebay_request_timeout_seconds`` overrides the number
  and already defaults to the same 30s.

Tests never reach this module: they inject ``httpx.Client(transport=httpx.MockTransport(...))``,
which is why the factory only runs when the client owns its own connection pool.
"""

from __future__ import annotations

import httpx

#: Outgoing sockets bind here so only IPv4 is attempted (see the module docstring).
LOCAL_ADDRESS = "0.0.0.0"

#: Seconds allowed per HTTP phase when the caller does not ask for something else.
DEFAULT_TIMEOUT_SECONDS = 30.0


def build_transport() -> httpx.HTTPTransport:
    """An IPv4-pinned transport for the default (non-test) client."""
    return httpx.HTTPTransport(local_address=LOCAL_ADDRESS)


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
    "DEFAULT_TIMEOUT_SECONDS",
    "LOCAL_ADDRESS",
    "build_http_client",
    "build_transport",
]
