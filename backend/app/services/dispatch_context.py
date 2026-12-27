"""Warehouse-only context for the unified dispatch queue (Phase 2B, **0 network calls**).

The pick list itself is :mod:`app.services.dispatch_service`; this module joins the handful of
*non-financial* read-only fields that help someone standing at a shelf pack the right parcel:

* ``thumbnail_url`` — the product's primary photo (same URL the review editor shows), falling
  back to the Vinted item's own thumbnail when the product has no photos;
* ``buyer_name`` / ``buyer_postcode`` / ``account_login`` / ``shipping_deadline_date`` /
  ``carrier_name`` / ``tracking_code`` / ``shipping_label_url`` — read straight off the local
  Vinted mirror (the postcode from the order's ``shipPostalCode``);
* for **eBay** rows, ``carrier_name`` / ``tracking_code`` / ``label_purchased_at`` and the
  buyer's ``buyer_name`` / ``buyer_postcode`` come from the ``dispatch_units`` row itself: the
  inventory sync stamps them from the shipment and the ``shipTo`` the orders feed reported when
  eBay marked the parcel ``FULFILLED`` (migrations 0023 and 0025). There is still no eBay buyer
  mirror, so ``account_login`` and the label URL stay ``None`` on that channel.

Nothing here calls Dotb, eBay or Xero, and **nothing here reads a money column**: the queue is a
staff surface, not a finances one.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.photo import Photo
from app.models.vinted import VintedOrder, VintedOrderItem
from app.schemas.photo import PhotoRead
from app.services.dispatch_service import PickRow
from app.services.listing_service import ACTIVE_PHOTO_STATUSES

#: The channel whose mirror carries the fulfillment details.
VINTED_CHANNEL = "VINTED"


@dataclass(frozen=True, slots=True)
class RowContext:
    """The non-financial fulfillment details joined onto one pick row."""

    thumbnail_url: str | None = None
    buyer_name: str | None = None
    buyer_postcode: str | None = None
    account_login: str | None = None
    shipping_deadline_date: datetime | None = None
    carrier_name: str | None = None
    tracking_code: str | None = None
    shipping_label_url: str | None = None
    #: When the marketplace reported a bought label (eBay ``FULFILLED``, migration 0025).
    label_purchased_at: datetime | None = None

    @property
    def label_ready(self) -> bool:
        """``True`` when the parcel has a label on record — eBay stamp or Vinted mirror label."""
        return self.label_purchased_at is not None or bool(self.shipping_label_url)


#: What a row without any joinable context gets (all ``None``).
EMPTY_CONTEXT = RowContext()


def load(db: Session, rows: Iterable[PickRow]) -> dict[int, RowContext]:
    """``unit_id → RowContext`` for every row, in at most three local queries."""
    picks = list(rows)
    if not picks:
        return {}

    thumbnails = _product_thumbnails(db, {int(row.unit.product_id) for row in picks})
    orders = _vinted_orders(
        db, {row.order_ref for row in picks if row.channel == VINTED_CHANNEL}
    )

    contexts: dict[int, RowContext] = {}
    for row in picks:
        unit = row.unit
        thumbnail = thumbnails.get(int(unit.product_id))
        if row.channel != VINTED_CHANNEL:
            # An eBay row has no mirror to join: what the orders feed said about the shipment
            # and the buyer lives on the pick row itself (migrations 0023 and 0025).
            contexts[int(unit.id)] = RowContext(
                thumbnail_url=thumbnail,
                buyer_name=unit.buyer_name,
                buyer_postcode=unit.buyer_postcode,
                carrier_name=unit.carrier_name,
                tracking_code=unit.tracking_code,
                label_purchased_at=unit.label_purchased_at,
            )
            continue
        order = orders.get(row.order_ref)
        if order is None:
            contexts[int(unit.id)] = RowContext(
                thumbnail_url=thumbnail,
                buyer_name=unit.buyer_name,
                buyer_postcode=unit.buyer_postcode,
                carrier_name=unit.carrier_name,
                tracking_code=unit.tracking_code,
                label_purchased_at=unit.label_purchased_at,
            )
            continue
        contexts[int(unit.id)] = RowContext(
            thumbnail_url=thumbnail or _item_thumbnail(order, row),
            buyer_name=order.buyer_name or unit.buyer_name,
            buyer_postcode=order.ship_postal_code or unit.buyer_postcode,
            account_login=order.account_login,
            shipping_deadline_date=order.shipping_deadline_date,
            carrier_name=order.carrier_name or unit.carrier_name,
            tracking_code=order.tracking_code or unit.tracking_code,
            shipping_label_url=order.shipping_label_url,
            label_purchased_at=unit.label_purchased_at,
        )
    return contexts


def _product_thumbnails(db: Session, product_ids: set[int]) -> dict[int, str]:
    """``product_id → thumbnail URL``: the primary active photo, else the first one."""
    if not product_ids:
        return {}
    photos = db.scalars(
        select(Photo)
        .where(Photo.product_id.in_(sorted(product_ids)), Photo.status.in_(ACTIVE_PHOTO_STATUSES))
        .order_by(Photo.product_id, Photo.sort_index, Photo.id)
    )
    primary: dict[int, Photo] = {}
    first: dict[int, Photo] = {}
    for photo in photos:
        product_id = int(photo.product_id or 0)
        first.setdefault(product_id, photo)
        if photo.is_primary:
            primary.setdefault(product_id, photo)
    return {
        product_id: PhotoRead.from_photo(primary.get(product_id) or photo).thumbnail_url
        for product_id, photo in first.items()
    }


def _vinted_orders(db: Session, order_refs: set[str]) -> dict[str, VintedOrder]:
    """The mirrored Vinted orders these rows belong to (with their items for the thumbnails)."""
    if not order_refs:
        return {}
    return {
        str(order.dotb_order_id): order
        for order in db.scalars(
            select(VintedOrder)
            .where(VintedOrder.dotb_order_id.in_(sorted(order_refs)))
            .options(selectinload(VintedOrder.items))
        )
    }


def _item_thumbnail(order: VintedOrder, row: PickRow) -> str | None:
    """The Vinted item's own picture — the fallback when the product has no photo yet."""
    for item in order.items:
        if _matches(item, row):
            return item.thumbnail_url
    return None


def _matches(item: VintedOrderItem, row: PickRow) -> bool:
    """Does this order item name the row's SKU? Id link first, then the trimmed SKU string."""
    if item.product_id is not None and int(item.product_id) == int(row.unit.product_id):
        return True
    return str(item.sku or "").strip() == row.sku_code


__all__ = ["EMPTY_CONTEXT", "RowContext", "load"]
