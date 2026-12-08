"""``bulkCreateOrReplaceInventoryItem`` — stage 1 of a publish run.

One call replaces/creates up to 25 inventory items (keyed by SKU). ``createOrReplace`` is the
right verb for this workflow: re-running a failed run must fix an item in place instead of
failing with "SKU already exists".
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.services.ebay.bulk import BulkResponse, post_bulk
from app.services.ebay.chunking import DEFAULT_CHUNK_SIZE
from app.services.ebay.client import EbayClient

#: Sell Inventory bulk endpoint (PLAN.md §4.6 step 3).
BULK_INVENTORY_PATH = "/sell/inventory/v1/bulk_create_or_replace_inventory_item"


def bulk_create_or_replace_inventory_item(
    client: EbayClient,
    items: Sequence[dict[str, Any]],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Create/replace every inventory item, ≤ ``chunk_size`` per eBay call."""
    return post_bulk(client, BULK_INVENTORY_PATH, items, chunk_size=chunk_size, key_field="sku")


__all__ = ["BULK_INVENTORY_PATH", "bulk_create_or_replace_inventory_item"]
