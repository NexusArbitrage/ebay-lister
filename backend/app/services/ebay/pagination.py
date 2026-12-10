"""Offset pagination for eBay's collection endpoints.

``GET /sell/inventory/v1/inventory_item``, ``GET /sell/inventory/v1/offer`` and
``GET /sell/fulfillment/v1/order`` all page with ``limit``/``offset`` and put the records under
a named key (``inventoryItems`` / ``offers`` / ``orders``). Inventory sync needs the same walk
three times, so it lives here once.

Two deliberate properties:

* **Bounded.** ``max_pages`` is a hard stop, so a feed that keeps answering full pages can never
  turn one sync into an unbounded spend (every page is a metered call).
* **Early exit.** A page shorter than ``limit`` is the last page — eBay documents that, and
  trusting it saves one call per collection.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any

from app.services.ebay.client import EbayClient

#: eBay's maximum page size for these collections.
DEFAULT_PAGE_SIZE = 100

#: How many pages one walk may read before stopping (``100 × 20 = 2000`` records).
DEFAULT_MAX_PAGES = 20


def iter_collection(
    client: EbayClient,
    path: str,
    *,
    key: str,
    params: Mapping[str, Any] | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> Iterator[dict[str, Any]]:
    """Walk ``path`` page by page and yield every record under ``key``.

    ``params`` are repeated on every page (a filter, say) and ``limit``/``offset`` are added on
    top, so a caller never has to think about either.
    """
    limit = max(1, int(page_size))
    pages = max(1, int(max_pages))
    for page in range(pages):
        query: dict[str, Any] = dict(params or {})
        query["limit"] = limit
        query["offset"] = page * limit
        payload = client.get_json(path, params=query)
        entries = payload.get(key)
        if not isinstance(entries, list) or not entries:
            return
        for entry in entries:
            if isinstance(entry, dict):
                yield entry
        if len(entries) < limit:
            return


__all__ = ["DEFAULT_MAX_PAGES", "DEFAULT_PAGE_SIZE", "iter_collection"]
