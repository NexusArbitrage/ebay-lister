"""Inventory endpoints — the live-listing management tab.

Two halves, and the split is what keeps the eBay bill small:

* **Reads** (``GET /inventory``, ``GET /inventory/{id}``) are entirely local — 0 eBay calls, so
  the page can be searched, filtered and re-opened as often as the operator likes.
* **Writes** are explicit and counted. A ``PATCH`` spends one call when only the price and/or
  quantity changed (``bulkUpdatePriceQuantity``) and two when listing copy changed (inventory
  item + offer). Ending a listing is one ``withdraw`` call; reopening one is **0** calls — the
  withdrawn offer is still on eBay, so the reopen is a local ``ENDED → DRAFT`` that the publish
  run turns back into a new listing. Sync is the only route that walks a feed, and its response
  reports exactly how many calls it spent.

Route order matters: ``/inventory/sync`` is declared before ``/inventory/{product_id}`` so the
literal path is never parsed as a product id. The dispatch routes (the pick list, 0 eBay calls)
and the stale-stock refresh routes (``/inventory/refresh``, ``/inventory/refresh/estimate``) sit
in the same block for exactly that reason: ``/inventory/refresh`` must never be parsed as
``product_id="refresh"``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query
from sqlalchemy import func, select

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.core.exceptions import ConflictError, ExternalServiceError, NotFoundError
from app.db.enums import SyncChangeResolution, SyncScope
from app.models.ebay import InventorySyncRun, ListingSyncChange
from app.models.photo import Photo
from app.schemas.inventory import (
    DispatchPickList,
    DispatchPickRead,
    DispatchPickResponse,
    InventoryAdResponse,
    InventoryDetail,
    InventoryEditResponse,
    InventoryEndResponse,
    InventoryItemRead,
    InventoryPage,
    InventoryRefreshEstimate,
    InventoryRefreshEstimateItem,
    InventoryRefreshRequest,
    InventoryRefreshResponse,
    InventoryRefreshRow,
    InventoryReopenRequest,
    InventoryReopenResponse,
    InventorySyncResponse,
    InventoryUpdate,
    SyncChangeResolveResponse,
)
from app.schemas.photo import PhotoRead
from app.schemas.sync import (
    InventorySyncEstimate,
    InventorySyncEstimateItem,
    InventorySyncRequest,
    SyncChangeList,
    SyncChangeRead,
    SyncChangeResolveRequest,
    SyncRunDetail,
    SyncRunPage,
    SyncRunRead,
    SyncSkipRead,
)
from app.services import (
    dispatch_service,
    inventory_refresh,
    inventory_service,
    listing_service,
    sync_changes,
)
from app.services.ebay import marketing
from app.services.inventory_sync import SyncOutcome, SyncPlan, plan_sync, sync_inventory

router = APIRouter(tags=["inventory"])

SearchQuery = Annotated[
    str | None, Query(description="Search SKU, title, brand, MPN, bin, category or offer id")
]
BinQuery = Annotated[
    str | None, Query(description="Exact storage bin (trimmed, case-insensitive)")
]
HasBinQuery = Annotated[bool | None, Query(description="true=has a bin, false=unassigned")]
StaleDaysQuery = Annotated[
    int | None,
    Query(ge=1, le=3650, description="Only LIVE listings at least this many days stale"),
]
HasDriftQuery = Annotated[
    bool | None, Query(description="true=Seller Hub content drift only, false=in step")
]
StateFilter = Literal["ALL", "LIVE", "OUT_OF_STOCK", "ENDED", "SOLD", "NOT_LISTED"]
StateQuery = Annotated[StateFilter | None, Query(description="Derived listing state")]
SortQuery = Annotated[str, Query(description=" | ".join(inventory_service.SORT_KEYS))]
PageQuery = Annotated[int, Query(ge=1)]
PageSizeQuery = Annotated[int, Query(ge=1, le=inventory_service.MAX_PAGE_SIZE)]


# --------------------------------------------------------------------------- #
# Response builders
# --------------------------------------------------------------------------- #
def _primary_photo_id(photos: list[Photo]) -> int | None:
    for photo in photos:
        if photo.is_primary:
            return photo.id
    return photos[0].id if photos else None


def _detail(db: DbSession, product_id: int, settings: Any) -> InventoryDetail:
    """One row plus its listing photos, its margin and its ad state, in three reads."""
    row = inventory_service.get_inventory_row(
        db, product_id, marketplace_id=settings.ebay_marketplace_id
    )
    margin = inventory_service.margin_breakdowns(db, [row])[0]
    ad = inventory_service.ad_reads(db, [row])[0]
    detail = listing_service.get_product_detail(db, product_id)
    item = InventoryItemRead.from_row(
        row,
        margin=margin,
        ad=ad,
        photo_count=detail.active_photo_count,
        primary_photo_id=_primary_photo_id(detail.photos),
    )
    return InventoryDetail(
        **item.model_dump(),
        photos=[PhotoRead.from_photo(photo) for photo in detail.photos],
    )


def _sync_response(outcome: SyncOutcome) -> InventorySyncResponse:
    return InventorySyncResponse(
        marketplace_id=outcome.marketplace_id,
        run_id=outcome.run_id,
        scope=outcome.scope,
        inventory_items=outcome.inventory_items,
        offers_seen=outcome.offers_seen,
        orders_seen=outcome.orders_seen,
        products_scanned=outcome.products_scanned,
        products_updated=outcome.products_updated,
        listings_updated=outcome.listings_updated,
        sold_skus=outcome.sold_skus,
        dispatch_units=outcome.dispatch_units,
        ebay_calls=outcome.ebay_calls,
        skipped=[
            SyncSkipRead(
                product_id=skip.product_id,
                sku_code=skip.sku_code,
                code=skip.code,
                message=skip.message,
            )
            for skip in outcome.skipped
        ],
        conflicts=outcome.conflicts,
        drift_detected=outcome.drift_detected,
        missing_listings=outcome.missing_listings,
        changes_recorded=outcome.changes_recorded,
        started_at=outcome.started_at,
        finished_at=outcome.finished_at,
        orders_error=outcome.orders_error,
        errors=list(outcome.errors),
    )


def _sync_estimate(plan: SyncPlan) -> InventorySyncEstimate:
    """The 0-call sync estimate as the JSON the dialog previews."""
    return InventorySyncEstimate(
        marketplace_id=plan.marketplace_id,
        scope=SyncScope(plan.scope),
        include_untracked=plan.include_untracked,
        include_orders=plan.include_orders,
        items=[
            InventorySyncEstimateItem(
                product_id=item.product_id,
                sku_code=item.sku_code,
                title=item.title,
                eligible=item.eligible,
                code=item.code,
                message=item.message,
                calls=item.calls,
            )
            for item in plan.items
        ],
        eligible=plan.eligible,
        skipped=plan.skipped,
        inventory_calls=plan.inventory_calls,
        offer_lookups=plan.offer_lookups,
        orders_calls=plan.orders_calls,
        ebay_calls=plan.ebay_calls,
    )


def _pick(row: dispatch_service.PickRow) -> DispatchPickRead:
    """One service pick as the JSON row the pick list renders."""
    unit = row.unit
    return DispatchPickRead(
        unit_id=unit.id,
        product_id=unit.product_id,
        sku_code=unit.sku_code,
        title=row.title,
        storage_bin=row.storage_bin,
        ebay_order_id=unit.ebay_order_id,
        marketplace_id=unit.marketplace_id,
        to_pick=row.to_pick,
        available=row.available,
        ordered_at=unit.ordered_at,
        picked_at=unit.picked_at,
    )


def _pick_list(picks: dispatch_service.PickList) -> DispatchPickList:
    return DispatchPickList(
        items=[_pick(row) for row in picks.rows],
        total=picks.total,
        units=picks.units,
        orders=picks.orders,
        short=picks.short_rows,
    )


def _refresh_estimate(plan: inventory_refresh.RefreshPlan) -> InventoryRefreshEstimate:
    """The dry-run plan as the JSON the dialog previews (0 calls, one row per candidate)."""
    return InventoryRefreshEstimate(
        marketplace_id=plan.marketplace_id,
        stale_days=plan.stale_days,
        markdown_pct=plan.markdown_pct,
        min_margin_pct=plan.min_margin_pct,
        items=[
            InventoryRefreshEstimateItem(
                product_id=item.product_id,
                sku_code=item.sku_code,
                title=item.title,
                eligible=item.eligible,
                code=item.code,
                message=item.message,
                stale_days=item.stale_days,
                current_price_cents=item.current_price_cents,
                price_cents=item.price_cents,
                floor_price_cents=item.floor_price_cents,
                below_floor=item.below_floor,
                needs_withdraw=item.needs_withdraw,
                needs_update=item.needs_update,
                calls=item.calls,
                warnings=list(item.warnings),
            )
            for item in plan.items
        ],
        eligible=plan.eligible,
        skipped=plan.skipped,
        overflow=plan.overflow,
        withdraw_calls=plan.withdraw_calls,
        update_calls=plan.update_calls,
        publish_calls=plan.publish_calls,
        ad_calls=plan.ad_calls,
        ebay_calls=plan.ebay_calls,
        chunk_size=plan.chunk_size,
        ad_reason=plan.ad_reason,
    )


def _refresh_response(outcome: inventory_refresh.RefreshOutcome) -> InventoryRefreshResponse:
    return InventoryRefreshResponse(
        marketplace_id=outcome.marketplace_id,
        markdown_pct=outcome.markdown_pct,
        min_margin_pct=outcome.min_margin_pct,
        stale_days=outcome.stale_days,
        rows=[
            InventoryRefreshRow(
                product_id=row.product_id,
                sku_code=row.sku_code,
                title=row.title,
                outcome=row.outcome,
                code=row.code,
                message=row.message,
                stale_days=row.stale_days,
                current_price_cents=row.current_price_cents,
                price_cents=row.price_cents,
                floor_price_cents=row.floor_price_cents,
                below_floor=row.below_floor,
                previous_listing_id=row.previous_listing_id,
                listing_id=row.listing_id,
                refreshed_at=row.refreshed_at,
                refresh_count=row.refresh_count,
                warnings=list(row.warnings),
            )
            for row in outcome.rows
        ],
        refreshed=outcome.refreshed,
        skipped=outcome.skipped,
        failed=outcome.failed,
        ebay_calls=outcome.ebay_calls,
        started_at=outcome.started_at,
        finished_at=outcome.finished_at,
        ad_summary=outcome.ad_summary,
    )


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
@router.get(
    "/inventory",
    response_model=InventoryPage,
    summary="List inventory with derived eBay states (0 eBay calls)",
    responses={422: {"description": "Unknown sort option"}},
)
def list_inventory(
    db: DbSession,
    settings: SettingsDep,
    q: SearchQuery = None,
    state: StateQuery = None,
    storage_bin: BinQuery = None,
    has_bin: HasBinQuery = None,
    stale_days: StaleDaysQuery = None,
    has_drift: HasDriftQuery = None,
    sort: SortQuery = inventory_service.DEFAULT_SORT,
    page: PageQuery = 1,
    page_size: PageSizeQuery = inventory_service.DEFAULT_PAGE_SIZE,
) -> InventoryPage:
    """Searchable, filterable stock table plus the KPI counts (which ignore the filters)."""
    page_rows = inventory_service.list_inventory(
        db,
        q=q,
        state=state,
        storage_bin=storage_bin,
        has_bin=has_bin,
        stale_days=stale_days,
        has_drift=has_drift,
        sort=sort,
        page=page,
        page_size=page_size,
        marketplace_id=settings.ebay_marketplace_id,
    )

    summaries = listing_service.summarise(db, [row.product for row in page_rows.rows])
    ads = inventory_service.ad_reads(db, page_rows.rows)
    items = [
        InventoryItemRead.from_row(
            row,
            margin=margin,
            ad=ad,
            photo_count=summary.active_photo_count,
            primary_photo_id=summary.primary_photo_id,
        )
        for row, margin, ad, summary in zip(
            page_rows.rows, page_rows.margins, ads, summaries, strict=True
        )
    ]
    return InventoryPage(
        items=items,
        total=page_rows.total,
        page=page,
        page_size=page_size,
        counts=page_rows.counts,
    )


@router.post(
    "/inventory/sync/estimate",
    response_model=InventorySyncEstimate,
    summary="Price a sync before running it (0 eBay calls)",
    responses={
        404: {"description": "No such product"},
        422: {"description": "No targets, ambiguous target or more than 25 selected ids"},
    },
)
def estimate_sync(
    db: DbSession,
    settings: SettingsDep,
    payload: InventorySyncRequest | None = None,
) -> InventorySyncEstimate:
    """What a sync would touch and cost, from local rows only — no call is spent."""
    body = payload or InventorySyncRequest()
    plan = plan_sync(
        db,
        product_ids=body.product_ids,
        include_untracked=body.include_untracked,
        include_orders=body.include_orders,
        settings=settings,
    )
    return _sync_estimate(plan)


@router.get(
    "/inventory/sync/runs",
    response_model=SyncRunPage,
    summary="Recent inventory sync runs (0 eBay calls)",
)
def list_sync_runs(
    db: DbSession,
    page: PageQuery = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> SyncRunPage:
    """Newest-first audit trail of sync runs (the change ledger is per run and per product)."""
    total = int(db.scalar(select(func.count()).select_from(InventorySyncRun)) or 0)
    rows = list(
        db.scalars(
            select(InventorySyncRun)
            .order_by(InventorySyncRun.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    )
    return SyncRunPage(
        items=[SyncRunRead.from_run(run) for run in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/inventory/sync/runs/{run_id}",
    response_model=SyncRunDetail,
    summary="One sync run plus the changes it wrote (0 eBay calls)",
    responses={404: {"description": "No such sync run"}},
)
def get_sync_run(run_id: int, db: DbSession) -> SyncRunDetail:
    run = db.get(InventorySyncRun, run_id)
    if run is None:
        raise NotFoundError(
            f"Sync run {run_id} does not exist.", details={"run_id": run_id}
        )
    changes = list(
        db.scalars(
            select(ListingSyncChange)
            .where(ListingSyncChange.sync_run_id == run_id)
            .order_by(ListingSyncChange.id)
        )
    )
    summary = SyncRunRead.from_run(run)
    return SyncRunDetail(
        **summary.model_dump(),
        changes=[SyncChangeRead.from_change(change) for change in changes],
    )


@router.post(
    "/inventory/sync",
    response_model=InventorySyncResponse,
    summary="Reconcile listings with eBay (catalogue, selected batch, or one product)",
    responses={
        404: {"description": "No such product"},
        422: {"description": "More than 25 selected ids, invalid target or empty selection"},
    },
)
def sync_all(
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    payload: InventorySyncRequest | None = None,
) -> InventorySyncResponse:
    """Reconcile the catalogue (or ``product_ids``) with eBay's Seller Hub state."""
    body = payload or InventorySyncRequest()
    outcome = sync_inventory(
        db,
        client,
        settings=settings,
        product_ids=body.product_ids,
        include_untracked=body.include_untracked,
        include_orders=body.include_orders,
    )
    db.commit()
    return _sync_response(outcome)


