"""Unified dispatch queue schemas (Phase 2B) — the warehouse surface, and **nothing financial**.

``/api/v1/dispatch`` is one pick list across eBay and Vinted. Every field here is either an
identity (which parcel, which SKU, which channel), a physical quantity (``to_pick`` /
``available``), a timestamp, or a fulfillment detail (buyer name, carrier, tracking, label
link, thumbnail). **No money field exists on purpose** — not a price, not a fee, not a payout —
so a staff screen can render the queue without ever reaching a finances module.

``DispatchUnlinkedRead`` is the warning line for a pickable Vinted item whose SKU resolves to no
catalogue product: it cannot become a pick row (there is no shelf position), but it must not be
missed either, so it is listed beside the queue with a count.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import UtcDatetime

#: The two sales channels a pick row can come from.
DispatchChannel = Literal["EBAY", "VINTED"]

#: The four stages a parcel moves through. Derived from the stamps — never a stored column.
DispatchStage = Literal["OPEN", "PICKED", "PACKED", "DISPATCHED"]


class DispatchItemRead(BaseModel):
    """One pick row: what to pull, where the shelf is, and the parcel's fulfillment basics.

    ``available`` is the product's *current* quantity joined at read time (never stored on the
    row), so the queue and the stock table cannot disagree. ``order_ref`` is the channel's own
    order id — an eBay order id or a Dotb order uuid. The fulfillment fields are a read-only
    local join: on eBay they come from the shipment the orders feed reported when it marked the
    order ``FULFILLED`` (``label_purchased_at``, ``carrier_name``, ``tracking_code``) plus the
    ``shipTo`` the same payload carried (``buyer_name`` / ``buyer_postcode``); on Vinted they
    come from the mirrored order. ``label_ready`` is the union of the two: a bought label (or a
    Vinted mirror label) means the parcel can go out today.
    """

    unit_id: int
    channel: DispatchChannel
    product_id: int
    sku_code: str
    title: str | None = None
    storage_bin: str | None = None
    #: The channel's own order id (eBay order id, Dotb order uuid).
    order_ref: str
    marketplace_id: str
    #: Units of this SKU to pull for this order (duplicate lines are already summed).
    to_pick: int
    #: Units still on the shelf — ``available < to_pick`` is a short pick.
    available: int = 0
    ordered_at: UtcDatetime | None = None
    picked_at: UtcDatetime | None = None
    #: Stamped when the parcel is boxed (migration 0023); ``None`` until then.
    packed_at: UtcDatetime | None = None
    #: Stamped when the parcel left — only ever by the operator (migration 0025).
    dispatched_at: UtcDatetime | None = None
    #: Set when eBay reported the order ``FULFILLED``: a label exists. Orthogonal to ``stage``.
    label_purchased_at: UtcDatetime | None = None
    #: Where the row is right now, derived from the three stamps.
    stage: DispatchStage = "OPEN"
    # --- fulfillment (read-only local join, never money) ------------------ #
    #: The product's primary photo, else the Vinted item's own thumbnail.
    thumbnail_url: str | None = None
    buyer_name: str | None = None
    #: The buyer's postcode from the feed's ``shipTo`` — what the printed sheet matches on.
    buyer_postcode: str | None = None
    account_login: str | None = None
    shipping_deadline_date: UtcDatetime | None = None
    carrier_name: str | None = None
    tracking_code: str | None = None
    #: A label that already exists on the mirror. Reading it never orders one.
    shipping_label_url: str | None = None
    #: ``True`` when a label is on record: an eBay ``FULFILLED`` stamp or a Vinted mirror label.
    label_ready: bool = False


class DispatchUnlinkedRead(BaseModel):
    """A pickable Vinted item that cannot become a pick row: no linked catalogue product.

    Non-financial by construction — enough to find and ship the parcel, never what it was worth.
    """

    order_ref: str
    title: str | None = None
    sku_code: str | None = None
    buyer_name: str | None = None
    shipping_deadline_date: UtcDatetime | None = None
    carrier_name: str | None = None
    shipping_label_url: str | None = None
    thumbnail_url: str | None = None


class DispatchListResponse(BaseModel):
    """``GET /api/v1/dispatch`` — the queue, its header numbers and the unlinked Vinted lanes.

    ``total`` is the rows returned; ``open_total`` is every *unpicked* row on the requested
    channels regardless of ``limit`` or the stage filter (the number a "still to pull" badge
    shows). ``units``/``orders``/``short`` count unpicked work only, ``picked`` counts the
    returned rows past ``OPEN`` and ``by_channel`` counts every returned row. ``truncated`` is
    ``True`` when the limit dropped rows.

    ``packed`` is the one uncapped, list-independent count of boxed parcels still on the
    channels: it is what gates the "Dispatch all packed" button. ``labels_pending`` counts the
    rows *in this response* with no label on record, so it always agrees with the per-row chips
    and with what the printed sheet says.
    """

    items: list[DispatchItemRead] = Field(default_factory=list)
    #: Rows returned (one per order and SKU).
    total: int = 0
    #: Every unpicked row on the requested channels, capped by nothing.
    open_total: int = 0
    #: Physical units to pull across the unpicked rows returned.
    units: int = 0
    #: Distinct parcels across the unpicked rows returned.
    orders: int = 0
    #: Unpicked rows the shelf cannot cover (``available < to_pick``).
    short: int = 0
    #: Returned rows already stamped ``picked_at`` (the PICKED / PACKED / DISPATCHED stages).
    picked: int = 0
    #: Boxed parcels waiting to leave on the requested channels (uncapped, every channel read).
    packed: int = 0
    #: Rows returned with no label on record (``label_ready`` ``False``).
    labels_pending: int = 0
    #: Returned rows per channel (``{"EBAY": n, "VINTED": m}``).
    by_channel: dict[str, int] = Field(default_factory=dict)
    #: ``True`` when ``limit`` dropped rows from this response.
    truncated: bool = False
    #: Pickable Vinted items with no catalogue link (always the exact count).
    unlinked_vinted_count: int = 0
    #: The unlinked items, capped at :data:`MAX_UNLINKED_ITEMS` for the panel.
    unlinked_vinted_items: list[DispatchUnlinkedRead] = Field(default_factory=list)


class DispatchPickResponse(BaseModel):
    """``POST /api/v1/dispatch/{unit_id}/pick`` — idempotent, so ``already_picked`` is normal."""

    item: DispatchItemRead
    already_picked: bool = False
    #: Open rows left across every channel after this call.
    remaining: int = 0


class DispatchUnpickResponse(BaseModel):
    """``POST /api/v1/dispatch/{unit_id}/unpick`` — the deliberate undo of a mis-tap."""

    item: DispatchItemRead
    already_open: bool = False
    #: Open rows left across every channel after this call.
    remaining: int = 0


class DispatchStageResponse(BaseModel):
    """``POST /api/v1/dispatch/{unit_id}/{pack,unpack,dispatch,undispatch}`` — all idempotent.

    One shape for the four stage routes: the row as it now stands (``item.stage`` says which
    stage), whether this call was a no-op (``already`` — a double tap, or an undo of something
    that was never done) and how much unpicked work is left across every channel. No money
    field, like everything else here: these routes only ever stamp timestamps.
    """

    item: DispatchItemRead
    #: ``True`` when the stage was already where this call wanted it and nothing was written.
    already: bool = False
    #: The row's stage after this call.
    stage: DispatchStage = "OPEN"
    #: Unpicked (``OPEN``) rows left across every channel after this call.
    remaining: int = 0


class DispatchBulkResponse(BaseModel):
    """``POST /api/v1/dispatch/packed/dispatch`` — "Dispatch all packed" in one tap.

    Only rows whose stage was ``PACKED`` move. ``already`` counts the rows that had left before
    this call (idempotent), ``skipped`` the rows that were not packed and were left alone, and
    ``without_label`` the parcels that went out with no label on record — a warning, never a
    block. No money field, like everything else here.
    """

    #: Parcels this call stamped ``dispatched_at`` on.
    dispatched: int = 0
    #: Parcels that were already dispatched before this call.
    already: int = 0
    #: Rows left alone because they were not packed yet (OPEN or PICKED).
    skipped: int = 0
    #: Newly dispatched parcels with no label on record (no eBay ``FULFILLED``, no Vinted label).
    without_label: int = 0
    #: Unpicked (``OPEN``) rows left across the requested channels after this call.
    remaining: int = 0


class DispatchVintedRefreshResponse(BaseModel):
    """``POST /api/v1/dispatch/vinted/refresh`` — a local re-derive, **0 Dotb calls**."""

    #: Rows created or brought up to date by this pass.
    written: int = 0
    #: Open rows left across every channel after the refresh.
    open_total: int = 0
    unlinked_vinted_count: int = 0
    unlinked_vinted_items: list[DispatchUnlinkedRead] = Field(default_factory=list)


__all__ = [
    "DispatchBulkResponse",
    "DispatchChannel",
    "DispatchItemRead",
    "DispatchListResponse",
    "DispatchPickResponse",
    "DispatchStage",
    "DispatchStageResponse",
    "DispatchUnlinkedRead",
    "DispatchUnpickResponse",
    "DispatchVintedRefreshResponse",
]
