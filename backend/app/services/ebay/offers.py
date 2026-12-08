"""Stage 2 (``bulkCreateOffer``) and stage 3 (``bulkPublishOffer``).

Two calls instead of one per item, and they stay separate on purpose: an offer that is created
but not published is recoverable (re-running stage 3 publishes it), whereas collapsing the
stages would hide which half of a listing actually exists on eBay.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.services.ebay.bulk import BulkResponse, post_bulk
from app.services.ebay.chunking import DEFAULT_CHUNK_SIZE
from app.services.ebay.client import EbayClient

#: Sell Inventory bulk endpoints (PLAN.md §4.6 steps 4-5).
BULK_CREATE_OFFER_PATH = "/sell/inventory/v1/bulk_create_offer"
BULK_PUBLISH_OFFER_PATH = "/sell/inventory/v1/bulk_publish_offer"


def bulk_create_offer(
    client: EbayClient,
    offers: Sequence[dict[str, Any]],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Create the offers for ≤ 25 inventory items per call; each result carries ``offerId``."""
    return post_bulk(client, BULK_CREATE_OFFER_PATH, offers, chunk_size=chunk_size)


def bulk_publish_offer(
    client: EbayClient,
    offer_ids: Sequence[str],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Publish ≤ 25 offers per call; each result carries the eBay ``listingId``."""
    requests: list[dict[str, Any]] = [{"offerId": offer_id} for offer_id in offer_ids if offer_id]
    return post_bulk(
        client, BULK_PUBLISH_OFFER_PATH, requests, chunk_size=chunk_size, key_field="offerId"
    )


__all__ = [
    "BULK_CREATE_OFFER_PATH",
    "BULK_PUBLISH_OFFER_PATH",
    "bulk_create_offer",
    "bulk_publish_offer",
]
