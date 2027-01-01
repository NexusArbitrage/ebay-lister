"""The inventory tab's local read/write surface (list, edit, end a listing).

Three responsibilities, and nothing else:

* **Reading** — :func:`list_inventory` returns every product with the state its eBay offer
  implies, its margin under the stored UK assumptions, plus the KPI counts. One scan of
  ``products`` + ``product_listings`` feeds the table, the KPIs and the detail drawer, so the
  state rule lives in exactly one function (:func:`inventory_state`) instead of being re-derived
  in SQL, in the drawer and in the tests.
* **Editing** — :func:`update_listing_details` splits a patch into *price/quantity*, *content*
  and *local* fields and spends the smallest number of eBay calls that is still correct:

  - price and/or quantity only → **one** ``bulkUpdatePriceQuantity`` (a quantity edit carries
    both ``shipToLocationAvailability.quantity`` for the inventory item and
    ``offers[].availableQuantity`` for the offer, because eBay keeps the count in two places
    and a sync reconciles them with ``min``);
  - title/description/condition/category/brand/mpn/item specifics → ``createOrReplaceInventoryItem``
    + ``updateOffer`` (the offer body carries ``listingDescription`` because eBay replaces it
    wholesale);
  - a COGS or postage estimate (local money eBay never sees) → **no** call at all;
  - a product that is not live on eBay → no eBay call at all.

  eBay is written **first** and the local rows second: a rejected edit must not leave the
  database claiming something eBay refused.
* **Ending** — :func:`end_listing` withdraws the offer (one call) and moves the product to
  ``ENDED`` with an audit row. :func:`reopen_listing` is its inverse and spends **no** call: the
  withdrawn offer is still on eBay, so a reopened product only has to go back through review
  (``ENDED → DRAFT``) before the normal publish run re-uses that same offer.

The scan is bounded by :data:`MAX_SCAN_ROWS`. That is a deliberate trade: the state is derived
from two tables (never from SQL arithmetic), and a personal eBay account is far smaller than the
cap.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, ExternalServiceError, ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import AdStatus, OfferStatus, ProductStatus, StatusActor
from app.models.ebay import ProductListing
from app.models.product import Product
from app.schemas.inventory import InventoryAdRead, InventoryCounts, InventoryUpdate
from app.schemas.pricing import MarginSummaryRead
from app.services import (
    approval_service,
    bin_service,
    listing_rules,
    listing_service,
    pricing,
    settings_service,
)
from app.services.ebay import inventory, mapper, metadata, offers, taxonomy
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayError
from app.services.pricing import (
    AD_RATE_OUT_OF_RANGE_CODE,
    ad_rate_pct_error,
    normalise_ad_rate_pct,
)

logger = get_logger("inventory")

#: ``LIVE`` = published and in stock, ``OUT_OF_STOCK`` = published at 0 units. Everything else
#: is ``ENDED``/``SOLD``, or a product eBay has never seen (``NOT_LISTED``).
InventoryState = Literal["LIVE", "OUT_OF_STOCK", "ENDED", "SOLD", "NOT_LISTED"]

STATE_LIVE: Final = "LIVE"
STATE_OUT_OF_STOCK: Final = "OUT_OF_STOCK"
STATE_ENDED: Final = "ENDED"
STATE_SOLD: Final = "SOLD"
STATE_NOT_LISTED: Final = "NOT_LISTED"

INVENTORY_STATES: Final = (
    STATE_LIVE,
    STATE_OUT_OF_STOCK,
    STATE_ENDED,
    STATE_SOLD,
    STATE_NOT_LISTED,
)

DEFAULT_PAGE_SIZE: Final = 25
MAX_PAGE_SIZE: Final = listing_service.MAX_PAGE_SIZE

#: Rows one scan may load (the state is derived in Python, so this bounds the work).
MAX_SCAN_ROWS: Final = 5_000

#: Fields that need an eBay *content* write (inventory item + offer).
CONTENT_FIELDS: Final = (
    "title",
    "description",
    "condition_code",
    "condition_description",
    "category_id",
    "category_name",
    "category_path",
    "brand",
    "product_code",
    "item_specifics",
    # Postage rides on the offer's ``listingPolicies``, so a preset change is a content write:
    # ``_push_content`` rebuilds the offer, and the mapper resolves the new policy from the
    # freshly-set attribute (see ``mapper.resolve_policies(..., product=product)``).
    "postage_preset",
    "fulfillment_policy_id",
)

#: Fields that only need ``bulkUpdatePriceQuantity``.
PRICING_FIELDS: Final = ("price_cents", "quantity")

#: Local-only fields: stored, never sent to eBay (a shelf label, the two money fields and the
#: Promoted Listings rate are the owner's records, not listing data). A COGS-only patch
#: therefore costs **0** eBay calls — and so does an ad-rate edit: a live ad is changed only
#: by the explicit counted Apply/Remove actions.
LOCAL_FIELDS: Final = ("storage_bin", "cost_cents", "postage_cost_cents", "ad_rate_pct")

#: The category pick, cleared together when a reopen asks the AI to re-ground the category.
#: ``category_source`` goes with it so the next run is allowed to assign one again.
REOPEN_CATEGORY_FIELDS: Final = (
    "category_id",
    "category_name",
    "category_path",
    "category_candidates",
    "category_source",
)

#: Accepted ``sort`` values for ``GET /api/v1/inventory``.
SORT_KEYS: Final = (
    "updated",
    "newest",
    "oldest",
    "title",
    "price",
    "quantity",
    "sku",
    "bin",
    "stale",
)
DEFAULT_SORT: Final = "updated"

#: Product statuses whose listing may be *resumed* by a refresh: ``PUBLISHED`` covers a live
#: listing and a run that crashed after the withdraw, ``ENDED`` covers a previous refresh whose
#: republish failed. Both carry an offer in ``CREATED`` state, so the next refresh finishes at
#: Stage 2 without spending another withdraw call.
REFRESHABLE_RESUME_STATUSES: Final = frozenset({ProductStatus.PUBLISHED, ProductStatus.ENDED})

NO_CHANGES_CODE = "INVENTORY_NO_CHANGES"
NO_OFFER_CODE = "NO_EBAY_OFFER"
ALREADY_ENDED_CODE = "LISTING_ALREADY_ENDED"
NOT_ENDED_CODE = "LISTING_NOT_ENDED"
LISTING_SOLD_CODE = "LISTING_SOLD"
PRICE_REQUIRED_CODE = "PRICE_REQUIRED"
PRICE_QUANTITY_REJECTED_CODE = "EBAY_PRICE_QUANTITY_REJECTED"


# --------------------------------------------------------------------------- #
# Result shapes
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class InventoryRow:
    """One product with the listing row that describes its eBay state."""

    product: Product
    listing: ProductListing | None

    @property
    def state(self) -> InventoryState:
        return inventory_state(self.product, self.listing)

    @property
    def offer_id(self) -> str:
        return str(self.listing.ebay_offer_id or "").strip() if self.listing else ""

    @property
    def quantity(self) -> int:
        """The listing's remaining units when eBay told us, else the product's own count."""
        if self.listing is not None and self.listing.quantity is not None:
            return int(self.listing.quantity)
        return int(self.product.quantity or 0)

    @property
    def stale_since(self) -> datetime | None:
        """Day-0 of the stale clock (see :func:`stale_since`)."""
        return stale_since(self.product, self.listing)

    @property
    def stale_days(self) -> int | None:
        """Whole days since the stale clock (see :func:`stale_age_days`)."""
        return stale_age_days(self)

    @property
    def refresh_pending(self) -> bool:
        """``True`` when a refresh withdrew the offer and never republished (see the helper)."""
        return refresh_pending(self.product, self.listing)

    @property
    def drift_fields(self) -> list[str]:
        """Seller Hub content fields that no longer match eBay (empty when in step)."""
        if self.listing is None:
            return []
        raw = self.listing.drift_fields
        return [str(field) for field in raw] if isinstance(raw, list) else []

    @property
    def has_drift(self) -> bool:
        return bool(self.drift_fields)

    @property
    def missing_on_ebay_at(self) -> datetime | None:
        return self.listing.missing_on_ebay_at if self.listing is not None else None

    @property
    def missing_on_ebay(self) -> bool:
        return self.missing_on_ebay_at is not None


@dataclass(frozen=True, slots=True)
class InventoryEditOutcome:
    """What one ``PATCH`` did, including the calls it spent (the UI shows the number)."""

    row: InventoryRow
    ebay_calls: int = 0
    price_quantity_updated: bool = False
    details_updated: bool = False
    offer_id: str = ""
    warnings: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class InventoryEndOutcome:
    """Result of ending a listing: the refreshed row and the withdrawn ``listingId``."""

    row: InventoryRow
    ebay_calls: int = 0
    listing_id: str = ""


@dataclass(frozen=True, slots=True)
class InventoryReopenOutcome:
    """Result of reopening an ended listing for a fresh publish (0 eBay calls)."""

    row: InventoryRow
    #: The dead listing id archived into ``previous_listing_id`` (empty when there was none).
    previous_listing_id: str = ""
    #: ``True`` when the category pick was cleared so the next AI run can re-ground it.
    category_reset: bool = False


# --------------------------------------------------------------------------- #
# Reading
# --------------------------------------------------------------------------- #
def inventory_state(product: Product, listing: ProductListing | None) -> InventoryState:
    """The single rule that turns a product + listing pair into a table state.

    Out-of-stock is **derived**, never stored: eBay keeps the offer published while the
    quantity counts down, so ``PUBLISHED`` + ``0`` is a live listing nobody can buy — which is
    exactly the difference the operator needs to see.
    """
    if listing is None:
        return STATE_SOLD if product.status is ProductStatus.SOLD else STATE_NOT_LISTED
    if listing.offer_status is OfferStatus.SOLD:
        return STATE_SOLD
    if listing.offer_status is OfferStatus.ENDED:
        return STATE_ENDED
    if listing.offer_status is OfferStatus.PUBLISHED:
        quantity = listing.quantity if listing.quantity is not None else product.quantity
        return STATE_OUT_OF_STOCK if int(quantity or 0) <= 0 else STATE_LIVE
    return STATE_NOT_LISTED


def refresh_pending(product: Product, listing: ProductListing | None) -> bool:
    """``True`` when a stock refresh was started and never finished for this product.

    The marker is the listing's offer status: Stage 1 of a refresh (the withdraw) moves it to
    ``CREATED`` and clears the dead ``ebay_listing_id``; only Stage 3 (publish) moves it back to
    ``PUBLISHED``. So a ``CREATED`` offer on a ``PUBLISHED`` product is a crash between those
    stages, and on an ``ENDED`` product it is a republish that failed after the withdraw — the
    next refresh resumes at Stage 2 with no withdraw call. The inventory row surfaces this as
    ``refresh_pending`` so the stranded items are one click away from being finished.
    """
    return (
        listing is not None
        and listing.offer_status is OfferStatus.CREATED
        and bool(str(listing.ebay_offer_id or "").strip())
        and product.status in REFRESHABLE_RESUME_STATUSES
    )


def stale_since(product: Product, listing: ProductListing | None) -> datetime | None:
    """Day-0 of the stale clock: ``COALESCE(refreshed_at, published_at)``.

    A listing that has been refreshed ages from its refresh; one that never has ages from its
    first publish. ``listing.listed_at`` is the last-resort fallback for a row a sync found
    without a ``published_at``, so a listing that exists is never "not stale" by accident.
    """
    moment = product.refreshed_at or product.published_at
    if moment is None and listing is not None:
        moment = listing.listed_at
    return moment


def stale_age_days(row: InventoryRow, *, now: datetime | None = None) -> int | None:
    """Whole days since :func:`stale_since`, or ``None`` for a row that was never listed."""
    since = stale_since(row.product, row.listing)
    if since is None:
        return None
    return max(0, ((now or utcnow()) - since).days)


def stale_sort_key(row: InventoryRow) -> tuple[bool, datetime]:
    """Stalest first; a row with no stale clock sorts last (``(True, datetime.max)``)."""
    since = stale_since(row.product, row.listing)
    return (since is None, since or datetime.max)


def margin_breakdowns(
    db: Session, rows: Sequence[InventoryRow]
) -> list[pricing.MarginBreakdown]:
    """Each row's margin under the stored assumptions (pure arithmetic, 0 eBay calls).

    One settings read covers the whole page: the fee rules and the account default parcel class
    are resolved once, then every row is priced with
    :func:`app.services.pricing.compute_margin`. A row whose owner has not typed a cost comes
    back with ``net_profit_cents is None`` — never with the price treated as pure profit.
    """
    defaults = pricing.margin_defaults(db)
    default_preset = pricing.default_preset_name(db)
    return [
        pricing.compute_margin(
            row.product.price_cents,
            cost_cents=row.product.cost_cents,
            postage_cost_cents=row.product.postage_cost_cents,
            postage_preset=row.product.postage_preset or default_preset,
            ad_rate_pct=row.product.ad_rate_pct,
            defaults=defaults,
        )
        for row in rows
    ]


def ad_reads(db: Session, rows: Sequence[InventoryRow]) -> list[InventoryAdRead]:
    """Each row's Promoted Listings state, aligned with ``rows`` (0 eBay calls).

    One settings read covers the page: the account default is resolved once, then each row's
    override (``None`` = default, ``0`` = opt-out) is turned into the effective rate an Apply
    would send alongside what eBay last confirmed on ``product_listings``.
    """
    account_default = pricing.margin_defaults(db)["ad_rate_percent"]
    reads: list[InventoryAdRead] = []
    for row in rows:
        product = row.product
        listing = row.listing
        reads.append(
            InventoryAdRead(
                ad_rate_pct=product.ad_rate_pct,
                effective_ad_rate_pct=pricing.effective_ad_rate_pct(
                    product.ad_rate_pct, account_default
                ),
                ad_id=listing.ad_id if listing is not None else None,
                ad_status=listing.ad_status if listing is not None else None,
                live_ad_rate_pct=listing.ad_rate_pct if listing is not None else None,
            )
        )
    return reads


@dataclass(frozen=True, slots=True)
class InventoryPageRows:
    """One page of the table: its rows, their margins (aligned), the total and the KPI counts."""

    rows: list[InventoryRow]
    margins: list[pricing.MarginBreakdown]
    total: int
    counts: InventoryCounts


def list_inventory(
    db: Session,
    *,
    q: str | None = None,
    state: str | None = None,
    storage_bin: str | None = None,
    has_bin: bool | None = None,
    stale_days: int | None = None,
    has_drift: bool | None = None,
    sort: str = DEFAULT_SORT,
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    marketplace_id: str | None = None,
) -> InventoryPageRows:
    """The inventory table: matching rows, their margins, the unpaginated total and the KPIs.

    ``stale_days`` is a server-side filter, not a client-side one: the table is paginated, so
    filtering in the browser would hide most stale stock on page two onwards.
    """
    page, page_size = _normalise_pagination(page, page_size)
    rows = scan_rows(db, _marketplace(marketplace_id))
    margins = margin_breakdowns(db, rows)
    counts = _counts(rows, margin=pricing.summarise_margins(margins))
    matching = [
        row
        for row in rows
        if _matches(
            row,
            q=q,
            state=state,
            storage_bin=storage_bin,
            has_bin=has_bin,
            stale_days=stale_days,
            has_drift=has_drift,
        )
    ]
    ordered = _sorted(matching, sort)
    start = (page - 1) * page_size
    window = ordered[start : start + page_size]

    # Keep each margin with its row through filtering and sorting, without pricing twice.
    by_product = {row.product.id: margin for row, margin in zip(rows, margins, strict=True)}
    return InventoryPageRows(
        rows=window,
        margins=[by_product[row.product.id] for row in window],
        total=len(ordered),
        counts=counts,
    )


def inventory_counts(db: Session, *, marketplace_id: str | None = None) -> InventoryCounts:
    """Just the KPI numbers (one scan, no filtering)."""
    rows = scan_rows(db, _marketplace(marketplace_id))
    return _counts(rows, margin=pricing.summarise_margins(margin_breakdowns(db, rows)))


def get_inventory_row(
    db: Session, product_id: int, *, marketplace_id: str | None = None
) -> InventoryRow:
    """One product's inventory row (``404`` when it does not exist)."""
    product = listing_service.get_product(db, product_id)
    listing = best_listing(_listings_for(db, product.id), _marketplace(marketplace_id))
    return InventoryRow(product=product, listing=listing)


