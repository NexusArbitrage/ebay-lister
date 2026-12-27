"""The dispatch pick list — what has to leave the shelf, and what has already left.

An inventory sync can say *that* units sold (``quantity_sold``); only the orders feed says
*which parcel is waiting*. This module turns that feed into work and answers the warehouse's
questions: "what do I pull?" (:func:`open_picks`), "it is pulled" (:func:`mark_picked`), "it is
boxed" (:func:`mark_packed`) and "it is gone" (:func:`mark_dispatched`).

Deliberate details:

* **One row per ``(order, SKU)``.** eBay may split the same SKU over two line items of one order;
  a picker still walks to the bin once, so :func:`record_units` sums them into one row.
* **Every stage is a stamp, not a delete (migration 0023).** ``picked_at`` → ``packed_at`` →
  ``dispatched_at``, each set once and idempotent, and the row stays on screen from one stage to
  the next: the default list is every parcel that has **not** been dispatched. :func:`unpick`,
  :func:`unpack` and :func:`undispatch` are the deliberate undos — each clears the stage it names
  and any later stamp, so a mis-tap can always be corrected and the stamps never contradict.
* **A label is not a dispatch (migration 0025).** When eBay reports an order or line ``FULFILLED``
  the same payload names the carrier and tracking number, so :func:`record_units` stamps
  ``label_purchased_at`` (never overwriting an existing one) and the buyer's name and postcode:
  the parcel is *label ready*, and ``dispatched_at`` stays empty until a human says it left. That
  costs **0 extra calls**: no ``fulfillmentHrefs``. ``label_purchased_at`` is a marketplace fact,
  so none of the undos (:func:`unpick`, :func:`unpack`, :func:`undispatch`) clears it.
* **"Dispatch all packed" is one tap over the packed rows.** :func:`dispatch_packed` stamps every
  ``PACKED`` parcel and leaves everything else alone — it never advances a row that was not packed
  and never invents a label; the count of parcels that went out without one is reported instead.
* **``Available`` is read, never stored.** The list carries the product's *current* stock beside
  the units to pull, so a short pick is visible before the operator walks to the shelf — while a
  single global quantity keeps its one meaning (stock on hand, not stock per order).
* **Picking never touches stock.** Stamping a row records that the operator pulled it; the
  product's ``quantity`` keeps moving only through the eBay/Vinted stock feeds.
* **A line without a SKU we track is not an error.** Orders for items outside the catalogue, and
  a feed that omitted ``orderId``, are skipped here and still count as sales elsewhere: both
  sides are built on :func:`app.services.ebay.fulfillment.sold_line_items`, so "what sold" and
  "what to pick" can never drift apart.
* **Channels share one table, not one list (Phase 2B).** Every row carries ``channel``
  (``EBAY`` / ``VINTED``) and the uniqueness key is ``(channel, order, SKU)``. The readers default
  to :data:`EBAY_CHANNELS` (the orders feed's channel), while the unified ``/api/v1/dispatch``
  queue asks for :data:`app.models.dispatch.DISPATCH_CHANNELS`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.exceptions import NotFoundError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.dispatch import DISPATCH_CHANNELS, DISPATCH_STAGES, DispatchUnit
from app.models.product import Product
from app.models.vinted import VintedOrder
from app.services import bin_service
from app.services.ebay.fulfillment import OrderLine, sold_line_items

logger = get_logger("dispatch")

#: Most rows one pick list returns. It is a to-do list, not an archive: a warehouse with more
#: open parcels than this has a bigger problem than a long table.
MAX_PICK_ROWS = 500

#: The channel the eBay orders feed writes; what the low-level readers default to.
EBAY_CHANNELS: tuple[str, ...] = ("EBAY",)


@dataclass(frozen=True, slots=True)
class PickRow:
    """One open pick plus the product behind it (``product`` is ``None`` only if it vanished)."""

    unit: DispatchUnit
    product: Product | None

    @property
    def sku_code(self) -> str:
        return self.unit.sku_code

    @property
    def channel(self) -> str:
        """``EBAY`` or ``VINTED`` — which marketplace the parcel was sold on."""
        return str(self.unit.channel)

    @property
    def order_ref(self) -> str:
        """The channel's own order id (eBay order id, Dotb order uuid)."""
        return str(self.unit.ebay_order_id)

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
    """The picks a read returned plus the numbers the header shows.

    Every aggregate describes the rows this list carries. ``open_total`` is the one number that
    looks past a ``limit`` or a stage filter: it is how much *unpicked* work the channel still
    holds, which is what a "remaining" badge or a refresh message needs to say.
    """

    rows: tuple[PickRow, ...] = ()
    #: Rows that did not fit under the limit — ``> 0`` means the list was capped.
    excluded: int = 0
    #: Every unpicked (``OPEN``) row on the requested channels, regardless of the limit or stage.
    open_total: int = 0

    @property
    def total(self) -> int:
        """Rows (one per order and SKU)."""
        return len(self.rows)

    @property
    def units(self) -> int:
        """Physical units to pull across the unpicked rows returned."""
        return sum(row.to_pick for row in self.rows if row.unit.picked_at is None)

    @property
    def orders(self) -> int:
        """Distinct parcels across the unpicked rows returned (channel, order id)."""
        return len(
            {
                (row.channel, row.order_ref)
                for row in self.rows
                if row.unit.picked_at is None
            }
        )

    @property
    def short_rows(self) -> int:
        """Unpicked rows the shelf cannot cover — the ones worth fixing before packing."""
        return sum(
            1 for row in self.rows if row.unit.picked_at is None and row.short
        )

    @property
    def picked_rows(self) -> int:
        """Rows past ``OPEN`` — stamped ``picked_at`` (the ``PICKED``/``PACKED``/``DISPATCHED``)."""
        return sum(1 for row in self.rows if row.unit.picked_at is not None)

    @property
    def truncated(self) -> bool:
        """``True`` when rows were dropped by the limit."""
        return self.excluded > 0

    @property
    def by_channel(self) -> dict[str, int]:
        """Rows returned per channel, in :data:`DISPATCH_CHANNELS` order."""
        counts: dict[str, int] = {}
        for row in self.rows:
            counts[row.channel] = counts.get(row.channel, 0) + 1
        ordered = {channel: counts[channel] for channel in DISPATCH_CHANNELS if channel in counts}
        ordered.update({key: value for key, value in counts.items() if key not in ordered})
        return ordered