@router.post(
    "/inventory/changes/{change_id}/resolve",
    response_model=SyncChangeResolveResponse,
    summary="Resolve one open Seller Hub change (0–2 eBay calls)",
    responses={
        404: {"description": "No such change or product"},
        409: {"description": "Already resolved, not live, or the action does not apply"},
        502: {"description": "eBay rejected the push"},
    },
)
def resolve_change(
    change_id: int,
    payload: SyncChangeResolveRequest,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
) -> SyncChangeResolveResponse:
    """Acknowledge, pull locally, push the local value or mark the listing ended."""
    outcome = sync_changes.resolve_change(
        db, change_id, payload.action, settings=settings, client=client
    )
    db.commit()
    change = SyncChangeRead.from_change(outcome.change)
    item = _detail(db, outcome.product.id, settings)
    return SyncChangeResolveResponse(
        change=change,
        item=item,
        ebay_calls=outcome.ebay_calls,
        message=outcome.message,
    )


@router.get(
    "/inventory/dispatch",
    response_model=DispatchPickList,
    summary="Open picks: what to pull, and what is left on the shelf (0 eBay calls)",
)
def list_dispatch(db: DbSession) -> DispatchPickList:
    """The warehouse's to-do list: every unpicked ``(order, SKU)``, oldest parcel first.

    Built entirely from rows the last sync wrote, so opening the tab costs nothing. ``available``
    comes from the product's current quantity at read time — never a stored copy — so this list
    and the stock table always agree.

    Phase 2B: this legacy list is **eBay-only** (``channels=("EBAY",)``); Vinted rows live in the
    unified ``/api/v1/dispatch`` queue and can never leak into this JSON contract. It is also
    pinned to ``stage="OPEN"``: the unified queue keeps picked and packed rows on screen, but
    this contract has always been "the unpicked rows" and stays that way.
    """
    return _pick_list(
        dispatch_service.open_picks(
            db, channels=dispatch_service.EBAY_CHANNELS, stage="OPEN"
        )
    )