def _marketplace(marketplace_id: str | None) -> str:
    return (marketplace_id or get_settings().ebay_marketplace_id).strip().upper()


def scan_rows(db: Session, marketplace_id: str) -> list[InventoryRow]:
    """Every non-archived product with its listing row, in two queries."""
    products = list(
        db.scalars(
            select(Product)
            .where(Product.status != ProductStatus.ARCHIVED)
            .order_by(Product.id)
            .limit(MAX_SCAN_ROWS)
        )
    )
    if not products:
        return []
    listings: dict[int, list[ProductListing]] = {}
    for listing in db.scalars(
        select(ProductListing)
        .where(ProductListing.product_id.in_([product.id for product in products]))
        .order_by(ProductListing.id.desc())
    ):
        listings.setdefault(listing.product_id, []).append(listing)
    return [
        InventoryRow(
            product=product,
            listing=best_listing(listings.get(product.id, []), marketplace_id),
        )
        for product in products
    ]


def _listings_for(db: Session, product_id: int) -> list[ProductListing]:
    """This product's listing rows, newest first."""
    return list(
        db.scalars(
            select(ProductListing)
            .where(ProductListing.product_id == product_id)
            .order_by(ProductListing.id.desc())
        )
    )


def best_listing(rows: list[ProductListing], marketplace_id: str) -> ProductListing | None:
    """The row for the configured marketplace, else the newest one (a relist keeps old rows)."""
    for row in rows:
        if (row.marketplace_id or "").strip().upper() == marketplace_id:
            return row
    return rows[0] if rows else None


