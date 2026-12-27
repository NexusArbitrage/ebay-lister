"""Unified dispatch queue (Phase 2B) — one pick list across eBay and Vinted, **0 network calls**.

Call budget is the contract, and it is zero: not one route here touches eBay, Dotb or Xero.

* ``GET /dispatch`` reads the local ``dispatch_units`` rows (written by the eBay inventory sync
  and by the Vinted derivation) plus local-only fulfillment joins — the product's primary photo
  and the Vinted mirror's buyer/carrier/label fields. It never orders a label on either
  marketplace and never re-queries an order;
* ``POST /dispatch/vinted/refresh`` **re-derives** the Vinted rows from what the mirror already
  holds. It is a local read + local write — the Dotb sync remains the only route that calls
  Dotb (``POST /vinted/sync``);
* ``POST /dispatch/packed/dispatch`` is "Dispatch all packed": it stamps ``dispatched_at`` on
  every ``PACKED`` parcel and leaves the rest alone — the end of a packing session, one tap;
* ``POST /dispatch/{unit_id}/pick`` and ``/unpick`` stamp (or clear) the pick; ``/pack`` and
  ``/unpack`` the pack; ``/dispatch`` and ``/undispatch`` the hand-over. All six are idempotent,
  never touch stock, and never call anything. eBay's own ``FULFILLED`` status does **not**
  dispatch a parcel any more: the inventory sync stores it as ``label_purchased_at`` (a label
  exists), and only a human says the parcel left.

Boundary: this module imports **no** finances, Xero, invoicing or payout code, and the response
schemas carry no money field. Staff can use the queue without seeing a price, a fee or a payout.
The legacy ``/inventory/dispatch`` routes are gone: this queue is the only pick list.

Route order: ``/dispatch/vinted/refresh`` and ``/dispatch/packed/dispatch`` are declared before
the ``/{unit_id}`` routes so a literal path can never be parsed as a unit id.
"""

from __future__ import annotations

from typing import Annotated, Literal, cast

from fastapi import APIRouter, Query

from app.api.deps import DbSession
from app.models.dispatch import DISPATCH_CHANNELS
from app.schemas.dispatch import (
    DispatchBulkResponse,
    DispatchItemRead,
    DispatchListResponse,
    DispatchPickResponse,
    DispatchStage,
    DispatchStageResponse,
    DispatchUnlinkedRead,
    DispatchUnpickResponse,
    DispatchVintedRefreshResponse,
)
from app.services import dispatch_context, dispatch_service
from app.services.vinted import dispatch as vinted_dispatch

router = APIRouter(tags=["dispatch"])

ChannelQuery = Literal["EBAY", "VINTED"]
ChannelParam = Annotated[
    ChannelQuery | None, Query(description="Only this channel; blank means both (EBAY + VINTED)")
]
StageQuery = Literal["OPEN", "PICKED", "PACKED", "DISPATCHED", "ALL"]
StageParam = Annotated[
    StageQuery | None,
    Query(
        description=(
            "Only this stage; blank means every parcel that has not been dispatched yet "
            "(OPEN + PICKED + PACKED), ALL means the whole history"
        )
    ),
]
LimitParam = Annotated[
    int,
    Query(
        ge=1,
        le=dispatch_service.MAX_PICK_ROWS,
        description="Most rows to return (applied after the shelf-walk sort)",
    ),
]


def _channels(channel: ChannelQuery | None) -> tuple[str, ...]:
    """The channels a read asks for: one when filtered, otherwise both."""
    return (channel,) if channel else DISPATCH_CHANNELS


def _item(row: dispatch_service.PickRow, context: dispatch_context.RowContext) -> DispatchItemRead:
    """One service pick plus its fulfillment context, as the JSON row the queue renders."""
    unit = row.unit
    return DispatchItemRead(
        unit_id=unit.id,
        channel=row.channel,  # type: ignore[arg-type]
        product_id=unit.product_id,
        sku_code=unit.sku_code,
        title=row.title,
        storage_bin=row.storage_bin,
        order_ref=row.order_ref,
        marketplace_id=unit.marketplace_id,
        to_pick=row.to_pick,
        available=row.available,
        ordered_at=unit.ordered_at,
        picked_at=unit.picked_at,
        packed_at=unit.packed_at,
        dispatched_at=unit.dispatched_at,
        label_purchased_at=context.label_purchased_at,
        stage=cast(DispatchStage, unit.stage),
        thumbnail_url=context.thumbnail_url,
        buyer_name=context.buyer_name,
        buyer_postcode=context.buyer_postcode,
        account_login=context.account_login,
        shipping_deadline_date=context.shipping_deadline_date,
        carrier_name=context.carrier_name,
        tracking_code=context.tracking_code,
        shipping_label_url=context.shipping_label_url,
        label_ready=context.label_ready,
    )