@router.post(
    "/inventory/dispatch/{unit_id}/pick",
    response_model=DispatchPickResponse,
    summary="Mark one pick as pulled (0 eBay calls, idempotent)",
    responses={404: {"description": "No such dispatch unit"}},
)
def pick_dispatch_unit(unit_id: int, db: DbSession) -> DispatchPickResponse:
    """Stamp ``picked_at`` and report what is left.

    Idempotent by design: marking a row twice keeps the first moment and returns
    ``already_picked=True``, because the operator may be tapping on a phone with no signal.
    Phase 2B: the lookup is scoped to the eBay channel, so a Vinted unit id is a 404 here.
    """
    picked = dispatch_service.mark_picked(db, unit_id, channel="EBAY")
    item = _pick(picked.row)
    db.commit()
    remaining = dispatch_service.open_count(db, channels=dispatch_service.EBAY_CHANNELS)
    return DispatchPickResponse(
        item=item, already_picked=picked.already_picked, remaining=remaining
    )


@router.post(
    "/inventory/refresh/estimate",
    response_model=InventoryRefreshEstimate,
    summary="Price a stale-stock refresh (0 eBay calls)",
    responses={
        422: {
            "description": (
                "No targets, more than 25 explicit ids, invalid stale_days or markdown percentage"
            )
        },
    },
)
def estimate_refresh(
    payload: InventoryRefreshRequest,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
) -> InventoryRefreshEstimate:
    """What a refresh *would* do and cost, without spending a call.

    The ``client`` dependency is only read for ``has_marketing_scope`` (the ad guardrail); no
    request goes out, so a page can re-estimate on every keystroke of the markdown field.
    """
    plan = inventory_refresh.plan_refresh(
        db,
        product_ids=payload.product_ids,
        stale_days=payload.stale_days,
        markdown_pct=payload.markdown_pct,
        min_margin_pct=payload.min_margin_pct,
        settings=settings,
        client=client,
    )
    return _refresh_estimate(plan)


