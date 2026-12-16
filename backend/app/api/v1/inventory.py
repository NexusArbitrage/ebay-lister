"""Inventory endpoints — the live-listing management tab.

Two halves, and the split is what keeps the eBay bill small:

* **Reads** (``GET /inventory``, ``GET /inventory/{id}``) are entirely local — 0 eBay calls, so
  the page can be searched, filtered and re-opened as often as the operator likes.
* **Writes** are explicit and counted. A ``PATCH`` spends one call when only the price and/or
  quantity changed (``bulkUpdatePriceQuantity``) and two when listing copy changed (inventory
  item + offer). Ending a listing is one ``withdraw`` call. Sync is the only route that walks a
  feed, and its response reports exactly how many calls it spent.

Route order matters: ``/inventory/sync`` is declared before ``/inventory/{product_id}`` so the
literal path is never parsed as a product id. The dispatch routes (the pick list, 0 eBay calls)
sit in the same block for exactly that reason.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.core.exceptions import ConflictError, ExternalServiceError, NotFoundError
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
    InventorySyncResponse,
    InventoryUpdate,
)
from app.schemas.photo import PhotoRead
from app.services import dispatch_service, inventory_service, listing_service
from app.services.ebay import marketing
from app.services.inventory_sync import SyncOutcome, sync_inventory

router = APIRouter(tags=["inventory"])

SearchQuery = Annotated[
    str | None, Query(description="Search SKU, title, brand, MPN, bin, category or offer id")
]
BinQuery = Annotated[
    str | None, Query(description="Exact storage bin (trimmed, case-insensitive)")
]
HasBinQuery = Annotated[bool | None, Query(description="true=has a bin, false=unassigned")]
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
        inventory_items=outcome.inventory_items,
        offers_seen=outcome.offers_seen,
        orders_seen=outcome.orders_seen,
        products_scanned=outcome.products_scanned,
        products_updated=outcome.products_updated,
        listings_updated=outcome.listings_updated,
        sold_skus=outcome.sold_skus,
        dispatch_units=outcome.dispatch_units,
        ebay_calls=outcome.ebay_calls,
        started_at=outcome.started_at,
        finished_at=outcome.finished_at,
        orders_error=outcome.orders_error,
        errors=list(outcome.errors),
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
    "/inventory/sync",
    response_model=InventorySyncResponse,
    summary="Reconcile every listing with eBay (item pages + one offer lookup per SKU + orders)",
)
def sync_all(
    db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> InventorySyncResponse:
    """Pull quantity, price, offer status and units sold for the whole catalogue."""
    outcome = sync_inventory(db, client, settings=settings)
    db.commit()
    return _sync_response(outcome)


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
    """
    return _pick_list(dispatch_service.open_picks(db))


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
    """
    picked = dispatch_service.mark_picked(db, unit_id)
    item = _pick(picked.row)
    db.commit()
    remaining = dispatch_service.open_picks(db).total
    return DispatchPickResponse(
        item=item, already_picked=picked.already_picked, remaining=remaining
    )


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
    summary="Reconcile one listing with eBay (3 calls)",
    responses={404: {"description": "No such product"}},
)
def sync_one(
    product_id: int, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> InventorySyncResponse:
    """Targeted refresh: one inventory item, one offer lookup, one orders page."""
    outcome = sync_inventory(db, client, settings=settings, product_id=product_id)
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


__all__ = ["router"]


