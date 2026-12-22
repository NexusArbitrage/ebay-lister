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


class DispatchItemRead(BaseModel):
    """One pick row: what to pull, where the shelf is, and the parcel's fulfillment basics.

    ``available`` is the product's *current* quantity joined at read time (never stored on the
    row), so the queue and the stock table cannot disagree. ``order_ref`` is the channel's own
    order id — an eBay order id or a Dotb order uuid. The fulfillment fields are a read-only
    local join: an eBay row has no local orders mirror, so they are ``None`` there.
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
    # --- fulfillment (read-only local join, never money) ------------------ #
    #: The product's primary photo, else the Vinted item's own thumbnail.
    thumbnail_url: str | None = None
    buyer_name: str | None = None
    account_login: str | None = None
    shipping_deadline_date: UtcDatetime | None = None
    carrier_name: str | None = None
    tracking_code: str | None = None
    #: A label that already exists on the mirror. Reading it never orders one.
    shipping_label_url: str | None = None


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

    ``total`` is the rows returned; ``open_total`` is every open row on the requested channels
    regardless of ``limit`` (the number a "still to pull" badge shows). ``units``/``orders``/
    ``short``/``picked`` describe the returned rows; ``units``/``orders``/``short`` count open
    work only, while ``by_channel`` counts every returned row. ``truncated`` is ``True`` when
    the limit dropped rows.
    """

    items: list[DispatchItemRead] = Field(default_factory=list)
    #: Rows returned (one per order and SKU).
    total: int = 0
    #: Every open row on the requested channels, capped by nothing.
    open_total: int = 0
    #: Physical units to pull across the open rows returned.
    units: int = 0
    #: Distinct parcels across the open rows returned.
    orders: int = 0
    #: Open rows the shelf cannot cover (``available < to_pick``).
    short: int = 0
    #: Returned rows already stamped ``picked_at`` (only with ``include_picked=true``).
    picked: int = 0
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


class DispatchVintedRefreshResponse(BaseModel):
    """``POST /api/v1/dispatch/vinted/refresh`` — a local re-derive, **0 Dotb calls**."""

    #: Rows created or brought up to date by this pass.
    written: int = 0
    #: Open rows left across every channel after the refresh.
    open_total: int = 0
    unlinked_vinted_count: int = 0
    unlinked_vinted_items: list[DispatchUnlinkedRead] = Field(default_factory=list)


__all__ = [
    "DispatchChannel",
    "DispatchItemRead",
    "DispatchListResponse",
    "DispatchPickResponse",
    "DispatchUnlinkedRead",
    "DispatchUnpickResponse",
    "DispatchVintedRefreshResponse",
]