def _unlinked(line: vinted_dispatch.UnlinkedLine) -> DispatchUnlinkedRead:
    """One unlinked Vinted line as the warning panel renders it."""
    return DispatchUnlinkedRead(
        order_ref=line.order_ref,
        title=line.title,
        sku_code=line.sku_code,
        buyer_name=line.buyer_name,
        shipping_deadline_date=line.shipping_deadline_date,
        carrier_name=line.carrier_name,
        shipping_label_url=line.shipping_label_url,
        thumbnail_url=line.thumbnail_url,
    )


def _remaining(db: DbSession) -> int:
    """Open rows left across every channel — what the picker still has to do."""
    return dispatch_service.open_count(db, channels=DISPATCH_CHANNELS)


@router.get(
    "/dispatch",
    response_model=DispatchListResponse,
    summary="Unified pick list: eBay + Vinted (0 network calls)",
)
def list_dispatch(
    db: DbSession,
    channel: ChannelParam = None,
    stage: StageParam = None,
    limit: LimitParam = dispatch_service.MAX_PICK_ROWS,
) -> DispatchListResponse:
    """The warehouse's work list across every channel, in shelf-walk order.

    Built entirely from local rows plus local joins, so opening the tab costs nothing. ``limit``
    caps the shelf walk after sorting (``truncated`` says it did) and ``open_total`` still
    reports the full amount of *unpicked* work. ``stage`` is the tab filter: left blank the list
    is every parcel that has not been dispatched yet, so ticking a pick keeps the row on screen
    with its next action. With the channel blank or ``VINTED``, the pickable Vinted items that
    have no catalogue link are listed too: they cannot become a pick row, but the warehouse must
    not miss them.
    """
    picks = dispatch_service.open_picks(
        db,
        channels=_channels(channel),
        stage=stage,
        limit=limit,
    )
    contexts = dispatch_context.load(db, picks.rows)
    unlinked = (
        vinted_dispatch.unlinked_lines(db)
        if channel in (None, "VINTED")
        else vinted_dispatch.UnlinkedView()
    )
    items = [
        _item(row, contexts.get(int(row.unit.id), dispatch_context.EMPTY_CONTEXT))
        for row in picks.rows
    ]
    return DispatchListResponse(
        items=items,
        total=picks.total,
        open_total=picks.open_total,
        units=picks.units,
        orders=picks.orders,
        short=picks.short_rows,
        picked=picks.picked_rows,
        packed=dispatch_service.packed_count(db, channels=_channels(channel)),
        labels_pending=sum(1 for item in items if not item.label_ready),
        by_channel=picks.by_channel,
        truncated=picks.truncated,
        unlinked_vinted_count=unlinked.count,
        unlinked_vinted_items=[_unlinked(line) for line in unlinked.items],
    )


@router.post(
    "/dispatch/vinted/refresh",
    response_model=DispatchVintedRefreshResponse,
    summary="Re-derive the Vinted pick rows from the local mirror (0 Dotb calls)",
)
def refresh_vinted_dispatch(db: DbSession) -> DispatchVintedRefreshResponse:
    """Rebuild the Vinted pick rows from the mirror — a local re-derive, **not** a sync.

    Whatever the last ``POST /vinted/sync`` mirrored is already on disk, so this reads that and
    writes only ``dispatch_units``: a new pickable ``(order, SKU)`` appears, an unpicked row
    refreshes, a picked row is left alone. Nothing is sent to Dotb or Vinted (the mirror sync
    stays the only route that calls Dotb); the response reports what was written plus the
    unlinked Vinted items.
    """
    outcome = vinted_dispatch.record_vinted_units(db)
    db.commit()
    return DispatchVintedRefreshResponse(
        written=outcome.written,
        open_total=_remaining(db),
        unlinked_vinted_count=outcome.unlinked_count,
        unlinked_vinted_items=[_unlinked(line) for line in outcome.unlinked_items],
    )


@router.post(
    "/dispatch/packed/dispatch",
    response_model=DispatchBulkResponse,
    summary='Dispatch every packed parcel in one tap (0 network calls, idempotent)',
)
def dispatch_packed_units(
    db: DbSession, channel: ChannelParam = None
) -> DispatchBulkResponse:
    """Stamp ``dispatched_at`` on every ``PACKED`` parcel — the end of a packing session.

    Only rows whose stage is exactly ``PACKED`` move: an unpacked parcel is counted in
    ``skipped`` and left where it is, and a parcel that had already left is counted in
    ``already`` (so a double tap is free). Nothing is sent anywhere and no label is bought —
    parcels with no label on record are dispatched anyway and reported in ``without_label``,
    because posting them with the shop's own postage is legitimate.
    """
    outcome = dispatch_service.dispatch_packed(db, channels=_channels(channel))
    db.commit()
    return DispatchBulkResponse(
        dispatched=outcome.dispatched,
        already=outcome.already,
        skipped=outcome.skipped,
        without_label=outcome.without_label,
        remaining=outcome.remaining,
    )