def _counts(rows: list[InventoryRow], *, margin: pricing.MarginSummary) -> InventoryCounts:
    tally = {state: 0 for state in INVENTORY_STATES}
    for row in rows:
        tally[row.state] += 1
    return InventoryCounts(
        total=len(rows),
        live=tally[STATE_LIVE],
        out_of_stock=tally[STATE_OUT_OF_STOCK],
        ended=tally[STATE_ENDED],
        sold=tally[STATE_SOLD],
        not_listed=tally[STATE_NOT_LISTED],
        with_drift=sum(1 for row in rows if row.has_drift),
        missing_on_ebay=sum(1 for row in rows if row.missing_on_ebay),
        margin=MarginSummaryRead.model_validate(margin),
    )


def _matches(
    row: InventoryRow,
    *,
    q: str | None,
    state: str | None,
    storage_bin: str | None = None,
    has_bin: bool | None = None,
    stale_days: int | None = None,
    has_drift: bool | None = None,
) -> bool:
    """State, bin, staleness and drift filters plus a search over the fields an operator scans."""
    if state and state != "ALL" and row.state != state:
        return False
    if has_drift is True and not row.has_drift:
        return False
    if has_drift is False and row.has_drift:
        return False
    if stale_days is not None:
        # ``LIVE`` only — an ended or out-of-stock row is not stock a refresh would act on
        # (``plan_refresh`` skips zero-quantity items), so the 30/60/90-day chips must not
        # promise work the batch would then refuse.
        if row.state != STATE_LIVE:
            return False
        age = stale_age_days(row)
        if age is None or age < int(stale_days):
            return False
    # Normalise both sides: legacy rows (" bin-1 ") equal a "BIN-1" filter, and a
    # whitespace-only label counts as unassigned (same rule as the schema normaliser).
    row_bin = bin_service.normalise_bin_value(row.product.storage_bin)
    target_bin = bin_service.normalise_bin_value(storage_bin)
    if target_bin is not None and row_bin != target_bin:
        return False
    if has_bin is True and row_bin is None:
        return False
    if has_bin is False and row_bin is not None:
        return False
    needle = (q or "").strip().lower()
    if not needle:
        return True
    product = row.product
    haystack = (
        product.sku_code,
        product.title,
        product.brand,
        product.product_code,
        product.storage_bin,
        product.category_name,
        row.offer_id,
        row.listing.ebay_listing_id if row.listing else "",
    )
    return any(needle in str(value or "").lower() for value in haystack)