@router.post(
    "/inventory/refresh",
    response_model=InventoryRefreshResponse,
    summary="End & recreate stale listings: withdraw → reprice (PUT) → republish",
    responses={
        422: {
            "description": (
                "No targets, more than 25 explicit ids, invalid stale_days or markdown percentage"
            )
        },
    },
)
def refresh_listings(
    payload: InventoryRefreshRequest,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
) -> InventoryRefreshResponse:
    """Withdraw each target's offer, ``PUT`` the new price, then republish the same offer.

    Costs ``1 + (0|1) + ⌈N/25⌉`` calls per item (plus ``⌈promoted/25⌉`` for ads). Every stage
    commits before the next starts, so a mid-batch failure leaves each row describing eBay's
    real state; a failure after the withdraw is recorded as ``ENDED`` and stays resumable.
    """
    outcome = inventory_refresh.refresh_listings(
        db,
        client=client,
        product_ids=payload.product_ids,
        stale_days=payload.stale_days,
        markdown_pct=payload.markdown_pct,
        min_margin_pct=payload.min_margin_pct,
        settings=settings,
    )
    return _refresh_response(outcome)


@router.get(
    "/inventory/{product_id}/changes",
    response_model=SyncChangeList,
    summary="Seller Hub change ledger for one product (0 eBay calls)",
    responses={404: {"description": "No such product"}},
)
def list_product_changes(product_id: int, db: DbSession) -> SyncChangeList:
    """Every recorded difference for this product, oldest first, open ones counted."""
    listing_service.get_product(db, product_id)
    rows = sync_changes.list_changes(db, product_id)
    items = [SyncChangeRead.from_change(row) for row in rows]
    open_count = sum(
        1 for row in rows if row.resolution is SyncChangeResolution.CONFLICT
    )
    return SyncChangeList(items=items, total=len(items), open_count=open_count)