@dataclass(frozen=True, slots=True)
class PickedUnit:
    """Result of ``mark picked``: the row as it now stands, and whether this call set the stamp."""

    row: PickRow
    already_picked: bool = False


@dataclass(frozen=True, slots=True)
class UnpickedUnit:
    """Result of ``unpick``: the row as it now stands, and whether it was already open."""

    row: PickRow
    already_open: bool = False


@dataclass(frozen=True, slots=True)
class StagedUnit:
    """Result of a pack/dispatch stamp or its undo: the row, its stage, and whether it changed.

    ``already`` is the idempotence flag: ``True`` means the stage was already where this call
    wanted it (a double tap, or an undo of something that was never done), so nothing was
    written. ``stage`` is the row's derived stage *after* the call.
    """

    row: PickRow
    stage: str
    already: bool = False


@dataclass(frozen=True, slots=True)
class _Wanted:
    """One ``(order, SKU)`` pair the feed asked for, with its line items already summed.

    ``fulfilled`` / ``carrier_name`` / ``tracking_code`` / ``label_purchased_at`` are the
    fulfillment evidence the same order carried: what makes the parcel *label ready* without
    anyone tapping it. ``buyer_name`` / ``buyer_postcode`` are the ``shipTo`` it carried too.
    """

    quantity: int
    ordered_at: datetime | None = None
    fulfilled: bool = False
    carrier_name: str | None = None
    tracking_code: str | None = None
    label_purchased_at: datetime | None = None
    buyer_name: str | None = None
    buyer_postcode: str | None = None


@dataclass(frozen=True, slots=True)
class BulkDispatch:
    """Result of :func:`dispatch_packed` — "Dispatch all packed" in one tap.

    ``dispatched`` is what this call stamped; ``already`` were dispatched before it (idempotent
    no-ops), ``skipped`` were not packed and were deliberately left where they are, and
    ``without_label`` is how many of the newly dispatched parcels had no label on record — a
    warning, never a block.
    """

    dispatched: int = 0
    already: int = 0
    skipped: int = 0
    without_label: int = 0
    #: Unpicked (``OPEN``) rows left on the requested channels after the call.
    remaining: int = 0