def _sorted(rows: list[InventoryRow], sort: str) -> list[InventoryRow]:
    """Apply one of :data:`SORT_KEYS`; an unknown key is a field-mapped ``422``."""
    if sort not in SORT_KEYS:
        raise ValidationAppError(
            f"'{sort}' is not a supported inventory sort.",
            code="INVALID_SORT",
            details={"sort": sort, "allowed": list(SORT_KEYS)},
        )
    key, reverse = _SORT_KEYS[sort]
    return sorted(rows, key=key, reverse=reverse)


def _quantity_sort(row: InventoryRow) -> int:
    return row.quantity


def _price_sort(row: InventoryRow) -> int:
    price = row.product.price_cents
    return -1 if price is None else int(price)


def _last_sync(row: InventoryRow) -> Any:
    synced = row.listing.last_synced_at if row.listing else None
    return synced or row.product.updated_at


#: ``sort`` → ``(key function, descending?)``. The two-tuple keeps the dispatch table readable.
_SORT_KEYS: dict[str, tuple[Callable[[InventoryRow], Any], bool]] = {
    "updated": (_last_sync, True),
    "newest": (lambda row: row.product.created_at, True),
    "oldest": (lambda row: row.product.created_at, False),
    "title": (lambda row: str(row.product.title or "").lower(), False),
    "price": (_price_sort, False),
    "quantity": (_quantity_sort, False),
    "sku": (lambda row: row.product.sku_code, False),
    # Natural shelf order: "A-2" before "A-10", with unassigned bins last.
    "bin": (lambda row: bin_service.bin_sort_key(row.product.storage_bin), False),
    # Stalest first: the oldest stale clock sorts to the top, unlisted rows last.
    "stale": (stale_sort_key, False),
}


