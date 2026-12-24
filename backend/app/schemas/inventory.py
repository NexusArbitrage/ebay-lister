"""Inventory tab schemas — the read/write shape of a live listing.

Mirrors ``app/services/inventory_service.py``: one row per product, with the eBay offer state
flattened onto it (``state``, ``offer_status``, ``quantity_sold``, the sync stamps). The table
renders :class:`InventoryItemRead`; the drawer opens :class:`InventoryDetail` (the same row plus
its photos).

``InventoryUpdate`` is the edit surface the drawer posts. It covers what eBay can be told about,
plus the two money fields eBay never sees (the purchase cost and the owner's postage estimate) —
a COGS is local data, so saving one must cost no eBay call. A blank price is refused (eBay
requires one) and quantity may be ``0`` (that is how a listing is marked sold out); a blank cost
is legal and means "not known yet".
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field

from app.db.enums import AdStatus, OfferStatus, ProductStatus
from app.schemas.common import BinStr, UtcDatetime
from app.schemas.photo import PhotoRead
from app.schemas.pricing import MarginBreakdownRead, MarginSummaryRead
from app.schemas.product import (
    ConditionStr,
    IdStr,
    PolicyIdStr,
    PresetStr,
    ShortStr,
    TitleStr,
)
from app.schemas.sync import SyncChangeRead, SyncSkipRead

if TYPE_CHECKING:
    from app.services.pricing import MarginBreakdown

#: The five states the table filters on (derived, never stored — see ``inventory_state``).
InventoryState = Literal["LIVE", "OUT_OF_STOCK", "ENDED", "SOLD", "NOT_LISTED"]


class InventoryCounts(BaseModel):
    """KPI bar numbers: the whole catalogue, not the current page or filter.

    ``margin`` carries the profit totals the bar's second line shows. It sums only the items
    that have both a price and a COGS and reports how many that was, so the strip can say
    "across 18 items · 22 still need a cost" instead of pretending an unknown cost is £0.00.
    """

    total: int = 0
    live: int = 0
    out_of_stock: int = 0
    ended: int = 0
    sold: int = 0
    not_listed: int = 0
    #: Rows whose Seller Hub copy drifted from the local listing.
    with_drift: int = 0
    #: Rows flagged missing on eBay (still published locally, inside the grace window).
    missing_on_ebay: int = 0
    margin: MarginSummaryRead = Field(default_factory=MarginSummaryRead)


class InventoryAdRead(BaseModel):
    """Promoted Listings state of one inventory row (assumption vs what eBay confirmed).

    ``ad_rate_pct`` is the item's own override (``None`` = account default, ``0`` = opt out),
    ``effective_ad_rate_pct`` the rate an Apply would send (``None`` = not promoted) and
    ``live_ad_rate_pct`` / ``ad_id`` / ``ad_status`` what eBay last confirmed.
    """

    ad_rate_pct: float | None = None
    effective_ad_rate_pct: float | None = None
    ad_id: str | None = None
    ad_status: AdStatus | None = None
    live_ad_rate_pct: float | None = None


class InventoryItemRead(BaseModel):
    """One inventory row: the product, its offer state and the last sync result."""

    product_id: int
    sku_code: str
    status: ProductStatus
    state: InventoryState

    # --- Listing copy (editable from the drawer) -------------------------- #
    title: str | None = None
    description: str | None = None
    brand: str | None = None
    product_code: str | None = None
    category_id: str | None = None
    category_name: str | None = None
    category_path: str | None = None
    #: ``"manual"`` when the owner picked it (AI grounding never overwrites it); ``None``/``"ai"``
    #: otherwise. The drawer shows it so a manual pick is visibly the owner's, not a guess.
    category_source: str | None = None
    item_specifics: dict[str, Any] = Field(default_factory=dict)
    condition_code: str | None = None
    condition_description: str | None = None

    # --- Stock / price ---------------------------------------------------- #
    price_cents: int | None = None
    currency: str = "GBP"
    quantity: int = 0
    quantity_sold: int = 0
    #: What the item cost to acquire (local only) and the owner's postage estimate. ``None``
    #: means "not known yet"; ``margin`` below then reports no profit rather than £0.00.
    cost_cents: int | None = None
    postage_cost_cents: int | None = None
    #: The full breakdown (fees, postage, net, margin %, break-even) for this row under the
    #: stored assumptions. Computed by the route; never ``None`` — a draft simply has null
    #: money fields inside it.
    margin: MarginBreakdownRead
    #: Promoted Listings state: the item override, the effective rate and what eBay confirmed.
    ad: InventoryAdRead = Field(default_factory=InventoryAdRead)

    # --- eBay identifiers ------------------------------------------------- #
    storage_bin: str | None = None
    #: Which parcel class the item ships under, plus a raw policy id when one is pinned.
    postage_preset: str | None = None
    fulfillment_policy_id: str | None = None
    ebay_offer_id: str | None = None
    ebay_listing_id: str | None = None
    ebay_marketplace_id: str | None = None
    offer_status: OfferStatus | None = None

    # --- Lifecycle / sync ------------------------------------------------- #
    listed_at: UtcDatetime | None = None
    sold_at: UtcDatetime | None = None
    ended_at: UtcDatetime | None = None
    last_synced_at: UtcDatetime | None = None
    last_sync_error: str | None = None
    updated_at: UtcDatetime

    # --- Stock refresh (stale clock) -------------------------------------- #
    #: Day-0 of the stale clock: ``COALESCE(refreshed_at, published_at)`` and its age in days.
    stale_since: UtcDatetime | None = None
    stale_days: int | None = None
    #: When the listing was last withdrawn and republished, how many times, and what it replaced.
    refreshed_at: UtcDatetime | None = None
    refresh_count: int = 0
    previous_listing_id: str | None = None
    #: ``True`` when a refresh withdrew the offer and never republished it — resumable.
    refresh_pending: bool = False

    # --- Two-way Seller Hub reconciliation -------------------------------- #
    #: Content fields that differ from eBay (flag-only until resolved).
    drift_fields: list[str] = Field(default_factory=list)
    drift_detected_at: UtcDatetime | None = None
    #: ``True`` while the listing is flagged missing on eBay (inside the grace window).
    missing_on_ebay_at: UtcDatetime | None = None
    has_drift: bool = False
    missing_on_ebay: bool = False

    # --- Table helpers ---------------------------------------------------- #
    photo_count: int = 0
    primary_photo_id: int | None = None

    @classmethod
    def from_row(
        cls,
        row: Any,
        *,
        margin: MarginBreakdown,
        ad: InventoryAdRead | None = None,
        photo_count: int = 0,
        primary_photo_id: int | None = None,
    ) -> InventoryItemRead:
        """Flatten a service ``InventoryRow`` (product + optional listing) into one model.

        ``margin`` is computed by the caller (one settings read per page, not per row) so the
        same breakdown can feed both the table cell and the drawer.
        """
        product = row.product
        listing = row.listing
        return cls(
            product_id=product.id,
            sku_code=product.sku_code,
            status=product.status,
            state=row.state,
            title=product.title,
            description=product.description,
            brand=product.brand,
            product_code=product.product_code,
            category_id=product.category_id,
            category_name=product.category_name,
            category_path=product.category_path,
            category_source=product.category_source,
            item_specifics=dict(product.item_specifics or {}),
            condition_code=product.condition_code,
            condition_description=product.condition_description,
            price_cents=product.price_cents,
            currency=product.currency,
            quantity=int(row.quantity),
            quantity_sold=int(listing.quantity_sold or 0) if listing is not None else 0,
            cost_cents=product.cost_cents,
            postage_cost_cents=product.postage_cost_cents,
            margin=MarginBreakdownRead.model_validate(margin),
            ad=ad or InventoryAdRead(),
            storage_bin=product.storage_bin,
            postage_preset=product.postage_preset,
            fulfillment_policy_id=product.fulfillment_policy_id,
            ebay_offer_id=product.ebay_offer_id,
            ebay_listing_id=product.ebay_listing_id,
            ebay_marketplace_id=(
                listing.marketplace_id if listing is not None else product.ebay_marketplace_id
            ),
            offer_status=listing.offer_status if listing is not None else None,
            listed_at=listing.listed_at if listing is not None else None,
            sold_at=listing.sold_at if listing is not None else None,
            ended_at=listing.ended_at if listing is not None else None,
            last_synced_at=listing.last_synced_at if listing is not None else None,
            last_sync_error=listing.last_sync_error if listing is not None else None,
            updated_at=product.updated_at,
            stale_since=row.stale_since,
            stale_days=row.stale_days,
            refreshed_at=product.refreshed_at,
            refresh_count=int(product.refresh_count or 0),
            previous_listing_id=product.previous_listing_id,
            refresh_pending=row.refresh_pending,
            drift_fields=list(row.drift_fields),
            drift_detected_at=(
                listing.drift_detected_at if listing is not None else None
            ),
            missing_on_ebay_at=(
                listing.missing_on_ebay_at if listing is not None else None
            ),
            has_drift=row.has_drift,
            missing_on_ebay=row.missing_on_ebay,
            photo_count=photo_count,
            primary_photo_id=primary_photo_id,
        )


class InventoryDetail(InventoryItemRead):
    """The drawer: the row plus its listing photos."""

    photos: list[PhotoRead] = Field(default_factory=list)


class InventoryPage(BaseModel):
    """``GET /api/v1/inventory``: one page of rows plus the global KPI counts."""

    items: list[InventoryItemRead]
    total: int
    page: int
    page_size: int
    counts: InventoryCounts


class InventoryUpdate(BaseModel):
    """The fields the drawer may edit (``extra="forbid"`` keeps the contract honest).

    Every key is optional, so a ``PATCH`` only touches what was sent — that is what lets the
    inline price/quantity cells spend one eBay call while the drawer's full save spends two.
    """

    model_config = ConfigDict(extra="forbid")

    title: TitleStr | None = None
    description: str | None = None
    brand: ShortStr | None = None
    #: The MPN ("manufacturer part number") the drawer labels ``mpn``.
    product_code: ShortStr | None = None

    category_id: IdStr | None = None
    category_name: str | None = None
    category_path: str | None = None
    item_specifics: dict[str, str] | None = None

    condition_code: ConditionStr | None = None
    condition_description: str | None = None

    #: eBay requires a price on a live offer, so ``0`` is refused here rather than by eBay.
    price_cents: Annotated[int, Field(gt=0)] | None = None
    #: ``0`` is legal: it is how a listing is marked sold out (or restocked from it).
    quantity: Annotated[int, Field(ge=0, le=999_999)] | None = None

    #: Local money, never sent to eBay: what the item cost to acquire and what its parcel costs
    #: to send. ``null`` clears the value back to "unknown" (it is optional data, not a required
    #: eBay field, so — unlike a blank price — it is not silently ignored).
    cost_cents: Annotated[int, Field(ge=0, le=100_000_000)] | None = None
    postage_cost_cents: Annotated[int, Field(ge=0, le=100_000_000)] | None = None

    #: Promoted Listings ad rate override (percent). Local only (0 eBay calls): a live ad is
    #: changed by the explicit Apply/Remove actions, never by saving this field.
    ad_rate_pct: float | None = None

    storage_bin: BinStr | None = None

    #: Postage overrides. ``postage_preset`` names a parcel class from
    #: ``ebay.postage_presets``; ``fulfillment_policy_id`` pins the policy directly and wins
    #: over the preset. Sending ``null`` clears the override, so the item inherits the account
    #: default again (which is also what every pre-P3 row does).
    postage_preset: PresetStr | None = None
    fulfillment_policy_id: PolicyIdStr | None = None

    def changes(self) -> dict[str, Any]:
        """Only the fields the caller actually sent (``exclude_unset`` semantics)."""
        return self.model_dump(exclude_unset=True)


class InventoryEditResponse(BaseModel):
    """Result of ``PATCH /api/v1/inventory/{product_id}``."""

    item: InventoryDetail
    ebay_calls: int = 0
    price_quantity_updated: bool = False
    details_updated: bool = False
    offer_id: str | None = None
    warnings: list[str] = Field(default_factory=list)


class InventoryEndResponse(BaseModel):
    """Result of ``POST /api/v1/inventory/{product_id}/end``."""

    item: InventoryDetail
    ebay_calls: int = 0
    listing_id: str | None = None


class InventoryReopenRequest(BaseModel):
    """Body of ``POST /api/v1/inventory/{product_id}/reopen`` — every field is optional.

    A reopen spends no eBay call (the withdrawn offer is still there), so the body only carries
    the two things that change what happens *after* it: the audit note on the status row and
    whether the category pick should be cleared for the next AI run to re-ground.
    """

    model_config = ConfigDict(extra="forbid")

    #: Audit note recorded on the ``ENDED → DRAFT`` status row.
    reason: Annotated[str, Field(max_length=500)] | None = None
    #: Also clear the category pick (id/name/path/candidates/source) so AI can re-pick it.
    reset_category: bool = False


class InventoryReopenResponse(BaseModel):
    """Result of ``POST /api/v1/inventory/{product_id}/reopen`` (always 0 eBay calls)."""

    item: InventoryDetail
    #: The dead listing id that was archived into ``previous_listing_id``.
    previous_listing_id: str | None = None
    category_reset: bool = False


class InventoryAdResponse(BaseModel):
    """Result of ``POST/DELETE /inventory/{product_id}/ad`` and ``POST .../ads/sync``.

    One counted action on one live listing: ``ebay_calls`` is the metered delta (0 when the
    action was skipped for a reason the row explains, 1 when it reached eBay).
    """

    item: InventoryDetail
    ad: InventoryAdRead
    outcome: Literal["SUCCEEDED", "SKIPPED", "FAILED"]
    code: str | None = None
    message: str | None = None
    ebay_calls: int = 0


class InventorySyncResponse(BaseModel):
    """Result of either sync route — what was read, what changed, and what it cost.

    ``ebay_calls`` is the metered delta: ``⌈items/page⌉ + N_skus + ⌈orders/page⌉``, because the
    offer collection is only readable one SKU at a time.
    """

    marketplace_id: str
    #: The ``inventory_sync_runs`` audit row this outcome was recorded under.
    run_id: int | None = None
    scope: str = "CATALOGUE"
    inventory_items: int = 0
    offers_seen: int = 0
    orders_seen: int = 0
    products_scanned: int = 0
    products_updated: int = 0
    listings_updated: int = 0
    sold_skus: int = 0
    #: Pick-list rows written from the same order feed (0 when it was refused).
    dispatch_units: int = 0
    ebay_calls: int = 0
    #: Products skipped before any call (code + message on each row).
    skipped: list[SyncSkipRead] = Field(default_factory=list)
    #: Price/quantity conflicts kept local + flagged.
    conflicts: int = 0
    #: Listings whose Seller Hub copy drifted from the local listing.
    drift_detected: int = 0
    #: Listings flagged missing on eBay during this run.
    missing_listings: int = 0
    #: ``listing_sync_changes`` rows written (or refreshed) by this run.
    changes_recorded: int = 0
    started_at: UtcDatetime
    finished_at: UtcDatetime
    #: Set when the order feed could not be read (a missing ``sell.fulfillment`` scope, say).
    orders_error: str | None = None
    errors: list[str] = Field(default_factory=list)


class SyncChangeResolveResponse(BaseModel):
    """Result of ``POST /inventory/changes/{change_id}/resolve``."""

    change: SyncChangeRead
    item: InventoryDetail | None = None
    ebay_calls: int = 0
    message: str | None = None


# --------------------------------------------------------------------------- #
# Stale stock end & recreate (P7)
# --------------------------------------------------------------------------- #
class InventoryRefreshRequest(BaseModel):
    """Body of ``POST /api/v1/inventory/refresh`` and ``.../refresh/estimate``.

    Either ``product_ids`` (explicit, capped at 25) or ``stale_days`` (every ``LIVE`` listing at
    least that old, stalest first). ``markdown_pct`` re-prices the listing as part of the
    refresh; ``min_margin_pct`` is the optional floor that markdown may not cross. The floor is
    read **only** when ``markdown_pct > 0``: ``null`` (the default) means "no floor", and neither
    a plain recreate nor a floor-less markdown needs a purchase cost.
    """

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    #: Products to refresh. Explicit ids may include a resumable ``ENDED`` row (a failed republish).
    product_ids: list[int] | None = Field(
        default=None, description="Products to refresh (at most 25)"
    )
    #: Auto-target ``LIVE`` listings at least this many days stale (server-side selection).
    stale_days: Annotated[int | None, Field(ge=1, le=3650)] = None
    #: Price cut applied on relist, 0–90% (0 keeps the current price).
    markdown_pct: Annotated[float, Field(ge=0, le=90)] = 0.0
    #: Optional margin floor (percent) that clamps the markdown; ``null`` = no floor and
    #: ``0`` = "do not go below break-even" (both only read when ``markdown_pct > 0``).
    #: ``target_margin_pct`` is accepted as an alias for callers that used the first name.
    min_margin_pct: Annotated[
        float | None,
        Field(
            ge=0,
            le=90,
            validation_alias=AliasChoices("min_margin_pct", "target_margin_pct"),
            description="Optional margin floor %; null = no floor, only read with a markdown",
        ),
    ] = None


class InventoryRefreshEstimateItem(BaseModel):
    """One product in the dry-run estimate — what *would* happen, before any call."""

    product_id: int
    sku_code: str = ""
    title: str | None = None
    eligible: bool = False
    #: Why the row would be skipped (``NO_COST``, ``OPEN_ORDER``, ``STATUS_LOCKED``, …).
    code: str | None = None
    message: str | None = None
    stale_days: int | None = None
    current_price_cents: int | None = None
    #: The price that would be sent (markdown applied, margin floor respected).
    price_cents: int | None = None
    floor_price_cents: int | None = None
    below_floor: bool = False
    needs_withdraw: bool = False
    needs_update: bool = False
    #: Withdraw + update calls attributable to this item (the publish chunk is pooled).
    calls: int = 0
    warnings: list[str] = Field(default_factory=list)


class InventoryRefreshEstimate(BaseModel):
    """Result of ``POST /api/v1/inventory/refresh/estimate`` — **0 eBay calls**."""

    marketplace_id: str
    stale_days: int | None = None
    markdown_pct: float = 0.0
    min_margin_pct: float | None = None
    items: list[InventoryRefreshEstimateItem] = Field(default_factory=list)
    eligible: int = 0
    skipped: int = 0
    #: Stale items beyond the 25-item batch cap that this run would not touch.
    overflow: int = 0
    withdraw_calls: int = 0
    update_calls: int = 0
    publish_calls: int = 0
    ad_calls: int = 0
    ebay_calls: int = 0
    chunk_size: int = 25
    #: Why the ad stage would do nothing (``DISABLED`` / ``NOT_LINKED`` / ``SCOPE_MISSING``).
    ad_reason: str | None = None


class InventoryRefreshRow(BaseModel):
    """What happened to one product in an executed refresh."""

    product_id: int
    sku_code: str = ""
    title: str | None = None
    outcome: Literal["REFRESHED", "SKIPPED", "FAILED"]
    code: str | None = None
    message: str | None = None
    stale_days: int | None = None
    current_price_cents: int | None = None
    price_cents: int | None = None
    floor_price_cents: int | None = None
    below_floor: bool = False
    #: The listing id this refresh withdrew, and the replacement eBay returned.
    previous_listing_id: str | None = None
    listing_id: str | None = None
    refreshed_at: UtcDatetime | None = None
    refresh_count: int | None = None
    warnings: list[str] = Field(default_factory=list)


class InventoryRefreshResponse(BaseModel):
    """Result of ``POST /api/v1/inventory/refresh`` — one row per requested product."""

    marketplace_id: str
    markdown_pct: float = 0.0
    min_margin_pct: float | None = None
    stale_days: int | None = None
    rows: list[InventoryRefreshRow] = Field(default_factory=list)
    refreshed: int = 0
    skipped: int = 0
    failed: int = 0
    ebay_calls: int = 0
    started_at: UtcDatetime
    finished_at: UtcDatetime
    ad_summary: dict[str, Any] | None = None


class DispatchPickRead(BaseModel):
    """One open pick: what to pull for a parcel, and what is left on the shelf.

    ``available`` is the product's *current* quantity, joined at read time — it is never stored
    on the pick, so the stock table and the pick list cannot disagree. When ``available`` is
    below ``to_pick`` the shelf is short and the row is worth fixing before packing.
    """

    unit_id: int
    product_id: int
    sku_code: str
    title: str | None = None
    storage_bin: str | None = None
    ebay_order_id: str
    marketplace_id: str
    #: Units of this SKU to pull for this order (line items of one SKU are already summed).
    to_pick: int
    #: Units still on the shelf; compared against ``to_pick`` to spot a short pick.
    available: int = 0
    ordered_at: UtcDatetime | None = None
    picked_at: UtcDatetime | None = None


class DispatchPickList(BaseModel):
    """``GET /api/v1/inventory/dispatch``: the open picks plus the header's totals.

    Deliberately unpaged: it is a to-do list, capped at
    :data:`app.services.dispatch_service.MAX_PICK_ROWS` rows.
    """

    items: list[DispatchPickRead] = Field(default_factory=list)
    #: Rows — one per (order, SKU).
    total: int = 0
    #: Physical units to pull across every row.
    units: int = 0
    #: Distinct orders on the list.
    orders: int = 0
    #: Rows the shelf cannot cover (``available < to_pick``).
    short: int = 0


class DispatchPickResponse(BaseModel):
    """Result of ``POST /api/v1/inventory/dispatch/{unit_id}/pick``.

    ``already_picked`` is ``True`` when the row was pulled before this call: the route is
    idempotent on purpose, so a double-tap on a phone costs nothing and says so.
    """

    item: DispatchPickRead
    already_picked: bool = False
    #: Rows still open after this one was stamped — what the picker has left to do.
    remaining: int = 0


__all__ = [
    "DispatchPickList",
    "DispatchPickRead",
    "DispatchPickResponse",
    "InventoryAdRead",
    "InventoryAdResponse",
    "InventoryCounts",
    "InventoryDetail",
    "SyncChangeResolveResponse",
    "InventoryEditResponse",
    "InventoryEndResponse",
    "InventoryItemRead",
    "InventoryPage",
    "InventoryState",
    "InventorySyncResponse",
    "InventoryUpdate",
]