@router.get(
    "/inventory/{product_id}",
    response_model=InventoryDetail,
    summary="One inventory row with its photos (0 eBay calls)",
    responses={404: {"description": "No such product"}},
)
def get_inventory_item(
    product_id: int, db: DbSession, settings: SettingsDep
) -> InventoryDetail:
    return _detail(db, product_id, settings)


# --------------------------------------------------------------------------- #
# Writes
# --------------------------------------------------------------------------- #
@router.patch(
    "/inventory/{product_id}",
    response_model=InventoryEditResponse,
    summary="Edit a listing (1 call for price/quantity, 2 for copy)",
    responses={
        404: {"description": "No such product"},
        422: {
            "description": (
                "Invalid field value, copy that breaks the listing guardrails, or no changes"
            )
        },
        502: {"description": "eBay rejected the write; its errors are in details.errors"},
    },
)
def update_inventory_item(
    product_id: int,
    payload: InventoryUpdate,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
) -> InventoryEditResponse:
    """Apply an edit and report what eBay was told.

    ``price_cents``/``quantity`` alone go out as one ``bulkUpdatePriceQuantity`` call; any copy
    field rewrites the inventory item and the offer (2 calls), matching how eBay applies a
    revision to a live listing.
    """
    outcome = inventory_service.update_listing_details(
        db, product_id, payload, client=client, settings=settings
    )
    db.commit()
    return InventoryEditResponse(
        item=_detail(db, product_id, settings),
        ebay_calls=outcome.ebay_calls,
        price_quantity_updated=outcome.price_quantity_updated,
        details_updated=outcome.details_updated,
        offer_id=outcome.offer_id or None,
        warnings=list(outcome.warnings),
    )