def _normalise_pagination(page: int, page_size: int) -> tuple[int, int]:
    return max(1, int(page)), min(max(1, int(page_size)), MAX_PAGE_SIZE)


# --------------------------------------------------------------------------- #
# Writing: full listing details and inline price/quantity
# --------------------------------------------------------------------------- #
def update_listing_details(
    db: Session,
    product_id: int,
    patch: InventoryUpdate,
    *,
    client: EbayClient,
    settings: Settings | None = None,
) -> InventoryEditOutcome:
    """Apply an inventory edit, spending the fewest eBay calls that are still correct.

    The split is the point: ``bulkUpdatePriceQuantity`` is *one* call and covers the inline
    price/quantity cells, while a copy change has to rewrite the inventory item **and** the
    offer (``updateOffer`` replaces the whole offer, which is why the body carries
    ``listingDescription`` again). That one call writes a quantity to *both* resources eBay
    holds it on (see :func:`_push_price_quantity`), so the count the sync reads back is the
    count the drawer just saved. A product that is not live on eBay costs nothing.
    """
    resolved = settings or get_settings()
    row = get_inventory_row(db, product_id, marketplace_id=resolved.ebay_marketplace_id)
    changes = _clean_changes(patch)
    if "ad_rate_pct" in changes:
        # Promoted Listings bounds are checked before anything is stored (local only: 0 calls).
        rate_error = ad_rate_pct_error(changes["ad_rate_pct"])
        if rate_error is not None:
            raise ValidationAppError(
                "The Promoted Listings ad rate is out of range.",
                code=AD_RATE_OUT_OF_RANGE_CODE,
                details={"product_id": product_id, "fields": {"ad_rate_pct": rate_error}},
            )
        changes["ad_rate_pct"] = normalise_ad_rate_pct(changes["ad_rate_pct"])
    content = {key: value for key, value in changes.items() if key in CONTENT_FIELDS}
    pricing = {key: value for key, value in changes.items() if key in PRICING_FIELDS}
    local = {key: value for key, value in changes.items() if key in LOCAL_FIELDS}
    # A category picked in the drawer is the owner's decision, never an AI guess: record that so
    # grounding never overwrites it (``assign_category`` refuses a manual pick). Only a *real*
    # change counts — a stale form re-sending the same id is not a manual re-pick. A cleared
    # category becomes auto-assignable again, exactly as the review form does it.
    if "category_id" in content and str(content["category_id"] or "").strip() != str(
        row.product.category_id or ""
    ).strip():
        changes["category_source"] = "manual" if content["category_id"] else None
    warnings: list[str] = []

    # A cleared price cannot be sent to eBay (`price.value` is required), so it is treated as
    # "no price change" instead of silently zeroing a live listing.
    if "price_cents" in pricing and pricing["price_cents"] is None:
        pricing.pop("price_cents")
        warnings.append("A listing price is required, so the blank price was ignored.")

    if not content and not pricing and not local:
        raise ValidationAppError(
            "This edit changes nothing that can be stored.",
            code=NO_CHANGES_CODE,
            details={"product_id": product_id},
        )

    live = _is_live(row)
    calls_before = client.tracker.api_calls
    # A parcel class is validated before it is stored: the drawer's dropdown only offers
    # configured presets, but a stale form (the owner deleted the preset in Settings) must get
    # the same field-mapped 422 here as it would at publish time on a not-live product.
    if "postage_preset" in content:
        mapper.validate_postage_preset(db, content["postage_preset"])

    # Copy guardrails run before anything is applied. A live edit is never silently rewritten:
    # the operator gets the offending term back, field-mapped, and can fix the input. The bare
    # product-code footer is derived data, so it is the one thing kept in sync automatically.
    rules = settings_service.seo_rules(db)
    if content:
        previous_code = row.product.product_code
        effective_description = content.get("description", row.product.description)
        new_code = content.get("product_code", previous_code)
        body = "" if effective_description is None else str(effective_description)
        if body.strip() and (
            "description" in content or "product_code" in content
        ):
            synced = listing_rules.sync_product_code(
                body,
                previous_code,
                new_code,
                enabled=bool(rules["append_bare_product_code"]),
            )
            content["description"] = synced
            changes["description"] = synced

        copy_errors = listing_rules.listing_copy_errors(
            title=str(content.get("title", row.product.title) or ""),
            description=str(content.get("description", row.product.description) or ""),
            brand=content.get("brand", row.product.brand),
            item_specifics=content.get("item_specifics", row.product.item_specifics),
            seo_rules=rules,
            notes=row.product.notes,
            product_code=content.get("product_code", row.product.product_code),
            category_name=content.get("category_name", row.product.category_name),
        )
        if copy_errors:
            raise ValidationAppError(
                "Fix the highlighted listing copy before saving.",
                code=listing_rules.LISTING_COPY_INVALID_CODE,
                details={"product_id": product_id, "fields": copy_errors},
            )

    # The category's aspect rules are checked *before* the edit lands on the ORM object: a
    # rejected value must not survive in the session for the route to commit. The check is local
    # (the aspects are cached) and only applies to the copy fields that feed the payload.
    aspects_error = (
        approval_service.check_item_specifics(db, row.product, changes=content)
        if content
        else None
    )
    if aspects_error is not None:
        raise ValidationAppError(
            aspects_error,
            code=approval_service.ASPECTS_INVALID_CODE,
            details={
                "product_id": product_id,
                "fields": {"item_specifics": aspects_error},
            },
        )

    # The payload builders read the ORM object, so the edit is applied in memory first and the
    # session is only committed by the route once eBay has accepted it.
    _apply_changes(row.product, changes)

    # A COGS/bin edit has nothing eBay-bound in it, so a live listing costs **0** calls — the
    # same path a draft takes, minus the "saved locally only" warning (nothing was withheld).
    if live and (content or pricing):
        try:
            if content:
                _push_content(db, client, row.product, row.offer_id, resolved)
            else:
                _push_price_quantity(client, row.product, row.offer_id, pricing, resolved)
        except EbayError:
            # eBay refused: drop the in-memory edit so the session cannot persist it.
            db.rollback()
            raise
    elif not live and (content or pricing):
        # Only an eBay-bound edit can be "saved locally only": a COGS or a storage bin was
        # never going to reach eBay, so warning about it would be noise on every save.
        warnings.append(
            "This product has no live eBay listing, so the change was saved locally only."
        )

    _mirror_listing(row, content=content, pricing=pricing)
    return InventoryEditOutcome(
        row=row,
        ebay_calls=client.tracker.api_calls - calls_before,
        price_quantity_updated=bool(pricing),
        details_updated=bool(content),
        offer_id=row.offer_id,
        warnings=tuple(warnings),
    )


