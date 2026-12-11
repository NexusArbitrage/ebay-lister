"""Inventory synchronisation — pull eBay's own state back into our rows.

The publish pipeline is one-way (local → eBay). This module is the other direction, and it is
written around one rule: **a sync costs a bounded number of calls, never one per listing per
field.**

One run is a paged item walk, one offer lookup per SKU, and a paged orders walk:

* ``GET /sell/inventory/v1/inventory_item`` — remaining quantity per SKU. This is the only
  collection that can be walked account-wide (``EBAY_SYNC_PAGE_SIZE`` per page);
* ``GET /sell/inventory/v1/offer?sku=…`` — offer status, listing id and price. eBay **requires**
  a ``sku`` here (``25707`` without one), so the SKUs come from the items above plus the products
  we hold, deduplicated, and each one costs a single call;
* ``GET /sell/fulfillment/v1/order`` — units sold in the lookback window, which is the only way
  to know how many left the shelf (eBay reports *remaining* quantity, not sold).

So a run costs ``⌈items/page⌉ + N_skus + ⌈orders/page⌉`` metered calls (plus one OAuth token
exchange the meter books separately) — 500 listings reconcile in ~506 calls, never 1500.

Deliberate details:

* **``403`` on orders is not a failure.** Reading orders needs ``sell.fulfillment``; a refresh
  token minted before that scope existed still syncs quantity and status. The run reports
  ``orders_error`` and carries on.
* **One bad SKU never fails the run.** A malformed local SKU makes eBay reject that one offer
  lookup (``25707``); the problem is recorded against the row and the rest of the catalogue still
  syncs.
* **A missing number never becomes a zero.** eBay omitting a quantity means "unknown", so the
  stored value is left alone — otherwise one partial response would mark the whole catalogue
  sold out.
* **Status changes are audited.** ``SOLD``/``ENDED`` come from eBay, so they go through
  :func:`approval_service.record_status` with ``actor=EBAY`` and land in the history table.
* **The meter is read as a delta.** ``CallTracker`` is shared with the publish runs, so the
  outcome reports ``api_calls`` after minus before, and never resets the counter.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import OfferStatus, ProductStatus, StatusActor
from app.models.ebay import ProductListing
from app.models.product import Product
from app.services import approval_service, dispatch_service
from app.services.ebay import fulfillment, inventory, offers
from app.services.ebay.client import EbayClient, format_ebay_errors
from app.services.ebay.errors import EbayApiError, EbayError
from app.services.ebay.mapper import money_to_cents

logger = get_logger("inventory.sync")

#: Why a listing we believed was on eBay came back empty (stored per row, never fatal).
NO_EBAY_RECORD_ERROR = "eBay has neither an inventory item nor an offer for this SKU."

#: How many per-row errors one run reports (the first ones are the interesting ones).
MAX_REPORTED_ERRORS = 10

#: eBay ``Offer.status`` → our ``OfferStatus``. ``PUBLISHED_WITH_CHANGES`` is still live:
#: a revised listing that has not been re-published yet.
OFFER_STATUS_MAP: dict[str, OfferStatus] = {
    "PUBLISHED": OfferStatus.PUBLISHED,
    "PUBLISHED_WITH_CHANGES": OfferStatus.PUBLISHED,
    "UNPUBLISHED": OfferStatus.CREATED,
    "ENDED": OfferStatus.ENDED,
    "SUSPENDED": OfferStatus.SUSPENDED,
    "OUT_OF_STOCK": OfferStatus.PUBLISHED,
}

#: Product statuses that mean "we believe this is live on eBay".
LIVE_PRODUCT_STATUSES = frozenset(
    {ProductStatus.PUBLISHED, ProductStatus.PUBLISHING, ProductStatus.PUBLISH_FAILED}
)


@dataclass(frozen=True, slots=True)
class SyncOutcome:
    """What one sync pulled and wrote (the route turns this into the JSON response)."""

    marketplace_id: str
    inventory_items: int = 0
    offers_seen: int = 0
    orders_seen: int = 0
    products_scanned: int = 0
    products_updated: int = 0
    listings_updated: int = 0
    sold_skus: int = 0
    #: Pick-list rows created or refreshed from the same order feed (``0`` when it was refused).
    dispatch_units: int = 0
    ebay_calls: int = 0
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime = field(default_factory=utcnow)
    #: ``None`` when the order feed answered; the reason when it could not be read.
    orders_error: str | None = None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Applied:
    """Per-product outcome flags, summed into the run's counters."""

    product_updated: bool = False
    listing_updated: bool = False


