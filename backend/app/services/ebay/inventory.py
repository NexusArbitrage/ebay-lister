"""Sell Inventory item calls: publishing (stage 1) **and** inventory sync.

Publishing uses ``bulkCreateOrReplaceInventoryItem`` — one call per 25 items, keyed by SKU.
``createOrReplace`` is the right verb for this workflow: re-running a failed run must fix an
item in place instead of failing with "SKU already exists".

The inventory tab needs the other three verbs:

* ``GET /inventory_item`` — the paged feed sync walks (quantity per SKU, 100 records a page);
* ``PUT /inventory_item/{sku}`` — the single-item write a *content* edit uses, so one edited
  listing costs one call instead of a 25-item batch;
* ``POST /bulk_update_price_quantity`` — the one call an inline price/quantity edit spends. It
  is the only call that can write the inventory item's *and* the offer's quantity together, so
  a quantity edit sends both halves (see :func:`bulk_update_price_quantity`).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any
from urllib.parse import quote

from app.services.ebay.bulk import BulkResponse, post_bulk
from app.services.ebay.chunking import DEFAULT_CHUNK_SIZE
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayApiError
from app.services.ebay.pagination import DEFAULT_MAX_PAGES, DEFAULT_PAGE_SIZE, iter_collection

#: Sell Inventory bulk endpoint (PLAN.md §4.6 step 3).
BULK_INVENTORY_PATH = "/sell/inventory/v1/bulk_create_or_replace_inventory_item"

#: The item collection and a single item, both used by inventory sync.
INVENTORY_ITEMS_PATH = "/sell/inventory/v1/inventory_item"
INVENTORY_ITEM_PATH = "/sell/inventory/v1/inventory_item/{sku}"

#: One call updates the price and/or available quantity of up to 25 offers.
BULK_PRICE_QUANTITY_PATH = "/sell/inventory/v1/bulk_update_price_quantity"


def bulk_create_or_replace_inventory_item(
    client: EbayClient,
    items: Sequence[dict[str, Any]],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Create/replace every inventory item, ≤ ``chunk_size`` per eBay call."""
    return post_bulk(client, BULK_INVENTORY_PATH, items, chunk_size=chunk_size, key_field="sku")


def iter_inventory_items(
    client: EbayClient,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> Iterator[dict[str, Any]]:
    """Every inventory item on the account, one metered call per page.

    Each record carries ``sku``, ``product`` (title/description/aspects), ``condition`` and
    ``availability.shipToLocationAvailability.quantity`` — which is why sync can reconcile the
    whole catalogue with a handful of calls and never one call per product.
    """
    return iter_collection(
        client,
        INVENTORY_ITEMS_PATH,
        key="inventoryItems",
        page_size=page_size,
        max_pages=max_pages,
    )


def get_inventory_item(client: EbayClient, sku: str) -> dict[str, Any] | None:
    """One SKU's inventory item (1 call); ``None`` when eBay has never seen that SKU."""
    try:
        return client.get_json(INVENTORY_ITEM_PATH.format(sku=quote(sku, safe="")))
    except EbayApiError as exc:
        if exc.http_status == 404:
            return None
        raise


def create_or_replace_inventory_item(
    client: EbayClient, item: dict[str, Any]
) -> dict[str, Any]:
    """Write one inventory item (1 call — eBay answers ``204``), instead of a 25-item batch.

    A content edit touches exactly one listing, so paying for a batch would be waste; the SKU
    in ``item`` is the key eBay replaces, which is why re-saving the same edit is idempotent.
    """
    sku = str(item.get("sku") or "").strip()
    body = {key: value for key, value in item.items() if key != "sku"}
    return client.put_json(INVENTORY_ITEM_PATH.format(sku=quote(sku, safe="")), body)


def bulk_update_price_quantity(
    client: EbayClient,
    requests: Sequence[dict[str, Any]],
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Update price and/or quantity for ≤ ``chunk_size`` SKUs per call.

    Each request is ``{"sku": …, "offers": [{"offerId": …, "price": {"value", "currency"},
    "availableQuantity": …}]}``, optionally with ``"shipToLocationAvailability": {"quantity":
    …}`` beside ``sku`` and ``offers``. Both halves of a quantity live on different eBay
    resources — ``shipToLocationAvailability`` rewrites the **inventory item** (what a catalogue
    sync reads back, and what :func:`availability_quantity` returns) while ``availableQuantity``
    rewrites the **offer** — so a quantity edit sends both; a price-only edit sends neither.

    This is the only eBay call an inline price/quantity edit needs.
    """
    return post_bulk(
        client, BULK_PRICE_QUANTITY_PATH, requests, chunk_size=chunk_size, key_field="sku"
    )


def availability_quantity(item: dict[str, Any] | None) -> int | None:
    """``availability.shipToLocationAvailability.quantity``, or ``None`` when eBay omitted it.

    ``None`` is deliberately distinct from ``0``: a missing block means "eBay told us nothing",
    and writing a zero would silently mark a live listing as sold out.
    """
    if not isinstance(item, dict):
        return None
    availability = item.get("availability")
    if not isinstance(availability, dict):
        return None
    ship_to = availability.get("shipToLocationAvailability")
    if not isinstance(ship_to, dict):
        return None
    return _as_non_negative_int(ship_to.get("quantity"))


def offer_available_quantity(offer: dict[str, Any] | None) -> int | None:
    """``Offer.availableQuantity`` — the count eBay keeps on the offer itself, or ``None``.

    ``GET /inventory_item`` is the documented home of
    ``availability.shipToLocationAvailability.quantity``, but the collection a catalogue sync
    walks has been observed without that block; the per-SKU offer lookup the same run already
    paid for carries ``availableQuantity`` (``0`` on a sold-out listing). ``None`` still means
    "eBay told us nothing" — distinct from ``0``, so a missing count is never written as a zero.
    """
    if not isinstance(offer, dict):
        return None
    return _as_non_negative_int(offer.get("availableQuantity"))


def offer_listing_sold_quantity(offer: dict[str, Any] | None) -> int | None:
    """``Offer.listing.soldQuantity`` — how many units the published listing has sold.

    eBay keeps a published offer alive at ``availableQuantity: 0`` with
    ``listing.listingStatus: "OUT_OF_STOCK"`` once its stock sells, and reports the count beside
    it. The orders feed stays the authority on *which* orders sold (and which came back), but
    that feed is windowed by ``EBAY_SALES_LOOKBACK_DAYS`` — a sale older than the window is only
    visible here. ``None`` when eBay omitted the block.
    """
    if not isinstance(offer, dict):
        return None
    listing = offer.get("listing")
    if not isinstance(listing, dict):
        return None
    return _as_non_negative_int(listing.get("soldQuantity"))


def _as_non_negative_int(value: Any) -> int | None:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


__all__ = [
    "BULK_INVENTORY_PATH",
    "BULK_PRICE_QUANTITY_PATH",
    "INVENTORY_ITEMS_PATH",
    "INVENTORY_ITEM_PATH",
    "availability_quantity",
    "bulk_create_or_replace_inventory_item",
    "bulk_update_price_quantity",
    "offer_available_quantity",
    "offer_listing_sold_quantity",
    "create_or_replace_inventory_item",
    "get_inventory_item",
    "iter_inventory_items",
]