def end_listing(
    db: Session,
    product_id: int,
    *,
    client: EbayClient,
    settings: Settings | None = None,
    reason: str | None = None,
) -> InventoryEndOutcome:
    """End a live listing: withdraw the offer (1 call), then record the outcome locally."""
    resolved = settings or get_settings()
    row = get_inventory_row(db, product_id, marketplace_id=resolved.ebay_marketplace_id)
    listing = row.listing
    if listing is None or not row.offer_id:
        raise ConflictError(
            "This product has no eBay offer to end.",
            code=NO_OFFER_CODE,
            details={"product_id": product_id},
        )
    if listing.offer_status is OfferStatus.ENDED:
        raise ConflictError(
            "This listing is already ended.",
            code=ALREADY_ENDED_CODE,
            details={"product_id": product_id, "offer_id": row.offer_id},
        )
    if listing.offer_status is OfferStatus.SOLD:
        raise ConflictError(
            "This item sold, so its offer cannot be ended.",
            code=LISTING_SOLD_CODE,
            details={"product_id": product_id, "offer_id": row.offer_id},
        )

    calls_before = client.tracker.api_calls
    payload = offers.withdraw_offer(client, row.offer_id)
    now = utcnow()
    listing.offer_status = OfferStatus.ENDED
    listing.ended_at = now
    listing.last_synced_at = now
    listing.last_sync_error = None
    listing.updated_at = now
    withdrawn = str(payload.get("listingId") or "").strip()
    if withdrawn:
        listing.ebay_listing_id = withdrawn

    if row.product.status is not ProductStatus.ENDED:
        approval_service.record_status(
            db,
            row.product,
            ProductStatus.ENDED,
            reason=reason or "Ended from the inventory tab",
        )
        row.product.ended_at = now

    return InventoryEndOutcome(
        row=row,
        ebay_calls=client.tracker.api_calls - calls_before,
        listing_id=withdrawn or (listing.ebay_listing_id or ""),
    )