@dataclass(frozen=True, slots=True)
class _Collected:
    """What eBay answered: items and offers keyed by SKU, plus the SKUs it refused to answer.

    ``problems`` maps ``sku → reason`` for an offer lookup that failed on its own (a malformed
    local SKU, say). Keeping it here rather than raising means one bad row cannot cost a run.
    """

    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    offers_by_sku: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)


def sync_inventory(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings | None = None,
    product_id: int | None = None,
) -> SyncOutcome:
    """Reconcile one product (``product_id``) or the whole catalogue with eBay.

    The caller commits; a failure raised here leaves the session untouched, so a rejected eBay
    write can never leave half a sync behind.
    """
    resolved = settings or get_settings()
    marketplace_id = resolved.ebay_marketplace_id
    started = utcnow()
    calls_before = client.tracker.api_calls
    errors: list[str] = []

    products = _products_to_sync(db, product_id)
    if not products:
        # Nothing to reconcile: spending a token exchange and three calls to learn that is waste.
        return SyncOutcome(marketplace_id=marketplace_id, started_at=started, finished_at=utcnow())
    collected = (
        _collect_single(client, products[0], marketplace_id)
        if product_id is not None
        else _collect_all(client, products, marketplace_id, resolved)
    )

    orders, orders_error = _collect_orders(client, resolved)
    sold = fulfillment.sold_units_by_sku(orders)
    now = utcnow()

    products_updated = 0
    listings_updated = 0
    for product in products:
        sku = _product_sku(product)
        applied = _apply_product(
            db,
            product,
            collected.items.get(sku),
            collected.offers_by_sku.get(sku, []),
            sold.get(sku, 0),
            marketplace_id=marketplace_id,
            now=now,
            errors=errors,
            sync_error=collected.problems.get(sku),
        )
        products_updated += int(applied.product_updated)
        listings_updated += int(applied.listing_updated)

    # The same feed that just counted the sales says which parcels those sales belong to, so
    # the pick list is refreshed here rather than in a second pass over eBay (0 extra calls).
    dispatch_units = dispatch_service.record_units(db, orders, marketplace_id=marketplace_id)

    db.flush()
    outcome = SyncOutcome(
        marketplace_id=marketplace_id,
        inventory_items=len(collected.items),
        offers_seen=sum(len(rows) for rows in collected.offers_by_sku.values()),
        orders_seen=len(orders),
        products_scanned=len(products),
        products_updated=products_updated,
        listings_updated=listings_updated,
        sold_skus=len(sold),
        dispatch_units=dispatch_units,
        ebay_calls=client.tracker.api_calls - calls_before,
        started_at=started,
        finished_at=utcnow(),
        orders_error=orders_error,
        errors=tuple(errors),
    )
    logger.info(
        "Inventory sync (%s): %d product(s) scanned, %d updated, %d eBay call(s)%s",
        marketplace_id,
        outcome.products_scanned,
        outcome.products_updated,
        outcome.ebay_calls,
        " — order feed unavailable" if orders_error else "",
    )
    return outcome


# --------------------------------------------------------------------------- #
# Collecting eBay's side
# --------------------------------------------------------------------------- #
def _products_to_sync(db: Session, product_id: int | None) -> list[Product]:
    """The products to reconcile: one by id (``404`` when unknown) or every non-archived row."""
    if product_id is not None:
        product = db.get(Product, product_id)
        if product is None:
            raise NotFoundError(
                f"Product {product_id} does not exist.", details={"product_id": product_id}
            )
        return [product]
    return list(
        db.scalars(
            select(Product).where(Product.status != ProductStatus.ARCHIVED).order_by(Product.id)
        )
    )


def _collect_all(
    client: EbayClient,
    products: list[Product],
    marketplace_id: str,
    settings: Settings,
) -> _Collected:
    """One paged item walk, then one offer lookup per SKU.

    Only ``GET /sell/inventory/v1/inventory_item`` can be walked account-wide; the offer
    collection answers ``25707`` without a ``sku``, so the SKUs to ask about are the ones eBay
    just listed plus the ones we hold locally — deduplicated, in a stable order.
    """
    page_size = int(settings.ebay_sync_page_size)
    max_pages = int(settings.ebay_sync_max_pages)
    items: dict[str, dict[str, Any]] = {}
    for item in inventory.iter_inventory_items(client, page_size=page_size, max_pages=max_pages):
        sku = _sku(item)
        if sku:
            items[sku] = item

    skus = set(items) | {_product_sku(product) for product in products}
    skus.discard("")
    offers_by_sku, problems = _collect_offers(client, marketplace_id, skus)
    return _Collected(items=items, offers_by_sku=offers_by_sku, problems=problems)