# --------------------------------------------------------------------------- #
# Feed → work
# --------------------------------------------------------------------------- #
def record_units(
    db: Session,
    orders: Iterable[Mapping[str, Any]],
    *,
    marketplace_id: str,
    channel: str = "EBAY",
    label_details: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> int:
    """Turn the orders feed into pick-list rows; returns how many rows were written.

    Called once per inventory sync with the same orders the sales count comes from. Rows are
    created, and unpicked ones keep their quantity and date current; a row that is already
    ``picked_at`` is left exactly as it is, so re-reading the feed cannot reopen a finished pick.

    Fulfillment evidence is applied **even to a row the operator already ticked**: the pick is a
    stamp on this device, the feed is what knows a label exists. A row eBay reports ``FULFILLED``
    gets ``label_purchased_at`` (never overwriting one it already has), the carrier/tracking
    number and the buyer's name and postcode — 0 extra calls, because the same payload carried
    all of it. ``dispatched_at`` is **not** written here: buying the postage is not the same as
    handing the parcel over, so that stamp stays the operator's.

    ``label_details`` is optional, caller-fetched fulfillment records per order
    (:func:`app.services.ebay.fulfillment.get_shipping_fulfillment`), used only where the feed
    carried no inline ``shipments[]``; the sync caps and pays for those calls, never this module.

    ``channel`` defaults to ``EBAY`` (the inventory sync's orders feed). The Vinted mirror writes
    its rows through :func:`app.services.vinted.dispatch.record_vinted_units`, which speaks the
    same table and the same ``(channel, order, SKU)`` key.
    """
    wanted = _group_lines(
        sold_line_items(orders, shipping_fulfillments=label_details)
    )
    if not wanted:
        return 0

    products = _products_by_sku(db, {sku for _, sku in wanted})
    existing = _existing_units(db, wanted, channel=channel)
    now = utcnow()

    written = 0
    for (order_id, sku), want in wanted.items():
        product = products.get(sku)
        if product is None:
            # An order for something the catalogue does not track: nothing to pull.
            logger.debug("Order %s sold untracked SKU %s; no pick row", order_id, sku)
            continue
        unit = existing.get((order_id, sku))
        if unit is None:
            unit = DispatchUnit(
                product_id=product.id,
                sku_code=sku,
                channel=channel,
                ebay_order_id=order_id,
                marketplace_id=marketplace_id,
                quantity=want.quantity,
                ordered_at=want.ordered_at,
            )
            db.add(unit)
            _apply_fulfillment(unit, want, now=now)
            written += 1
            continue
        changed = (
            _refresh(unit, product, want, marketplace_id=marketplace_id)
            if unit.picked_at is None
            else False
        )
        if _apply_fulfillment(unit, want, now=now):
            changed = True
        if changed:
            written += 1

    db.flush()
    if written:
        logger.info(
            "Dispatch: %d pick row(s) written for %s (%s)", written, marketplace_id, channel
        )
    return written


def _apply_fulfillment(unit: DispatchUnit, want: _Wanted, *, now: datetime) -> bool:
    """Record what the feed says about the parcel; ``True`` when anything actually changed.

    The feed only ever says *the postage is bought* (``FULFILLED``): it stamps
    ``label_purchased_at`` and stores the carrier, tracking number and buyer, and it **never**
    touches ``picked_at`` / ``packed_at`` / ``dispatched_at`` — a parcel the operator has not
    handed over is still on the list even when eBay already printed its label.

    Nothing is ever overwritten with a blank: a carrier, tracking number, label date or buyer
    already stored stays. The buyer details are the one thing that *refreshes*, because an order
    correction can rename the recipient — and only to another non-empty value.
    """
    changed = False
    for attribute, value in (
        ("carrier_name", want.carrier_name),
        ("tracking_code", want.tracking_code),
        ("buyer_name", want.buyer_name),
        ("buyer_postcode", want.buyer_postcode),
    ):
        if value and getattr(unit, attribute) != value:
            setattr(unit, attribute, value)
            changed = True
    if want.fulfilled and unit.label_purchased_at is None:
        unit.label_purchased_at = want.label_purchased_at or now
        changed = True
    if changed:
        unit.updated_at = now
    return changed


def _at_least(moment: datetime, earlier: datetime | None) -> datetime:
    """``moment``, or ``earlier`` when that is already later — the stamps never go backwards."""
    if earlier is not None and earlier > moment:
        return earlier
    return moment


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
    Fulfillment details merge the same way the quantity does: one fulfilled line of a parcel is
    enough, and the first carrier/tracking/label date/buyer the feed gave is kept.
    """
    grouped: dict[tuple[str, str], _Wanted] = {}
    for line in lines:
        if not line.order_id or not line.sku:
            continue
        key = (line.order_id, line.sku)
        current = grouped.get(key)
        if current is None:
            grouped[key] = _Wanted(
                quantity=line.quantity,
                ordered_at=line.ordered_at,
                fulfilled=line.fulfilled,
                carrier_name=line.carrier_name,
                tracking_code=line.tracking_code,
                label_purchased_at=line.label_purchased_at,
                buyer_name=line.buyer_name,
                buyer_postcode=line.buyer_postcode,
            )
        else:
            grouped[key] = _Wanted(
                quantity=current.quantity + line.quantity,
                # Earliest date wins, so a re-sent order keeps its original age.
                ordered_at=current.ordered_at or line.ordered_at,
                fulfilled=current.fulfilled or line.fulfilled,
                carrier_name=current.carrier_name or line.carrier_name,
                tracking_code=current.tracking_code or line.tracking_code,
                label_purchased_at=current.label_purchased_at or line.label_purchased_at,
                buyer_name=current.buyer_name or line.buyer_name,
                buyer_postcode=current.buyer_postcode or line.buyer_postcode,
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
    db: Session, wanted: Mapping[tuple[str, str], _Wanted], *, channel: str = "EBAY"
) -> dict[tuple[str, str], DispatchUnit]:
    """The rows this feed could already have created **on one channel**, read in one query."""
    order_ids = sorted({order_id for order_id, _ in wanted})
    skus = sorted({sku for _, sku in wanted})
    if not order_ids or not skus:
        return {}
    rows = db.scalars(
        select(DispatchUnit).where(
            DispatchUnit.channel == channel,
            DispatchUnit.ebay_order_id.in_(order_ids),
            DispatchUnit.sku_code.in_(skus),
        )
    )
    return {(unit.ebay_order_id, unit.sku_code): unit for unit in rows}


# --------------------------------------------------------------------------- #
# Work → the list
# --------------------------------------------------------------------------- #
def open_picks(
    db: Session,
    *,
    channels: Iterable[str] = EBAY_CHANNELS,
    stage: str | None = None,
    limit: int = MAX_PICK_ROWS,
) -> PickList:
    """The picks on ``channels`` in shelf-walk order, with their products.

    Rows are sorted in Python because the bin ordering is *natural* ("A-2" before "A-10")
    and unassigned items must come last — neither is expressible as a portable SQL
    ``ORDER BY`` on SQLite. Within one bin the oldest parcel goes first (undated orders
    last), then order id and SKU break ties, so the walk is deterministic. The limit is
    applied after sorting, so a capped list is still the first rows of the walk.

    ``channels`` defaults to :data:`EBAY_CHANNELS` — the channel the orders feed writes — so a
    caller that does not name one is eBay-only by construction. The unified ``/api/v1/dispatch``
    queue passes :data:`DISPATCH_CHANNELS`.

    ``stage`` is the queue's filter. Left blank (the default) the list is **every parcel that
    has not been dispatched yet** — ``OPEN``, ``PICKED`` and ``PACKED`` — so ticking a pick keeps
    the row on screen with its next action instead of hiding it. ``"OPEN"`` is the legacy
    to-do list, ``"DISPATCHED"`` is the shipped history and ``"ALL"`` drops the filter entirely.
    Stages are derived from the stamps, so a row is in exactly one of them and the least
    advanced stage always comes first.
    """
    wanted_channels = tuple(dict.fromkeys(channels))
    if not wanted_channels:
        return PickList()
    wanted_stage = str(stage or "").strip().upper() or None
    statement = (
        select(DispatchUnit)
        .where(DispatchUnit.channel.in_(wanted_channels))
        .options(selectinload(DispatchUnit.product))
    )
    if wanted_stage != "ALL":
        statement = statement.where(
            DispatchUnit.dispatched_at.is_(None)
            if wanted_stage is None
            else _stage_clause(wanted_stage)
        )

    picks = [PickRow(unit=unit, product=unit.product) for unit in db.scalars(statement)]
    picks.sort(key=_pick_sort_key)
    cap = max(1, int(limit))
    return PickList(
        rows=tuple(picks[:cap]),
        excluded=max(0, len(picks) - cap),
        open_total=open_count(db, channels=wanted_channels),
    )


def _stage_clause(stage: str) -> Any:
    """The SQL half of a stage filter — the same precedence as :attr:`DispatchUnit.stage`.

    ``DISPATCHED`` beats ``PACKED`` beats ``PICKED`` beats ``OPEN``, so the four clauses
    partition the table: no row is in two tabs and none falls between them.
    """
    if stage == "DISPATCHED":
        return DispatchUnit.dispatched_at.is_not(None)
    if stage == "PACKED":
        return DispatchUnit.dispatched_at.is_(None) & DispatchUnit.packed_at.is_not(None)
    if stage == "PICKED":
        return (
            DispatchUnit.dispatched_at.is_(None)
            & DispatchUnit.packed_at.is_(None)
            & DispatchUnit.picked_at.is_not(None)
        )
    if stage == "OPEN":
        return (
            DispatchUnit.dispatched_at.is_(None)
            & DispatchUnit.packed_at.is_(None)
            & DispatchUnit.picked_at.is_(None)
        )
    raise ValueError(f"Unknown dispatch stage: {stage!r}")


def open_count(db: Session, *, channels: Iterable[str] = EBAY_CHANNELS) -> int:
    """How many rows are still unpicked on ``channels`` (uncapped, one ``COUNT`` query)."""
    wanted_channels = tuple(dict.fromkeys(channels))
    if not wanted_channels:
        return 0
    total = db.scalar(
        select(func.count())
        .select_from(DispatchUnit)
        .where(
            DispatchUnit.channel.in_(wanted_channels),
            DispatchUnit.picked_at.is_(None),
        )
    )
    return int(total or 0)


def _pick_sort_key(row: PickRow) -> tuple[Any, ...]:
    """Shelf walk: least advanced stage first, natural bin order, unassigned last."""
    ordered_at = row.unit.ordered_at
    return (
        # The to-do end of the list leads: OPEN, then PICKED, then PACKED, then DISPATCHED.
        _stage_rank(row.unit.stage),
        bin_service.bin_sort_key(row.storage_bin),
        # ``False < True``, so dated parcels come before the undated ones.
        ordered_at is None,
        ordered_at,
        row.channel,
        row.unit.ebay_order_id,
        row.unit.sku_code,
    )


def _stage_rank(stage: str) -> int:
    """``OPEN`` 0 … ``DISPATCHED`` 3 — an unknown stage sorts after every known one."""
    return DISPATCH_STAGES.index(stage) if stage in DISPATCH_STAGES else len(DISPATCH_STAGES)


def mark_picked(
    db: Session,
    unit_id: int,
    *,
    now: datetime | None = None,
    channel: str | None = None,
) -> PickedUnit:
    """Stamp one row as pulled. Idempotent: a second call keeps the first moment.

    Raises :class:`NotFoundError` for an unknown id — the pick list the operator is looking at
    was rebuilt in another tab, and silently succeeding would hide that. ``channel`` scopes the
    lookup to one provenance: a channel-scoped caller passes ``"EBAY"`` so a Vinted id is a 404
    there, while the unified queue leaves it open.

    Stock is never touched: this records that the operator pulled the units, nothing more.
    """
    unit = _unit_for_pick(db, unit_id, channel=channel)
    already = unit.picked_at is not None
    if not already:
        # Keep the stamp in a local: ``picked_at`` is nullable, ``updated_at`` is not, and the
        # two must carry the same moment. A row already packed or dispatched keeps its later
        # stamps, so re-stamping *Picked* can never put ``picked_at`` after them.
        stamped = now or utcnow()
        unit.picked_at = stamped
        unit.updated_at = stamped
        db.flush()
    return PickedUnit(row=PickRow(unit=unit, product=unit.product), already_picked=already)


def unpick(
    db: Session,
    unit_id: int,
    *,
    now: datetime | None = None,
    channel: str | None = None,
) -> UnpickedUnit:
    """Clear ``picked_at`` (and any later stamp) so a mis-tapped row returns to the pick list.

    Packing and dispatching imply picking, so a row put back on the list cannot still claim to
    be packed or sent: both later stamps are cleared with it. Idempotent the other way round —
    an already-open row keeps its state and says ``already_open=True``. The row is not deleted:
    nothing is, dispatch history is a stamp.
    """
    unit = _unit_for_pick(db, unit_id, channel=channel)
    already = (
        unit.picked_at is None and unit.packed_at is None and unit.dispatched_at is None
    )
    if not already:
        unit.picked_at = None
        unit.packed_at = None
        unit.dispatched_at = None
        unit.updated_at = now or utcnow()
        db.flush()
    return UnpickedUnit(row=PickRow(unit=unit, product=unit.product), already_open=already)


def mark_packed(
    db: Session,
    unit_id: int,
    *,
    now: datetime | None = None,
    channel: str | None = None,
) -> StagedUnit:
    """Stamp ``packed_at``: the parcel is boxed. Idempotent, and backfills ``picked_at``.

    Packing implies pulling, so a row packed straight from the to-do list has ``picked_at``
    stamped at the same moment — the stamps read ``picked_at <= packed_at`` afterwards.
    """
    unit = _unit_for_pick(db, unit_id, channel=channel)
    already = unit.packed_at is not None
    if not already:
        stamped = _at_least(now or utcnow(), unit.picked_at)
        unit.picked_at = unit.picked_at or stamped
        unit.packed_at = stamped
        unit.updated_at = stamped
        db.flush()
    return StagedUnit(
        row=PickRow(unit=unit, product=unit.product), stage=unit.stage, already=already
    )


def unpack(
    db: Session,
    unit_id: int,
    *,
    now: datetime | None = None,
    channel: str | None = None,
) -> StagedUnit:
    """Undo a pack: clear ``packed_at`` and, with it, a ``dispatched_at`` that implied it.

    ``picked_at`` is left alone, so the row falls back to *Picked* and can be packed again.
    Idempotent: a row with neither stamp says ``already=True``.
    """
    unit = _unit_for_pick(db, unit_id, channel=channel)
    already = unit.packed_at is None and unit.dispatched_at is None
    if not already:
        unit.packed_at = None
        unit.dispatched_at = None
        unit.updated_at = now or utcnow()
        db.flush()
    return StagedUnit(
        row=PickRow(unit=unit, product=unit.product), stage=unit.stage, already=already
    )


def mark_dispatched(
    db: Session,
    unit_id: int,
    *,
    now: datetime | None = None,
    channel: str | None = None,
) -> StagedUnit:
    """Stamp ``dispatched_at``: the parcel left. Idempotent, and backfills the earlier stamps.

    A row dispatched straight from the pick list gets ``picked_at`` and ``packed_at`` at the
    same moment, clamped after any stamp it already has — the operator did the work, the app
    just records the order it must have happened in.
    """
    unit = _unit_for_pick(db, unit_id, channel=channel)
    already = unit.dispatched_at is not None
    if not already:
        stamped = now or utcnow()
        for stamp in (unit.picked_at, unit.packed_at):
            stamped = _at_least(stamped, stamp)
        unit.picked_at = unit.picked_at or stamped
        unit.packed_at = unit.packed_at or stamped
        unit.dispatched_at = stamped
        unit.updated_at = stamped
        db.flush()
    return StagedUnit(
        row=PickRow(unit=unit, product=unit.product), stage=unit.stage, already=already
    )


def undispatch(
    db: Session,
    unit_id: int,
    *,
    now: datetime | None = None,
    channel: str | None = None,
) -> StagedUnit:
    """Undo a dispatch: clear ``dispatched_at`` only, leaving the pick and pack stamps.

    The row returns to *Packed* (or *Picked* if it was never packed). Idempotent: a row that is
    not dispatched says ``already=True``.
    """
    unit = _unit_for_pick(db, unit_id, channel=channel)
    already = unit.dispatched_at is None
    if not already:
        unit.dispatched_at = None
        unit.updated_at = now or utcnow()
        db.flush()
    return StagedUnit(
        row=PickRow(unit=unit, product=unit.product), stage=unit.stage, already=already
    )


def dispatch_packed(
    db: Session,
    *,
    channels: Iterable[str] = DISPATCH_CHANNELS,
    now: datetime | None = None,
) -> BulkDispatch:
    """Stamp ``dispatched_at`` on every *packed* parcel — the "Dispatch all packed" tap.

    Only a row whose stage is exactly ``PACKED`` moves. An already-dispatched row is counted as
    ``already`` (idempotent), and a row that is still ``OPEN`` or ``PICKED`` is counted as
    ``skipped`` and left exactly where it is: the bulk action never pretends somebody packed a
    parcel they did not. Nothing is sent to any marketplace and no label is invented — parcels
    with no ``label_purchased_at`` (and no Vinted mirror label) are dispatched anyway and reported
    in ``without_label``, because shipping on the shop's own postage is legitimate.
    """
    wanted_channels = tuple(dict.fromkeys(channels))
    if not wanted_channels:
        return BulkDispatch()
    stamped = now or utcnow()
    rows = list(
        db.scalars(select(DispatchUnit).where(DispatchUnit.channel.in_(wanted_channels)))
    )
    labelled = _vinted_labelled_orders(
        db, {unit.ebay_order_id for unit in rows if unit.channel == "VINTED"}
    )
    dispatched = already = skipped = without_label = 0
    for unit in rows:
        if unit.dispatched_at is not None:
            already += 1
            continue
        if unit.packed_at is None:
            skipped += 1
            continue
        moment = _at_least(stamped, unit.packed_at)
        unit.dispatched_at = moment
        unit.updated_at = moment
        dispatched += 1
        if unit.label_purchased_at is None and unit.ebay_order_id not in labelled:
            without_label += 1
    if dispatched:
        db.flush()
        logger.info(
            "Dispatch: %d packed parcel(s) dispatched (%d without a label)",
            dispatched,
            without_label,
        )
    return BulkDispatch(
        dispatched=dispatched,
        already=already,
        skipped=skipped,
        without_label=without_label,
        remaining=open_count(db, channels=wanted_channels),
    )


def _vinted_labelled_orders(db: Session, order_refs: set[str]) -> set[str]:
    """The Vinted orders among ``order_refs`` whose mirror already holds a label URL.

    A Vinted row never gets ``label_purchased_at`` (Dotb is not eBay); its label lives on the
    mirrored order, so that is what "has a label" means on that channel.
    """
    if not order_refs:
        return set()
    return {
        str(ref)
        for ref in db.scalars(
            select(VintedOrder.dotb_order_id).where(
                VintedOrder.dotb_order_id.in_(sorted(order_refs)),
                VintedOrder.shipping_label_url.is_not(None),
            )
        )
    }


def packed_count(db: Session, *, channels: Iterable[str] = DISPATCH_CHANNELS) -> int:
    """How many parcels are boxed and still waiting to leave (uncapped, one ``COUNT`` query)."""
    wanted_channels = tuple(dict.fromkeys(channels))
    if not wanted_channels:
        return 0
    total = db.scalar(
        select(func.count())
        .select_from(DispatchUnit)
        .where(DispatchUnit.channel.in_(wanted_channels), _stage_clause("PACKED"))
    )
    return int(total or 0)


def _unit_for_pick(db: Session, unit_id: int, *, channel: str | None) -> DispatchUnit:
    """One unit by id, optionally scoped to a channel; a mismatch reads as "no such unit"."""
    unit = db.get(DispatchUnit, unit_id)
    if unit is None or (channel is not None and unit.channel != channel):
        raise NotFoundError(
            f"Dispatch unit {unit_id} does not exist.", details={"unit_id": unit_id}
        )
    return unit


__all__ = [
    "EBAY_CHANNELS",
    "MAX_PICK_ROWS",
    "BulkDispatch",
    "PickList",
    "PickRow",
    "PickedUnit",
    "StagedUnit",
    "UnpickedUnit",
    "dispatch_packed",
    "mark_dispatched",
    "mark_packed",
    "mark_picked",
    "open_count",
    "open_picks",
    "packed_count",
    "record_units",
    "undispatch",
    "unpack",
    "unpick",
]