def reopen_listing(
    db: Session,
    product_id: int,
    *,
    reason: str | None = None,
    reset_category: bool = False,
    settings: Settings | None = None,
) -> InventoryReopenOutcome:
    """Reopen an ``ENDED`` listing as a ``DRAFT`` so it can be revised and published again.

    Ending a listing **withdraws** its offer; eBay keeps the offer itself, which is why the
    revival is a re-publish of that same offer and costs **0 calls** here:

    * the offer id stays on the product, so the next publish run ``PUT``s it instead of
      spending a create call (a create on a withdrawn SKU answers ``25002``);
    * the dead listing id is archived into ``previous_listing_id`` and cleared, exactly as a
      sync-detected end does — the republish will produce a *new* listing id;
    * the ledger row goes back to ``CREATED`` with its error, drift, "missing on eBay" and ad
      state cleared, so nothing describes a listing that is about to be replaced;
    * the product goes ``ENDED → DRAFT`` through :func:`approval_service.record_status`, so the
      item re-enters the review queue and the publish run accepts it again.

    ``reset_category=True`` also clears the category pick (id, name, path, cached candidates and
    its ``manual`` source) so the next AI run re-grounds the category from the photos rather
    than trusting a pick that was made for the previous listing.

    Only ``ENDED`` may be reopened: a live listing has a different path (End & recreate), and a
    sold one must not be republished. Every other status is a ``409``.
    """
    resolved = settings or get_settings()
    row = get_inventory_row(db, product_id, marketplace_id=resolved.ebay_marketplace_id)
    product = row.product
    listing = row.listing
    if product.status is not ProductStatus.ENDED:
        raise ConflictError(
            f"Product {product.id} is {product.status.value}; "
            "only an ended listing can be reopened.",
            code=NOT_ENDED_CODE,
            details={
                "product_id": product.id,
                "status": product.status.value,
                "state": row.state,
                "expected": ProductStatus.ENDED.value,
            },
        )

    now = utcnow()
    dead_id = str(product.ebay_listing_id or "").strip()
    if not dead_id and listing is not None:
        dead_id = str(listing.ebay_listing_id or "").strip()
    if dead_id:
        product.previous_listing_id = dead_id
    product.ebay_listing_id = None
    # ``product.ebay_offer_id`` is deliberately kept: the withdraw left the offer alive on eBay,
    # and the publisher re-uses that id (see the docstring above).
    product.ended_at = None

    if listing is not None:
        listing.offer_status = OfferStatus.CREATED
        listing.ebay_listing_id = None
        listing.last_sync_error = None
        listing.missing_on_ebay_at = None
        listing.drift_fields = None
        listing.drift_detected_at = None
        # Withdrawing a listing ends the ad behind it; a stale ACTIVE badge must not survive.
        if listing.ad_id or listing.ad_status in (AdStatus.ACTIVE, AdStatus.PAUSED):
            listing.ad_id = None
            listing.ad_status = AdStatus.ENDED
        # ``listing.ended_at`` is kept on purpose: it is when the *previous* listing ended, and
        # the publish run clears it once the new listing is live.
        listing.updated_at = now

    if reset_category:
        for attribute in REOPEN_CATEGORY_FIELDS:
            setattr(product, attribute, None)

    product.updated_at = now
    approval_service.record_status(
        db,
        product,
        ProductStatus.DRAFT,
        reason=reason or "Reopened from the inventory tab for a fresh publish",
        actor=StatusActor.USER,
    )
    return InventoryReopenOutcome(
        row=row,
        previous_listing_id=dead_id,
        category_reset=reset_category,
    )


# --------------------------------------------------------------------------- #
# Write helpers
# --------------------------------------------------------------------------- #
def _is_live(row: InventoryRow) -> bool:
    """``True`` when eBay holds a *published* offer for this product."""
    listing = row.listing
    return (
        listing is not None
        and listing.offer_status is OfferStatus.PUBLISHED
        and bool(row.offer_id)
    )


def _clean_changes(patch: InventoryUpdate) -> dict[str, Any]:
    """Only the fields a caller sent, with item specifics cleaned like the review queue does."""
    changes = patch.changes()
    if "item_specifics" in changes:
        changes["item_specifics"] = listing_service.clean_item_specifics(
            changes["item_specifics"]
        )
    return changes


def _apply_changes(product: Product, changes: dict[str, Any]) -> None:
    """Write the patch onto the ORM object (committed by the route, not here)."""
    for attribute, value in changes.items():
        setattr(product, attribute, value)
    product.updated_at = utcnow()


def _mirror_listing(
    row: InventoryRow, *, content: dict[str, Any], pricing: dict[str, Any]
) -> None:
    """Keep the ledger row in step with the values the operator just saved."""
    listing = row.listing
    if listing is None:
        return
    if "quantity" in pricing:
        listing.quantity = int(row.product.quantity or 0)
    if "price_cents" in pricing:
        listing.price_cents = row.product.price_cents
    if content or pricing:
        listing.last_sync_error = None
    listing.updated_at = utcnow()