@router.post(
    "/inventory/{product_id}/sync",
    response_model=InventorySyncResponse,
    summary="Reconcile one listing with eBay (2 calls, or 3 with the orders page)",
    responses={404: {"description": "No such product"}},
)
def sync_one(
    product_id: int,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    payload: InventorySyncRequest | None = None,
) -> InventorySyncResponse:
    """Targeted refresh: one inventory item + one offer lookup (+ orders unless disabled)."""
    body = payload or InventorySyncRequest()
    outcome = sync_inventory(
        db,
        client,
        settings=settings,
        product_id=product_id,
        include_orders=body.include_orders,
    )
    db.commit()
    return _sync_response(outcome)


def _ad_outcome(
    db: DbSession,
    product_id: int,
    settings: Any,
    outcome: marketing.AdBatchOutcome,
) -> InventoryAdResponse:
    """Turn a one-product ad outcome into the inventory response (or a typed 4xx/5xx).

    A ``SKIPPED`` row is the request-level refusal an owner can fix (locked status, no listing,
    opt-out / no rate, no ad on record) → 409 with the same code the batch rows use. A
    ``FAILED`` row is either a missing product (404) or eBay's answer (502 with its wording).
    """
    row = outcome.results[0] if outcome.results else None
    if row is None or row.outcome == "FAILED":
        db.rollback()
        if row is not None and row.code == marketing.CODE_NOT_FOUND:
            raise NotFoundError(
                f"Product {product_id} does not exist.", details={"product_id": product_id}
            )
        reason = row.message if row is not None and row.message else "eBay rejected the ad change."
        raise ExternalServiceError(
            reason,
            code=(row.code if row is not None and row.code else "AD_FAILED"),
            details={"product_id": product_id, "sku_code": row.sku_code if row else None},
        )
    if row.outcome == "SKIPPED":
        db.rollback()
        raise ConflictError(
            row.message or "This listing cannot have its ad changed.",
            code=row.code or "AD_SKIPPED",
            details={"product_id": product_id},
        )
    db.commit()
    detail = _detail(db, product_id, settings)
    return InventoryAdResponse(
        item=detail,
        ad=detail.ad,
        outcome=row.outcome,
        code=row.code,
        message=row.message,
        ebay_calls=outcome.ebay_calls,
    )