def _collect_single(client: EbayClient, product: Product, marketplace_id: str) -> _Collected:
    """Two targeted calls instead of two paged walks — the "sync this row" button."""
    sku = _product_sku(product)
    if not sku:
        return _Collected()
    item = inventory.get_inventory_item(client, sku)
    offers_by_sku, problems = _collect_offers(client, marketplace_id, {sku})
    return _Collected(
        items={sku: item} if item else {},
        offers_by_sku=offers_by_sku,
        problems=problems,
    )


def _collect_offers(
    client: EbayClient, marketplace_id: str, skus: Iterable[str]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """One offer lookup per SKU, plus the SKUs eBay refused to answer for.

    A SKU whose lookup fails (``25707`` on a malformed local SKU, a transient ``500``) is
    recorded and skipped: the catalogue keeps syncing and the row it belongs to carries the
    reason in ``last_sync_error``. A ``404`` never reaches here — :func:`offers.get_offers_for_sku`
    reads it as "no offer yet", which is a state, not an error.
    """
    found: dict[str, list[dict[str, Any]]] = defaultdict(list)
    problems: dict[str, str] = {}
    for sku in sorted(skus):
        try:
            rows = offers.get_offers_for_sku(client, sku, marketplace_id=marketplace_id)
        except EbayApiError as exc:
            problems[sku] = _offer_lookup_error(exc)
            logger.warning("Offer lookup failed for %s: %s", sku, exc.message)
            continue
        if rows:
            found[sku] = rows
    return dict(found), problems


def _offer_lookup_error(exc: EbayApiError) -> str:
    """A per-SKU sentence for ``last_sync_error``, quoting eBay's own reason when it gave one."""
    detail = format_ebay_errors(exc.errors) or exc.message
    return f"eBay refused the offer lookup ({detail})."


def _collect_orders(
    client: EbayClient, settings: Settings
) -> tuple[list[dict[str, Any]], str | None]:
    """Orders in the lookback window; a refused feed degrades the run instead of failing it."""
    since, until = fulfillment.sales_window(settings)
    try:
        rows = list(
            fulfillment.iter_orders(
                client,
                since=since,
                until=until,
                page_size=int(settings.ebay_sync_page_size),
                max_pages=int(settings.ebay_sync_max_pages),
            )
        )
    except EbayError as exc:
        reason = _orders_error(exc)
        logger.warning("Order feed unavailable during inventory sync: %s", reason)
        return [], reason
    return rows, None


def _orders_error(exc: EbayError) -> str:
    """A sentence the UI can show, keeping eBay's own wording for anything non-403."""
    status = getattr(exc, "http_status", None)
    if status == 403:
        return (
            "eBay refused the orders feed (403). The sell.fulfillment scope is missing from the "
            "refresh token, so quantity_sold could not be refreshed."
        )
    return f"The orders feed could not be read: {exc.message}"


# --------------------------------------------------------------------------- #
# Applying eBay's side
# --------------------------------------------------------------------------- #
def _apply_product(
    db: Session,
    product: Product,
    item: dict[str, Any] | None,
    product_offers: list[dict[str, Any]],
    units_sold: int,
    *,
    marketplace_id: str,
    now: datetime,
    errors: list[str],
    sync_error: str | None = None,
) -> _Applied:
    """Write one product's eBay state onto ``products`` and its ``product_listings`` row.

    ``sync_error`` is the reason this SKU's offer lookup failed, if it did. It is carried onto
    the row (and into ``errors``) instead of aborting, and it suppresses the "eBay knows nothing
    about this SKU" verdict — a refused lookup is not evidence of absence.
    """
    offer = _primary_offer(product_offers, product)
    quantity = inventory.availability_quantity(item)
    price_cents, currency = _offer_price(offer)
    status = _offer_status(offer)
    offer_id = _offer_id(offer)
    listing_id = _listing_id(offer)
    # eBay keeps the offer published while the count reaches zero, so "published at 0 units
    # after some sold" is the one shape that is really a SOLD listing.
    sold_out = status is OfferStatus.PUBLISHED and quantity == 0 and units_sold > 0
    # A product we believed was live, which eBay now knows nothing about: worth reporting,
    # but never a reason to abort the run or to blank the stored numbers.
    missing = (
        offer is None and item is None and not sync_error and _claims_ebay_presence(product)
    )

    listing = _listing_row(db, product, marketplace_id, offer_id)
    if listing is not None:
        _write_listing(
            listing,
            offer=offer,
            quantity=quantity,
            units_sold=units_sold,
            price_cents=price_cents,
            currency=currency,
            status=status,
            listing_id=listing_id,
            now=now,
            missing=missing,
            sold_out=sold_out,
            sync_error=sync_error,
        )

    if missing:
        _note_error(errors, product, NO_EBAY_RECORD_ERROR)
    if sync_error:
        _note_error(errors, product, sync_error)

    product_updated = False
    for attribute, value in (
        ("quantity", quantity),
        ("price_cents", price_cents),
        ("currency", currency),
        ("ebay_offer_id", offer_id),
        ("ebay_listing_id", listing_id),
    ):
        if value is None or value == "":
            continue
        if getattr(product, attribute) != value:
            setattr(product, attribute, value)
            product_updated = True
    product.last_ebay_sync_at = now
    if _apply_status(db, product, status, sold_out=sold_out, now=now):
        product_updated = True
    return _Applied(product_updated=product_updated, listing_updated=listing is not None)


def _write_listing(
    listing: ProductListing,
    *,
    offer: dict[str, Any] | None,
    quantity: int | None,
    units_sold: int,
    price_cents: int | None,
    currency: str,
    status: OfferStatus | None,
    listing_id: str,
    now: datetime,
    missing: bool,
    sold_out: bool,
    sync_error: str | None = None,
) -> None:
    """Copy one offer's state onto its ledger row (absent values are left untouched)."""
    if status is not None:
        listing.offer_status = status
    if sold_out:
        # eBay still calls the offer PUBLISHED; for us it is a sold-out item, which is the
        # state the table colours and the drawer's "Sold" filter looks for.
        listing.offer_status = OfferStatus.SOLD

    if quantity is not None:
        listing.quantity = quantity
    if units_sold > 0:
        # The lookback window can only under-count, so the stored figure never goes down.
        listing.quantity_sold = max(int(listing.quantity_sold or 0), units_sold)
        listing.sold_at = listing.sold_at or now
    if price_cents is not None:
        listing.price_cents = price_cents
    if currency:
        listing.currency = currency
    if listing_id:
        listing.ebay_listing_id = listing_id
    if status is OfferStatus.ENDED and listing.ended_at is None:
        listing.ended_at = now
    if offer is not None:
        listing.raw = offer
    listing.last_synced_at = now
    if missing:
        listing.last_sync_error = NO_EBAY_RECORD_ERROR
    else:
        # A refused lookup keeps its own reason on the row; a clean one clears the old one.
        listing.last_sync_error = sync_error or None
    listing.updated_at = now


def _apply_status(
    db: Session,
    product: Product,
    status: OfferStatus | None,
    *,
    sold_out: bool,
    now: datetime,
) -> bool:
    """Move the product's status when eBay's answer says it moved (audited, ``actor=EBAY``)."""
    if status is OfferStatus.ENDED:
        if product.status not in LIVE_PRODUCT_STATUSES:
            return False
        approval_service.record_status(
            db, product, ProductStatus.ENDED, reason="Ended on eBay", actor=StatusActor.EBAY
        )
        product.ended_at = product.ended_at or now
        return True

    if status is OfferStatus.SOLD:
        if product.status is ProductStatus.SOLD:
            return False
        approval_service.record_status(
            db, product, ProductStatus.SOLD, reason="Sold on eBay", actor=StatusActor.EBAY
        )
        product.sold_at = product.sold_at or now
        return True

    if status is not OfferStatus.PUBLISHED:
        return False

    if sold_out and product.status is ProductStatus.PUBLISHED:
        # Every unit that existed has left the shelf: the listing is out of stock *because*
        # it sold out, which is a SOLD item, not merely a zero-quantity one.
        approval_service.record_status(
            db, product, ProductStatus.SOLD, reason="Sold out on eBay", actor=StatusActor.EBAY
        )
        product.sold_at = product.sold_at or now
        return True

    if product.status in (ProductStatus.PUBLISHING, ProductStatus.PUBLISH_FAILED):
        # Our ledger thought the run never finished; eBay says the offer is live.
        approval_service.record_status(
            db,
            product,
            ProductStatus.PUBLISHED,
            reason="eBay reports this offer as published",
            actor=StatusActor.EBAY,
        )
        product.published_at = product.published_at or now
        return True
    return False


# --------------------------------------------------------------------------- #
# Small readers
# --------------------------------------------------------------------------- #
def _listing_row(
    db: Session, product: Product, marketplace_id: str, offer_id: str
) -> ProductListing | None:
    """The ledger row for this product's offer, created when eBay knows an offer we do not."""
    rows = list(
        db.scalars(
            select(ProductListing)
            .where(ProductListing.product_id == product.id)
            .order_by(ProductListing.id.desc())
        )
    )
    if offer_id:
        for row in rows:
            if row.ebay_offer_id == offer_id:
                return row
        created = ProductListing(
            product_id=product.id,
            marketplace_id=marketplace_id,
            ebay_offer_id=offer_id,
        )
        db.add(created)
        return created
    for row in rows:
        if row.marketplace_id == marketplace_id:
            return row
    return rows[0] if rows else None


def _primary_offer(
    rows: list[dict[str, Any]], product: Product
) -> dict[str, Any] | None:
    """The offer we already know by id, else the first live one, else the first row."""
    if not rows:
        return None
    known = str(product.ebay_offer_id or "").strip()
    if known:
        for row in rows:
            if _offer_id(row) == known:
                return row

    def rank(row: dict[str, Any]) -> bool:
        return str(row.get("status") or "").upper() not in offers.LIVE_OFFER_STATUSES

    return min(rows, key=rank)



def _offer_status(offer: dict[str, Any] | None) -> OfferStatus | None:
    """eBay's ``Offer.status`` as our enum (``None`` when eBay sent something unknown)."""
    if not isinstance(offer, dict):
        return None
    return OFFER_STATUS_MAP.get(str(offer.get("status") or "").strip().upper())


def _offer_price(offer: dict[str, Any] | None) -> tuple[int | None, str]:
    """``(price_cents, currency)`` from ``pricingSummary.price`` (``(None, "")`` when absent)."""
    if not isinstance(offer, dict):
        return None, ""
    summary = offer.get("pricingSummary")
    price = summary.get("price") if isinstance(summary, dict) else None
    if not isinstance(price, dict):
        return None, ""
    return money_to_cents(price), str(price.get("currency") or "").strip().upper()


def _offer_id(offer: dict[str, Any] | None) -> str:
    if not isinstance(offer, dict):
        return ""
    return str(offer.get("offerId") or "").strip()


def _listing_id(offer: dict[str, Any] | None) -> str:
    """``listing.listingId``, or the flat ``listingId`` a withdrawn offer answers with."""
    if not isinstance(offer, dict):
        return ""
    listing = offer.get("listing")
    if isinstance(listing, dict):
        nested = str(listing.get("listingId") or "").strip()
        if nested:
            return nested
    return str(offer.get("listingId") or "").strip()


def _sku(entry: dict[str, Any]) -> str:
    return str(entry.get("sku") or "").strip()


def _product_sku(product: Product) -> str:
    """The key a sync indexes a product by — trimmed, so a stray space costs no lookup."""
    return str(product.sku_code or "").strip()


def _claims_ebay_presence(product: Product) -> bool:
    """``True`` when our rows say this product *should* exist on eBay."""
    return bool(
        str(product.ebay_offer_id or "").strip() or str(product.ebay_listing_id or "").strip()
    ) or product.status in LIVE_PRODUCT_STATUSES


def _note_error(errors: list[str], product: Product, message: str) -> None:
    """Keep the first few per-row problems for the response (a 500-row run stays readable)."""
    if len(errors) >= MAX_REPORTED_ERRORS:
        return
    errors.append(f"{product.sku_code}: {message}")


__all__ = [
    "LIVE_PRODUCT_STATUSES",
    "MAX_REPORTED_ERRORS",
    "NO_EBAY_RECORD_ERROR",
    "OFFER_STATUS_MAP",
    "SyncOutcome",
    "sync_inventory",
]