def _push_content(
    db: Session,
    client: EbayClient,
    product: Product,
    offer_id: str,
    settings: Settings,
) -> None:
    """Two calls: replace the inventory item, then replace the offer behind the listing.

    The inventory item carries title/description/condition/aspects/quantity; the offer carries
    the price, category, policies and its own ``listingDescription`` — ``updateOffer`` is a full
    replace, so omitting a field would clear it on eBay's side.

    Both payloads are built with ``min_quantity=0``: this is a *replacement* of a listing that
    is already live, so a product sitting at 0 must stay sold out. The publish path keeps its
    floor of 1 — a brand-new listing needs a positive count to go live at all.
    """
    urls = mapper.image_urls(listing_service.active_photos(db, product), settings)
    item = mapper.build_inventory_item_payload(
        product,
        urls,
        settings=settings,
        aspect_constraints=taxonomy.constraints_for(db, product.category_id or ""),
        conditions=metadata.load_conditions(
            db, settings.ebay_marketplace_id, product.category_id or ""
        ),
        min_quantity=0,
    )
    inventory.create_or_replace_inventory_item(client, item)

    # The item's own postage override (preset or pinned policy) is applied here, so editing a
    # listing's postage takes effect on eBay without a full re-publish.
    policies = mapper.resolve_policies(db, settings, product=product)
    offer = mapper.build_offer_payload(product, policies, settings=settings, min_quantity=0)
    offers.update_offer(client, offer_id, offer)


def _push_price_quantity(
    client: EbayClient,
    product: Product,
    offer_id: str,
    pricing: dict[str, Any],
    settings: Settings,
) -> None:
    """One call: ``bulkUpdatePriceQuantity``, writing stock to *both* places eBay keeps it.

    A quantity edit sends the count twice on purpose:

    * ``shipToLocationAvailability.quantity`` on the request — the **inventory item**, the
      documented home of the count and the value a catalogue sync reads back;
    * ``availableQuantity`` on the offer — the count the offer itself sells against.

    Sending only the offer (which is what this call used to do) left the item at its old count:
    eBay's listing stayed wrong, the drawer still said "updated", and the next sync's
    ``min(item, offer)`` reconciliation (``inventory_sync._ebay_quantity``) applied the stale
    item value, silently reverting the edit. Sending only the item would cap a fresh listing's
    offer at 1 by the same rule, so both go in the same call. A price-only edit carries neither.
    """
    entry: dict[str, Any] = {"offerId": offer_id}
    request: dict[str, Any] = {"sku": product.sku_code}
    if "price_cents" in pricing:
        price = int(product.price_cents or 0)
        if price <= 0:
            raise ValidationAppError(
                "A listing price must be greater than zero.",
                code=PRICE_REQUIRED_CODE,
                details={"fields": {"price_cents": "Enter a price above zero."}},
            )
        entry["price"] = {
            "value": mapper.money_value(price),
            "currency": mapper.offer_currency(product, settings),
        }
    if "quantity" in pricing:
        quantity = max(0, int(product.quantity or 0))
        entry["availableQuantity"] = quantity
        request["shipToLocationAvailability"] = {"quantity": quantity}
    if len(entry) == 1:
        raise ValidationAppError(
            "There is nothing to send to eBay.",
            code=NO_CHANGES_CODE,
            details={"sku_code": product.sku_code},
        )

    request["offers"] = [entry]
    responses = inventory.bulk_update_price_quantity(client, [request])
    failures = [result for response in responses for result in response.failed]
    if failures:
        raise ExternalServiceError(
            "eBay rejected the price/quantity update.",
            code=PRICE_QUANTITY_REJECTED_CODE,
            details={
                "sku_code": product.sku_code,
                "offer_id": offer_id,
                "errors": [error for result in failures for error in result.errors],
            },
        )


__all__ = [
    "CONTENT_FIELDS",
    "DEFAULT_PAGE_SIZE",
    "DEFAULT_SORT",
    "INVENTORY_STATES",
    "InventoryCounts",
    "InventoryEditOutcome",
    "InventoryEndOutcome",
    "InventoryPageRows",
    "InventoryReopenOutcome",
    "InventoryRow",
    "InventoryState",
    "LOCAL_FIELDS",
    "MAX_PAGE_SIZE",
    "MAX_SCAN_ROWS",
    "PRICING_FIELDS",
    "REFRESHABLE_RESUME_STATUSES",
    "REOPEN_CATEGORY_FIELDS",
    "SORT_KEYS",
    "STATE_ENDED",
    "STATE_LIVE",
    "STATE_NOT_LISTED",
    "STATE_OUT_OF_STOCK",
    "STATE_SOLD",
    "ad_reads",
    "best_listing",
    "end_listing",
    "get_inventory_row",
    "inventory_counts",
    "inventory_state",
    "list_inventory",
    "margin_breakdowns",
    "refresh_pending",
    "reopen_listing",
    "scan_rows",
    "stale_age_days",
    "stale_since",
    "stale_sort_key",
    "update_listing_details",
]


