"""The dispatch pick list — what has to leave the shelf, and what has already left.

An inventory sync can say *that* units sold (``quantity_sold``); only the orders feed says
*which parcel is waiting*. This module turns that feed into work and answers the warehouse's two
questions: "what do I pull?" (:func:`open_picks`) and "it is pulled" (:func:`mark_picked`).

Deliberate details:

* **One row per ``(order, SKU)``.** eBay may split the same SKU over two line items of one order;
  a picker still walks to the bin once, so :func:`record_units` sums them into one row.
* **Picked is a stamp, not a delete.** ``picked_at`` keeps the pack history, makes "mark picked"
  idempotent, and means a later sync can never put a pulled unit back on the list.
* **``Available`` is read, never stored.** The list carries the product's *current* stock beside
  the units to pull, so a short pick is visible before the operator walks to the shelf — while a
  single global quantity keeps its one meaning (stock on hand, not stock per order).
* **A line without a SKU we track is not an error.** Orders for items outside the catalogue, and
  a feed that omitted ``orderId``, are skipped here and still count as sales elsewhere: both
  sides are built on :func:`app.services.ebay.fulfillment.sold_line_items`, so "what sold" and
  "what to pick" can never drift apart.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.dispatch import DispatchUnit
from app.models.product import Product
from app.services import bin_service
from app.services.ebay.fulfillment import OrderLine, sold_line_items

logger = get_logger("dispatch")

#: Most rows one pick list returns. It is a to-do list, not an archive: a warehouse with more
#: open parcels than this has a bigger problem than a long table.
MAX_PICK_ROWS = 500


@dataclass(frozen=True, slots=True)
class PickRow:
    """One open pick plus the product behind it (``product`` is ``None`` only if it vanished)."""

    unit: DispatchUnit
    product: Product | None

    @property
    def sku_code(self) -> str:
        return self.unit.sku_code

    @property
    def to_pick(self) -> int:
        """Units of this SKU to pull for this order."""
        return int(self.unit.quantity)

    @property
    def available(self) -> int:
        """Units of this SKU still on the shelf (the product's own count, never negative)."""
        if self.product is None:
            return 0
        return max(0, int(self.product.quantity or 0))

    @property
    def short(self) -> bool:
        """``True`` when the shelf cannot cover this pick (shown in red in the pick list)."""
        return self.available < self.to_pick

    @property
    def title(self) -> str | None:
        return self.product.title if self.product is not None else None

    @property
    def storage_bin(self) -> str | None:
        """The canonical bin label (whitespace-only legacy values read as unassigned)."""
        if self.product is None:
            return None
        return bin_service.normalise_bin_value(self.product.storage_bin)


@dataclass(frozen=True, slots=True)
class PickList:
    """The open picks plus the three numbers the header shows."""

    rows: tuple[PickRow, ...] = ()

    @property
    def total(self) -> int:
        """Rows (one per order and SKU)."""
        return len(self.rows)

    @property
    def units(self) -> int:
        """Physical units to pull across every row."""
        return sum(row.to_pick for row in self.rows)

    @property
    def orders(self) -> int:
        """Distinct eBay orders on the list."""
        return len({row.unit.ebay_order_id for row in self.rows})

    @property
    def short_rows(self) -> int:
        """Rows the shelf cannot cover — the ones worth fixing before packing."""
        return sum(1 for row in self.rows if row.short)


@dataclass(frozen=True, slots=True)
class PickedUnit:
    """Result of ``mark picked``: the row as it now stands, and whether this call set the stamp."""

    row: PickRow
    already_picked: bool = False


@dataclass(frozen=True, slots=True)
class _Wanted:
    """One ``(order, SKU)`` pair the feed asked for, with its line items already summed."""

    quantity: int
    ordered_at: datetime | None = None


# --------------------------------------------------------------------------- #
# Feed → work
# --------------------------------------------------------------------------- #
def record_units(
    db: Session, orders: Iterable[Mapping[str, Any]], *, marketplace_id: str
) -> int:
    """Turn the orders feed into pick-list rows; returns how many rows were written.

    Called once per inventory sync with the same orders the sales count comes from. Rows are
    created, and unpicked ones keep their quantity and date current; a row that is already
    ``picked_at`` is left exactly as it is, so re-reading the feed cannot reopen a finished pick.
    """
    wanted = _group_lines(sold_line_items(orders))
    if not wanted:
        return 0

    products = _products_by_sku(db, {sku for _, sku in wanted})
    existing = _existing_units(db, wanted)

    written = 0
    for (order_id, sku), want in wanted.items():
        product = products.get(sku)
        if product is None:
            # An order for something the catalogue does not track: nothing to pull.
            logger.debug("Order %s sold untracked SKU %s; no pick row", order_id, sku)
            continue
        unit = existing.get((order_id, sku))
        if unit is None:
            db.add(
                DispatchUnit(
                    product_id=product.id,
                    sku_code=sku,
                    ebay_order_id=order_id,
                    marketplace_id=marketplace_id,
                    quantity=want.quantity,
                    ordered_at=want.ordered_at,
                )
            )
            written += 1
            continue
        if unit.picked_at is not None:
            continue
        if _refresh(unit, product, want, marketplace_id=marketplace_id):
            written += 1

    db.flush()
    if written:
        logger.info("Dispatch: %d pick row(s) written for %s", written, marketplace_id)
    return written


def _refresh(
    unit: DispatchUnit, product: Product, want: _Wanted, *, marketplace_id: str
) -> bool:
    """Bring one unpicked row up to date; ``True`` when anything actually changed."""
    changed = False
    for attribute, value in (
        ("product_id", product.id),
        ("marketplace_id", marketplace_id),
        ("quantity", want.quantity),
    ):
        if getattr(unit, attribute) != value:
            setattr(unit, attribute, value)
            changed = True
    if want.ordered_at is not None and unit.ordered_at != want.ordered_at:
        unit.ordered_at = want.ordered_at
        changed = True
    if changed:
        unit.updated_at = utcnow()
    return changed


def _group_lines(lines: Iterable[OrderLine]) -> dict[tuple[str, str], _Wanted]:
    """``(order_id, sku) → summed quantity``, dropping lines that cannot become a pick.

    A line eBay sent without an ``orderId`` cannot name a parcel, and a blank SKU cannot name a
    shelf position; both are dropped here rather than producing a row nobody can act on.
    """
    grouped: dict[tuple[str, str], _Wanted] = {}
    for line in lines:
        if not line.order_id or not line.sku:
            continue
        key = (line.order_id, line.sku)
        current = grouped.get(key)
        if current is None:
            grouped[key] = _Wanted(quantity=line.quantity, ordered_at=line.ordered_at)
        else:
            grouped[key] = _Wanted(
                quantity=current.quantity + line.quantity,
                # Earliest date wins, so a re-sent order keeps its original age.
                ordered_at=current.ordered_at or line.ordered_at,
            )
    return grouped


def _products_by_sku(db: Session, skus: Iterable[str]) -> dict[str, Product]:
    """Products keyed by *trimmed* SKU — a stray space in ``sku_code`` costs no match."""
    wanted = sorted({sku for sku in skus if sku})
    if not wanted:
        return {}
    by_sku: dict[str, Product] = {}
    for product in db.scalars(select(Product).where(func.trim(Product.sku_code).in_(wanted))):
        by_sku.setdefault(str(product.sku_code or "").strip(), product)
    return by_sku


def _existing_units(
    db: Session, wanted: Mapping[tuple[str, str], _Wanted]
) -> dict[tuple[str, str], DispatchUnit]:
    """The rows this feed could already have created, read in one query."""
    order_ids = sorted({order_id for order_id, _ in wanted})
    skus = sorted({sku for _, sku in wanted})
    if not order_ids or not skus:
        return {}
    rows = db.scalars(
        select(DispatchUnit).where(
            DispatchUnit.ebay_order_id.in_(order_ids), DispatchUnit.sku_code.in_(skus)
        )
    )
    return {(unit.ebay_order_id, unit.sku_code): unit for unit in rows}


# --------------------------------------------------------------------------- #
# Work → the list
# --------------------------------------------------------------------------- #
def open_picks(db: Session, *, limit: int = MAX_PICK_ROWS) -> PickList:
    """Every unpicked row in shelf-walk order, with its product.

    Rows are sorted in Python because the bin ordering is *natural* ("A-2" before "A-10")
    and unassigned items must come last — neither is expressible as a portable SQL
    ``ORDER BY`` on SQLite. Within one bin the oldest parcel goes first (undated orders
    last), then order id and SKU break ties, so the walk is deterministic. The limit is
    applied after sorting, so a capped list is still the first rows of the walk.
    """
    rows = list(
        db.scalars(
            select(DispatchUnit)
            .where(DispatchUnit.picked_at.is_(None))
            .options(selectinload(DispatchUnit.product))
        )
    )
    picks = [PickRow(unit=unit, product=unit.product) for unit in rows]
    picks.sort(key=_pick_sort_key)
    return PickList(rows=tuple(picks[: max(1, int(limit))]))


def _pick_sort_key(row: PickRow) -> tuple[Any, ...]:
    """Shelf walk: natural bin order, unassigned last; oldest order first inside a bin."""
    ordered_at = row.unit.ordered_at
    return (
        bin_service.bin_sort_key(row.storage_bin),
        # ``False < True``, so dated parcels come before the undated ones.
        ordered_at is None,
        ordered_at,
        row.unit.ebay_order_id,
        row.unit.sku_code,
    )


def mark_picked(db: Session, unit_id: int, *, now: datetime | None = None) -> PickedUnit:
    """Stamp one row as pulled. Idempotent: a second call keeps the first moment.

    Raises :class:`NotFoundError` for an unknown id — the pick list the operator is looking at
    was rebuilt in another tab, and silently succeeding would hide that.
    """
    unit = db.get(DispatchUnit, unit_id)
    if unit is None:
        raise NotFoundError(
            f"Dispatch unit {unit_id} does not exist.", details={"unit_id": unit_id}
        )
    already = unit.picked_at is not None
    if not already:
        # Keep the stamp in a local: ``picked_at`` is nullable, ``updated_at`` is not, and the
        # two must carry the same moment.
        stamped = now or utcnow()
        unit.picked_at = stamped
        unit.updated_at = stamped
        db.flush()
    return PickedUnit(row=PickRow(unit=unit, product=unit.product), already_picked=already)


__all__ = [
    "MAX_PICK_ROWS",
    "PickList",
    "PickRow",
    "PickedUnit",
    "mark_picked",
    "open_picks",
    "record_units",
]