@router.post(
    "/inventory/{product_id}/ad",
    response_model=InventoryAdResponse,
    summary="Apply this item's Promoted Listings rate (1 eBay call)",
    responses={
        404: {"description": "No such product"},
        409: {"description": "No linked campaign, locked status, missing scope, or no rate"},
        502: {"description": "eBay rejected the ad; details carry its error code"},
    },
)
def apply_ad(
    product_id: int, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> InventoryAdResponse:
    """Create or re-rate the listing's ad at the stored effective rate (one bulk call)."""
    outcome = marketing.apply_ads(db, client, settings=settings, product_ids=[product_id])
    return _ad_outcome(db, product_id, settings, outcome)


@router.delete(
    "/inventory/{product_id}/ad",
    response_model=InventoryAdResponse,
    summary="Remove this listing's Promoted Listings ad (1 eBay call)",
    responses={
        404: {"description": "No such product"},
        409: {
            "description": "No linked campaign, locked status, missing scope, or no ad on record"
        },
        502: {"description": "eBay rejected the removal; details carry its error code"},
    },
)
def remove_ad(
    product_id: int, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> InventoryAdResponse:
    """Remove the ad by inventory reference and record ``REMOVED`` locally."""
    outcome = marketing.remove_ads_for_products(
        db, client, settings=settings, product_ids=[product_id]
    )
    return _ad_outcome(db, product_id, settings, outcome)


@router.post(
    "/inventory/{product_id}/ads/sync",
    response_model=InventoryAdResponse,
    summary="Read this listing's ad back from eBay (1 eBay call)",
    responses={
        404: {"description": "No such product"},
        409: {"description": "No linked campaign, locked status, missing scope, or no listing"},
        502: {"description": "eBay rejected the read"},
    },
)
def sync_ad(
    product_id: int, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> InventoryAdResponse:
    """Refresh ``ad_id`` / ``ad_rate_pct`` / ``ad_status`` from eBay's answer."""
    outcome = marketing.sync_ads(db, client, settings=settings, product_ids=[product_id])
    return _ad_outcome(db, product_id, settings, outcome)


@router.post(
    "/inventory/{product_id}/end",
    response_model=InventoryEndResponse,
    summary="End a live listing (1 eBay call)",
    responses={
        404: {"description": "No such product"},
        409: {"description": "No offer, already ended, or the item sold"},
    },
)
def end_listing(
    product_id: int, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> InventoryEndResponse:
    """Withdraw the offer at eBay's end, then record ``ENDED`` locally with an audit row."""
    outcome = inventory_service.end_listing(db, product_id, client=client, settings=settings)
    db.commit()
    return InventoryEndResponse(
        item=_detail(db, product_id, settings),
        ebay_calls=outcome.ebay_calls,
        listing_id=outcome.listing_id or None,
    )


@router.post(
    "/inventory/{product_id}/reopen",
    response_model=InventoryReopenResponse,
    summary="Reopen an ended listing as a draft (0 eBay calls)",
    responses={
        404: {"description": "No such product"},
        409: {"description": "The product is not ENDED"},
    },
)
def reopen_listing(
    product_id: int,
    db: DbSession,
    settings: SettingsDep,
    payload: InventoryReopenRequest | None = None,
) -> InventoryReopenResponse:
    """Send an ended listing back to review so it can be revised and published again.

    No ``client`` dependency on purpose: the withdraw left the offer on eBay, so the reopening
    is purely local (archive the listing id, keep the offer id, ``ENDED → DRAFT``) and cannot
    half-fail. The next publish run ``PUT``s the stored offer and returns a *new* listing id.
    """
    body = payload or InventoryReopenRequest()
    outcome = inventory_service.reopen_listing(
        db,
        product_id,
        reason=body.reason,
        reset_category=body.reset_category,
        settings=settings,
    )
    db.commit()
    return InventoryReopenResponse(
        item=_detail(db, product_id, settings),
        previous_listing_id=outcome.previous_listing_id or None,
        category_reset=outcome.category_reset,
    )


__all__ = ["router"]