@router.post(
    "/dispatch/{unit_id}/pick",
    response_model=DispatchPickResponse,
    summary="Mark one pick as pulled (0 network calls, idempotent)",
    responses={404: {"description": "No such dispatch unit"}},
)
def pick_dispatch_unit(unit_id: int, db: DbSession) -> DispatchPickResponse:
    """Stamp ``picked_at`` on a row from either channel and report what is left.

    Idempotent by design — marking twice keeps the first moment and says ``already_picked`` —
    and it never touches stock: the quantity moves only through the marketplace feeds.
    """
    picked = dispatch_service.mark_picked(db, unit_id)
    db.commit()
    context = dispatch_context.load(db, [picked.row]).get(
        int(unit_id), dispatch_context.EMPTY_CONTEXT
    )
    return DispatchPickResponse(
        item=_item(picked.row, context),
        already_picked=picked.already_picked,
        remaining=_remaining(db),
    )


@router.post(
    "/dispatch/{unit_id}/unpick",
    response_model=DispatchUnpickResponse,
    summary="Undo a pick — return the row to the list (0 network calls, idempotent)",
    responses={404: {"description": "No such dispatch unit"}},
)
def unpick_dispatch_unit(unit_id: int, db: DbSession) -> DispatchUnpickResponse:
    """Clear ``picked_at`` so a mis-tapped row is back on the list.

    Packing and dispatching imply picking, so a row put back on the list loses those stamps too
    — it cannot claim to be boxed and still be in the to-do list. The row is never deleted
    (``picked_at`` is a stamp); calling it on an already-open row is a no-op that says
    ``already_open``.
    """
    unpicked = dispatch_service.unpick(db, unit_id)
    db.commit()
    context = dispatch_context.load(db, [unpicked.row]).get(
        int(unit_id), dispatch_context.EMPTY_CONTEXT
    )
    return DispatchUnpickResponse(
        item=_item(unpicked.row, context),
        already_open=unpicked.already_open,
        remaining=_remaining(db),
    )


def _staged(
    db: DbSession, unit_id: int, staged: dispatch_service.StagedUnit
) -> DispatchStageResponse:
    """Commit one stage transition and render it as the JSON every stage route returns."""
    db.commit()
    context = dispatch_context.load(db, [staged.row]).get(
        int(unit_id), dispatch_context.EMPTY_CONTEXT
    )
    return DispatchStageResponse(
        item=_item(staged.row, context),
        already=staged.already,
        stage=cast(DispatchStage, staged.stage),
        remaining=_remaining(db),
    )


@router.post(
    "/dispatch/{unit_id}/pack",
    response_model=DispatchStageResponse,
    summary="Mark one parcel as packed (0 network calls, idempotent)",
    responses={404: {"description": "No such dispatch unit"}},
)
def pack_dispatch_unit(unit_id: int, db: DbSession) -> DispatchStageResponse:
    """Stamp ``packed_at`` — the parcel is boxed and the row stays on screen.

    Packing a row straight from *To pick* backfills ``picked_at`` at the same moment, so the
    stamps always read ``picked_at <= packed_at``. Nothing is sent, nothing is charged.
    """
    return _staged(db, unit_id, dispatch_service.mark_packed(db, unit_id))


@router.post(
    "/dispatch/{unit_id}/unpack",
    response_model=DispatchStageResponse,
    summary="Undo a pack — back to Picked (0 network calls, idempotent)",
    responses={404: {"description": "No such dispatch unit"}},
)
def unpack_dispatch_unit(unit_id: int, db: DbSession) -> DispatchStageResponse:
    """Clear ``packed_at`` (and a ``dispatched_at`` that implied it), keeping ``picked_at``."""
    return _staged(db, unit_id, dispatch_service.unpack(db, unit_id))


@router.post(
    "/dispatch/{unit_id}/dispatch",
    response_model=DispatchStageResponse,
    summary="Mark one parcel as dispatched (0 network calls, idempotent)",
    responses={404: {"description": "No such dispatch unit"}},
)
def dispatch_dispatch_unit(unit_id: int, db: DbSession) -> DispatchStageResponse:
    """Stamp ``dispatched_at`` — the parcel left. Backfills the earlier stamps if still empty.

    This is the only thing that ever stamps it: eBay's ``FULFILLED`` buys the label
    (``label_purchased_at``) but does not say the parcel was handed over, so a parcel whose label
    is ready is still on the list until somebody taps here.
    """
    return _staged(db, unit_id, dispatch_service.mark_dispatched(db, unit_id))


@router.post(
    "/dispatch/{unit_id}/undispatch",
    response_model=DispatchStageResponse,
    summary="Undo a dispatch — back to Packed (0 network calls, idempotent)",
    responses={404: {"description": "No such dispatch unit"}},
)
def undispatch_dispatch_unit(unit_id: int, db: DbSession) -> DispatchStageResponse:
    """Clear ``dispatched_at`` only; the pick and pack stamps stay as they were."""
    return _staged(db, unit_id, dispatch_service.undispatch(db, unit_id))


__all__ = ["router"]
