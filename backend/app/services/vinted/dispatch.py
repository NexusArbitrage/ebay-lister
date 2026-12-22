"""Vinted → dispatch pick rows (Phase 2B, **0 Dotb calls**).

The eBay pick list is written from the orders feed during an inventory sync; Vinted's comes
from the local mirror instead. Nothing here touches the network: the orders, items and product
links were already written by :func:`app.services.vinted.sync.sync_vinted` (or by a webhook's
next sync), so building the warehouse's work is one SQLite read plus one local write.

What is pickable (an **exclude-list**, so a new Dotb status stays pickable until someone decides
it means "gone"):

* the order is still ``IN_TRANSIT`` — a delivered, refunded or cancelled sale is not a parcel to
  pull off the shelf; and
* ``normalized_status`` is not in :data:`PICKED_UP_STATUSES` (``shipped``) — the label is on the
  parcel and the carrier has it, so there is nothing left to pick.

A Vinted order item has **no quantity column**: one line is one unit. Two items of the same SKU
on one order are therefore two units of one ``(order, SKU)`` row — the same row a picker walks
to the bin for once.

A line whose SKU cannot be resolved to a catalogue product is **not** a pick row: it has no shelf
position. It is surfaced instead as an :class:`UnlinkedLine` so the warehouse never silently
misses a sale it cannot ship (the fix is the product link, not a pick).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import VintedOrderLifecycle
from app.models.dispatch import DispatchUnit
from app.models.product import Product
from app.models.vinted import VintedOrder, VintedOrderItem
from app.services.vinted.mapper import clean_text

logger = get_logger("vinted.dispatch")

#: The channel value on every row this module writes (migration 0020's CHECK allows it).
VINTED_CHANNEL = "VINTED"

#: ``dispatch_units.marketplace_id`` for Vinted rows. Vinted has no marketplace id of its own;
#: the channel already names it, and the column exists so the eBay writer has somewhere to put
#: ``EBAY_US``. ``"VINTED"`` is the honest constant for the same slot.
VINTED_MARKETPLACE_ID = "VINTED"

#: The only lifecycle state that is still a parcel to pull. A delivered order is already out the
#: door; a refunded or cancelled one never left.
PICKABLE_LIFECYCLE = VintedOrderLifecycle.IN_TRANSIT

#: Dotb ``normalized_status`` values that mean the parcel has already been handed to the carrier.
#: An exclude-list on purpose: ``packed``, an unknown status and ``None`` all stay pickable, so a
#: new Dotb status can never silently hide work from the warehouse.
PICKED_UP_STATUSES: frozenset[str] = frozenset({"shipped"})

#: Most unlinked lines the queue's warning panel lists (the count is always exact).
MAX_UNLINKED_ITEMS = 50


def is_pickable(order: VintedOrder) -> bool:
    """``True`` when the order is still a parcel to pull off the shelf.

    The rule is an exclude-list (see the module docstring): ``IN_TRANSIT`` and a status that is
    not already shipped. ``packed``, an unknown status and a missing one all stay pickable.
    """
    if order.lifecycle_state != PICKABLE_LIFECYCLE:
        return False
    status = (order.normalized_status or "").strip().lower()
    return status not in PICKED_UP_STATUSES


@dataclass(frozen=True, slots=True)
class UnlinkedLine:
    """One pickable Vinted item that cannot become a pick row: no linked catalogue product.

    Non-financial by construction: it says which parcel, what the buyer will receive and where
    the label is, never what it was worth.
    """

    order_ref: str
    title: str | None = None
    sku_code: str | None = None
    buyer_name: str | None = None
    shipping_deadline_date: datetime | None = None
    carrier_name: str | None = None
    shipping_label_url: str | None = None
    thumbnail_url: str | None = None


@dataclass(frozen=True, slots=True)
class UnlinkedView:
    """Every unlinked line on the pickable orders plus the capped list the panel shows."""

    count: int = 0
    items: tuple[UnlinkedLine, ...] = ()


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    """What one :func:`record_vinted_units` pass did (0 Dotb calls)."""

    written: int = 0
    unlinked_count: int = 0
    unlinked_items: tuple[UnlinkedLine, ...] = ()


@dataclass(frozen=True, slots=True)
class _Wanted:
    """One ``(order, SKU)`` pair to pull, with its item lines already counted."""

    product_id: int
    quantity: int
    ordered_at: datetime | None = None


def record_vinted_units(db: Session, *, now: datetime | None = None) -> RefreshOutcome:
    """Write a pick row for every pickable Vinted ``(order, SKU)``; returns what it did.

    Idempotent in the same way the eBay writer is: a row that does not exist is created, an
    unpicked row keeps its quantity and order date current, and a row already stamped
    ``picked_at`` is left exactly as it is — re-deriving can never reopen finished work. Nothing
    is deleted, and the product's ``quantity`` (stock on hand) is never touched.
    """
    wanted, unlinked = _plan(db)
    written = 0
    if wanted:
        existing = _existing_units(db, sorted({order_ref for order_ref, _ in wanted}))
        for (order_ref, sku), want in wanted.items():
            unit = existing.get((order_ref, sku))
            if unit is None:
                db.add(
                    DispatchUnit(
                        product_id=want.product_id,
                        sku_code=sku,
                        channel=VINTED_CHANNEL,
                        ebay_order_id=order_ref,
                        marketplace_id=VINTED_MARKETPLACE_ID,
                        quantity=want.quantity,
                        ordered_at=want.ordered_at,
                    )
                )
                written += 1
                continue
            if unit.picked_at is not None:
                continue
            if _refresh(unit, want, now=now):
                written += 1
        db.flush()
    if written:
        logger.info("Dispatch: %d Vinted pick row(s) written (0 Dotb calls)", written)
    return RefreshOutcome(
        written=written,
        unlinked_count=len(unlinked),
        unlinked_items=tuple(unlinked[:MAX_UNLINKED_ITEMS]),
    )


def unlinked_lines(db: Session, *, limit: int = MAX_UNLINKED_ITEMS) -> UnlinkedView:
    """The pickable Vinted items with no catalogue link — a pure read, 0 writes, 0 calls."""
    _, unlinked = _plan(db)
    return UnlinkedView(
        count=len(unlinked),
        items=tuple(unlinked[: max(0, int(limit))]),
    )


def _refresh(unit: DispatchUnit, want: _Wanted, *, now: datetime | None) -> bool:
    """Bring one unpicked Vinted row up to date; ``True`` when anything actually changed."""
    changed = False
    for attribute, value in (
        ("product_id", want.product_id),
        ("marketplace_id", VINTED_MARKETPLACE_ID),
        ("quantity", want.quantity),
    ):
        if getattr(unit, attribute) != value:
            setattr(unit, attribute, value)
            changed = True
    if want.ordered_at is not None and unit.ordered_at != want.ordered_at:
        unit.ordered_at = want.ordered_at
        changed = True
    if changed:
        unit.updated_at = now or utcnow()
    return changed


def _existing_units(db: Session, order_refs: list[str]) -> dict[tuple[str, str], DispatchUnit]:
    """The Vinted rows this derivation could already have created, read in one query."""
    if not order_refs:
        return {}
    rows = db.scalars(
        select(DispatchUnit).where(
            DispatchUnit.channel == VINTED_CHANNEL,
            DispatchUnit.ebay_order_id.in_(order_refs),
        )
    )
    return {(unit.ebay_order_id, unit.sku_code): unit for unit in rows}


def _plan(db: Session) -> tuple[dict[tuple[str, str], _Wanted], list[UnlinkedLine]]:
    """One pass over the pickable orders: the rows to write and the lines that cannot be one."""
    orders = _pickable_orders(db)
    if not orders:
        return {}, []

    items = [item for order in orders for item in order.items]
    by_id, by_sku = _products(db, items)

    wanted: dict[tuple[str, str], _Wanted] = {}
    unlinked: list[UnlinkedLine] = []
    for order in orders:
        order_ref = str(order.dotb_order_id)
        for item in order.items:
            product = _linked_product(item, by_id=by_id, by_sku=by_sku)
            if product is None:
                unlinked.append(_unlinked_line(order, item))
                continue
            # A product linked by id whose mirror row carried a blank SKU falls back to the
            # product's own code — that is the shelf label, and it beats "unlinked".
            sku_code = clean_text(item.sku, 64) or clean_text(product.sku_code, 64)
            if not sku_code:
                unlinked.append(_unlinked_line(order, item))
                continue
            key = (order_ref, sku_code)
            current = wanted.get(key)
            if current is None:
                wanted[key] = _Wanted(
                    product_id=int(product.id),
                    quantity=1,
                    ordered_at=order.order_date,
                )
            else:
                # One item row is one unit, so a second line of the same SKU adds one unit.
                wanted[key] = _Wanted(
                    product_id=int(product.id),
                    quantity=current.quantity + 1,
                    ordered_at=current.ordered_at or order.order_date,
                )
    return wanted, unlinked


def _pickable_orders(db: Session) -> list[VintedOrder]:
    """Every mirrored order that is still a parcel to pull, oldest first (items eager-loaded).

    The SQL filter is the ``IN_TRANSIT`` half of :func:`is_pickable`; the status half runs in
    Python so the exclude-list lives in exactly one place.
    """
    candidates = db.scalars(
        select(VintedOrder)
        .where(VintedOrder.lifecycle_state == PICKABLE_LIFECYCLE)
        .options(selectinload(VintedOrder.items))
        .order_by(VintedOrder.order_date, VintedOrder.id)
    )
    return [order for order in candidates if is_pickable(order)]


def _products(
    db: Session, items: list[VintedOrderItem]
) -> tuple[dict[int, Product], dict[str, Product]]:
    """The products these items could link to, by id and by *trimmed* ``sku_code``."""
    product_ids = sorted({int(item.product_id) for item in items if item.product_id})
    skus = sorted({sku for sku in (clean_text(item.sku, 64) for item in items) if sku})
    by_id: dict[int, Product] = {}
    if product_ids:
        by_id = {
            int(product.id): product
            for product in db.scalars(select(Product).where(Product.id.in_(product_ids)))
        }
    by_sku: dict[str, Product] = {}
    if skus:
        for product in db.scalars(select(Product).where(func.trim(Product.sku_code).in_(skus))):
            by_sku.setdefault(str(product.sku_code or "").strip(), product)
    return by_id, by_sku


def _linked_product(
    item: VintedOrderItem, *, by_id: dict[int, Product], by_sku: dict[str, Product]
) -> Product | None:
    """The catalogue product behind one item: the id link first, then the SKU."""
    if item.product_id is not None:
        product = by_id.get(int(item.product_id))
        if product is not None:
            return product
    sku = clean_text(item.sku, 64)
    if sku:
        return by_sku.get(sku)
    return None


def _unlinked_line(order: VintedOrder, item: VintedOrderItem) -> UnlinkedLine:
    """One warning-panel line: enough to find the parcel, no money."""
    return UnlinkedLine(
        order_ref=str(order.dotb_order_id),
        title=item.title or order.title,
        sku_code=clean_text(item.sku, 64),
        buyer_name=order.buyer_name,
        shipping_deadline_date=order.shipping_deadline_date,
        carrier_name=order.carrier_name,
        shipping_label_url=order.shipping_label_url,
        thumbnail_url=item.thumbnail_url,
    )


__all__ = [
    "MAX_UNLINKED_ITEMS",
    "PICKABLE_LIFECYCLE",
    "PICKED_UP_STATUSES",
    "VINTED_CHANNEL",
    "VINTED_MARKETPLACE_ID",
    "RefreshOutcome",
    "UnlinkedLine",
    "UnlinkedView",
    "is_pickable",
    "record_vinted_units",
    "unlinked_lines",
]
