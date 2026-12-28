"""A one-hour in-process cache over Dotb's taxonomy reads (catalogs, options, brands, colors).

Dotb publishes these routes as *publicly cacheable for 1 hour*, and a listing form reads them
constantly (pick a catalog → fetch its options → search a brand). Without a cache every
keystroke in the editor would spend a call against the 60 requests/minute token budget, so
this module keeps one entry per ``(route, country, catalog_id, q)`` for
:data:`TAXONOMY_TTL_SECONDS`.

It is process-wide state (like :mod:`app.services.ebay.metadata`'s condition cache), so the
test suite clears it after every test through :func:`reset_taxonomy_cache`.

The **country** is normalised on the way in (:func:`normalise_country`): the mirrored
``vinted_accounts.country`` rows say ``UK`` and Dotb only knows ISO codes, so ``UK`` becomes
``GB`` for ``/catalogs``, ``/catalogs/{id}/options`` and ``/colors``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from app.services.vinted.base import VintedProvider
from app.services.vinted.listing_mapper import normalise_country

#: Dotb's own cache window for the taxonomy routes.
TAXONOMY_TTL_SECONDS = 3600

#: The default tree depth for ``GET /catalogs`` (Dotb's default is 2; 3 reaches leaf types
#: for clothes without asking for the whole 6-level tree).
DEFAULT_CATALOG_DEPTH = 3

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class _Entry:
    expires_at: float
    value: Any


class TaxonomyCache:
    """A tiny TTL cache — no threads, no eviction beyond the TTL sweep on write."""

    def __init__(
        self,
        *,
        ttl_seconds: float = TAXONOMY_TTL_SECONDS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._ttl = max(0.0, float(ttl_seconds))
        self._clock = clock or time.monotonic
        self._entries: dict[tuple[Any, ...], _Entry] = {}
        self.hits = 0
        self.misses = 0

    def clear(self) -> None:
        """Drop every cached entry (tests, shutdown, a credentials change)."""
        self._entries.clear()
        self.hits = 0
        self.misses = 0

    def _get(self, key: tuple[Any, ...]) -> Any | None:
        entry = self._entries.get(key)
        if entry is None:
            self.misses += 1
            return None
        if entry.expires_at <= self._clock():
            self._entries.pop(key, None)
            self.misses += 1
            return None
        self.hits += 1
        return entry.value

    def _set(self, key: tuple[Any, ...], value: Any) -> Any:
        now = self._clock()
        for stale in [k for k, e in self._entries.items() if e.expires_at <= now]:
            self._entries.pop(stale, None)
        self._entries[key] = _Entry(expires_at=now + self._ttl, value=value)
        return value

    # --- the four cached reads -------------------------------------------- #
    def catalogs(
        self,
        client: VintedProvider,
        *,
        country: str | None,
        depth: int = DEFAULT_CATALOG_DEPTH,
    ) -> list[dict[str, Any]]:
        """``GET /catalogs?country=GB&depth=3`` — cached one hour per country + depth."""
        resolved = normalise_country(country)
        key = ("catalogs", resolved, int(depth))
        cached = self._get(key)
        if cached is not None:
            return cached
        rows = client.list_catalogs(country=resolved, depth=int(depth))
        return self._set(key, list(rows))

    def catalog_options(
        self, client: VintedProvider, catalog_id: int, *, country: str | None
    ) -> dict[str, Any]:
        """``GET /catalogs/{id}/options`` — conditions, sizes, attributes and parcel limits."""
        resolved = normalise_country(country)
        key = ("catalog_options", resolved, int(catalog_id))
        cached = self._get(key)
        if cached is not None:
            return cached
        options = client.get_catalog_options(int(catalog_id), country=resolved)
        return self._set(key, dict(options))

    def brands(
        self, client: VintedProvider, q: str, *, limit: int = 25
    ) -> list[dict[str, Any]]:
        """``GET /brands?q=`` — cached per (lower-cased) query; blank queries cost nothing."""
        query = " ".join((q or "").split())
        if not query:
            return []
        key = ("brands", query.lower(), int(limit))
        cached = self._get(key)
        if cached is not None:
            return cached
        rows = client.search_brands(query, limit=int(limit))
        return self._set(key, list(rows))

    def colors(
        self, client: VintedProvider, *, country: str | None
    ) -> list[dict[str, Any]]:
        """``GET /colors`` — cached one hour per country."""
        resolved = normalise_country(country)
        key = ("colors", resolved)
        cached = self._get(key)
        if cached is not None:
            return cached
        rows = client.list_colors(country=resolved)
        return self._set(key, list(rows))


#: The process-wide cache every route and service shares.
TAXONOMY = TaxonomyCache()


def reset_taxonomy_cache() -> None:
    """Drop the process-wide cache (tests, a token change)."""
    TAXONOMY.clear()


__all__ = [
    "DEFAULT_CATALOG_DEPTH",
    "TAXONOMY",
    "TAXONOMY_TTL_SECONDS",
    "TaxonomyCache",
    "reset_taxonomy_cache",
]
