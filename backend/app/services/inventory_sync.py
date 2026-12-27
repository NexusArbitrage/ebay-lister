"""Inventory synchronisation — pull eBay's Seller Hub state back into our rows.

The publish pipeline is one-way (local → eBay). This module is the other direction, and it is
written around two rules:

* **a sync costs a bounded number of calls, never one per listing per field.** One catalogue
  run is a paged item walk, one offer lookup per *app-linked* SKU and (optionally) a paged
  orders walk; a single-row run is two targeted calls (inventory item + offer lookup).
* **never silently overwrite an operator's work.** Price and quantity are reconciled with a
  3-way merge (``product_listings.price_cents`` / ``quantity`` is the ancestor): an eBay-only
  change is applied, a local-only change is a no-op and a both-sides change is a ``CONFLICT``
  that keeps the local value. Listing copy is flag-only by default (``ebay.sync_policy``), and
  a listing that disappeared from eBay is flagged and only auto-ended after a grace window.

Deliberate details:

* **Protected rows cost 0 calls.** ``STATUS_LOCKED`` (DRAFT/APPROVED/ARCHIVED),
  ``PUBLISH_IN_FLIGHT``, ``REFRESH_PENDING``, ``NOT_LISTED`` and ``NO_SKU`` are checked before
  anything is fetched and reported in ``skipped[]``.
* **``403`` on orders is not a failure.** Reading orders needs ``sell.fulfillment``; without it
  quantity and status still reconcile. ``include_orders=False`` skips the call entirely.
* **One bad SKU never fails the run.** A refused lookup is recorded against the row.
* **A missing number never becomes a zero.** eBay omitting a quantity means "unknown".
* **Externally ended offers do not light up ``refresh_pending``.** A PUBLISHED listing that
  comes back ``UNPUBLISHED`` (or ``listingStatus ENDED/INACTIVE``) is treated as ended on eBay
  and its dead listing id / ad state are archived.
* **Every run is audited.** One ``inventory_sync_runs`` row plus one ``listing_sync_changes``
  row per difference found or resolved.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import (
    OfferStatus,
    ProductStatus,
    StatusActor,
    SyncChangeKind,
    SyncChangeResolution,
    SyncRunStatus,
    SyncScope,
    SyncTrigger,
)
from app.models.dispatch import DispatchUnit
from app.models.ebay import InventorySyncRun, ProductListing
from app.models.product import Product
from app.services import (
    approval_service,
    dispatch_service,
    inventory_service,
    settings_service,
    sync_changes,
)
from app.services.ebay import fulfillment, inventory, offers, publisher
from app.services.ebay.client import EbayClient, format_ebay_errors
from app.services.ebay.errors import EbayApiError, EbayError
from app.services.ebay.mapper import money_to_cents

logger = get_logger("inventory.sync")

#: Why a listing we believed was on eBay came back empty (stored per row, never fatal).
NO_EBAY_RECORD_ERROR = "eBay has neither an inventory item nor an offer for this SKU."

#: How many per-row errors one run reports (the first ones are the interesting ones).
MAX_REPORTED_ERRORS = 10

#: Selected runs (`product_ids`) touch at most this many listings in one request.
MAX_SELECTED_ITEMS = 25

#: eBay ``Offer.status`` → our ``OfferStatus``. ``PUBLISHED_WITH_CHANGES`` is still live:
#: a revised listing that has not been re-published yet. ``UNPUBLISHED`` maps to ``CREATED``
#: for a never-published offer; an already-PUBLISHED listing coming back UNPUBLISHED is
#: handled as an external end before this map is consulted (see ``_apply_product``).
OFFER_STATUS_MAP: dict[str, OfferStatus] = {
    "PUBLISHED": OfferStatus.PUBLISHED,
    "PUBLISHED_WITH_CHANGES": OfferStatus.PUBLISHED,
    "UNPUBLISHED": OfferStatus.CREATED,
    "ENDED": OfferStatus.ENDED,
    "SUSPENDED": OfferStatus.SUSPENDED,
    "OUT_OF_STOCK": OfferStatus.PUBLISHED,
}

#: Product statuses that mean "we believe this is live on eBay".
LIVE_PRODUCT_STATUSES = frozenset(
    {ProductStatus.PUBLISHED, ProductStatus.PUBLISHING, ProductStatus.PUBLISH_FAILED}
)

#: Statuses sync never spends a call on (the operator still owns the draft).
LOCKED_PRODUCT_STATUSES = frozenset(
    {ProductStatus.DRAFT, ProductStatus.APPROVED, ProductStatus.ARCHIVED}
)

#: Why a product was skipped before any eBay call (reported in ``skipped[]``).
SKIP_STATUS_LOCKED: Final = "STATUS_LOCKED"
SKIP_PUBLISH_IN_FLIGHT: Final = "PUBLISH_IN_FLIGHT"
SKIP_REFRESH_PENDING: Final = "REFRESH_PENDING"
SKIP_NOT_LISTED: Final = "NOT_LISTED"
SKIP_NO_SKU: Final = "NO_SKU"

#: eBay listing statuses (``listing.listingStatus``) that mean the listing is gone.
EXTERNALLY_ENDED_LISTING_STATUSES = frozenset({"ENDED", "INACTIVE"})

#: ``listing.listingStatus`` of a published listing whose stock has run out.
LISTING_STATUS_OUT_OF_STOCK: Final = "OUT_OF_STOCK"


@dataclass(frozen=True, slots=True)
class SyncSkip:
    """One in-scope product that cost 0 calls, and the code explaining why."""

    product_id: int
    sku_code: str
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class SyncOutcome:
    """What one sync pulled and wrote (the route turns this into the JSON response)."""

    marketplace_id: str
    run_id: int | None = None
    scope: str = SyncScope.CATALOGUE.value
    inventory_items: int = 0
    offers_seen: int = 0
    orders_seen: int = 0
    products_scanned: int = 0
    products_updated: int = 0
    listings_updated: int = 0
    sold_skus: int = 0
    #: Pick-list rows created or refreshed from the same order feed (``0`` when it was refused).
    dispatch_units: int = 0
    #: Per-order label follow-ups actually spent (``0`` when the feed already named every
    #: shipment inline, or when ``EBAY_LABEL_DETAIL_ENABLED`` is off).
    label_calls: int = 0
    ebay_calls: int = 0
    #: Products skipped before any call (each carries the reason in ``skipped[]``).
    skipped: tuple[SyncSkip, ...] = ()
    conflicts: int = 0
    drift_detected: int = 0
    missing_listings: int = 0
    changes_recorded: int = 0
    started_at: datetime = field(default_factory=utcnow)
    finished_at: datetime = field(default_factory=utcnow)
    #: ``None`` when the order feed answered; the reason when it could not be read.
    orders_error: str | None = None
    errors: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SyncPlanItem:
    """One product in a 0-call sync estimate: eligible, or skipped with a code."""

    product_id: int
    sku_code: str
    title: str | None
    eligible: bool
    code: str | None = None
    message: str | None = None
    calls: int = 0


@dataclass(frozen=True, slots=True)
class SyncPlan:
    """The 0-call estimate: per-product verdicts plus the pooled call arithmetic."""

    marketplace_id: str
    scope: str
    include_untracked: bool = False
    include_orders: bool = True
    items: tuple[SyncPlanItem, ...] = ()
    inventory_calls: int = 0
    offer_lookups: int = 0
    orders_calls: int = 0
    #: Upper bound on the per-order label follow-ups, capped by ``EBAY_LABEL_DETAIL_MAX_CALLS``.
    label_calls: int = 0

    @property
    def eligible(self) -> int:
        return sum(1 for item in self.items if item.eligible)

    @property
    def skipped(self) -> int:
        return sum(1 for item in self.items if not item.eligible)

    @property
    def ebay_calls(self) -> int:
        return (
            self.inventory_calls + self.offer_lookups + self.orders_calls + self.label_calls
        )


@dataclass(frozen=True, slots=True)
class _Applied:
    """Per-product outcome flags, summed into the run's counters."""

    product_updated: bool = False
    listing_updated: bool = False
    conflicts: int = 0
    drift_detected: bool = False
    missing_flagged: bool = False
    changes_recorded: int = 0


@dataclass(frozen=True, slots=True)
class _Collected:
    """What eBay answered: items and offers keyed by SKU, plus the SKUs it refused to answer.

    ``problems`` maps ``sku → reason`` for a lookup that failed on its own (a malformed local
    SKU, say). Keeping it here rather than raising means one bad row cannot cost a run.
    """

    items: dict[str, dict[str, Any]] = field(default_factory=dict)
    offers_by_sku: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _ScopeEntry:
    """One candidate row with its pre-call skip verdict (if any)."""

    row: inventory_service.InventoryRow
    skip_code: str | None = None
    skip_message: str | None = None


@dataclass(frozen=True, slots=True)
class _Scope:
    """Every candidate in the requested slice, split into eligible rows and skips."""

    entries: tuple[_ScopeEntry, ...] = ()

    @property
    def rows(self) -> list[inventory_service.InventoryRow]:
        return [entry.row for entry in self.entries if entry.skip_code is None]

    @property
    def skips(self) -> tuple[SyncSkip, ...]:
        return tuple(
            SyncSkip(
                product_id=int(entry.row.product.id),
                sku_code=str(entry.row.product.sku_code or ""),
                code=str(entry.skip_code),
                message=entry.skip_message or "",
            )
            for entry in self.entries
            if entry.skip_code is not None
        )


@dataclass(frozen=True, slots=True)
class _MergeResult:
    """One field's 3-way merge verdict."""

    local_value: int | None
    product_changed: bool = False
    conflict: bool = False
    recorded: int = 0
    set_ancestor: bool = False
    ancestor_value: int | None = None


# --------------------------------------------------------------------------- #
# Entry points
# --------------------------------------------------------------------------- #
def sync_inventory(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings | None = None,
    product_id: int | None = None,
    product_ids: Sequence[int] | None = None,
    include_untracked: bool = False,
    include_orders: bool = True,
    triggered_by: SyncTrigger | None = None,
) -> SyncOutcome:
    """Reconcile one product, a selected batch or the whole catalogue with eBay.

    The caller commits; a failure raised here leaves the session untouched (except the RUNNING
    audit row, which rolls back with the rest), so a rejected eBay write can never leave half
    a sync behind.
    """
    resolved = settings or get_settings()
    marketplace_id = resolved.ebay_marketplace_id
    scope = _scope_for(product_id=product_id, product_ids=product_ids)
    started = utcnow()
    calls_before = client.tracker.api_calls
    errors: list[str] = []
    policy = settings_service.sync_policy(
        db, fallback_grace_minutes=int(resolved.ebay_sync_missing_grace_minutes)
    )
    selected = _select_scope(
        db, marketplace_id=marketplace_id, product_id=product_id, product_ids=product_ids
    )
    if not selected.entries:
        # Nothing in scope: spending a token exchange and a page walk to learn that is waste.
        return SyncOutcome(
            marketplace_id=marketplace_id,
            scope=scope.value,
            started_at=started,
            finished_at=utcnow(),
        )

    run = InventorySyncRun(
        scope=scope,
        triggered_by=triggered_by or SyncTrigger.MANUAL,
        status=SyncRunStatus.RUNNING,
        marketplace_id=marketplace_id,
        product_id=int(product_id) if product_id is not None else None,
        requested_ids=(
            list(dict.fromkeys(int(pid) for pid in product_ids))
            if product_ids is not None
            else None
        ),
        started_at=started,
    )
    db.add(run)
    db.flush()
    rows = selected.rows
    skipped = selected.skips

    if not rows:
        finished = utcnow()
        run.status = SyncRunStatus.COMPLETED
        run.skipped = len(skipped)
        run.finished_at = finished
        db.flush()
        return SyncOutcome(
            marketplace_id=marketplace_id,
            run_id=int(run.id),
            scope=scope.value,
            skipped=skipped,
            ebay_calls=client.tracker.api_calls - calls_before,
            started_at=started,
            finished_at=finished,
        )

    try:
        if scope is SyncScope.CATALOGUE:
            collected = _collect_catalogue(
                client, rows, marketplace_id, resolved, include_untracked=include_untracked
            )
        else:
            collected = _collect_targeted(client, rows, marketplace_id)
        orders, orders_error = (
            _collect_orders(client, resolved) if include_orders else ([], None)
        )
        sold = fulfillment.sold_units_by_sku(orders)
        now = utcnow()

        products_updated = 0
        listings_updated = 0
        conflicts = 0
        drift_detected = 0
        missing_listings = 0
        changes_recorded = 0
        for row in rows:
            sku = _product_sku(row.product)
            applied = _apply_product(
                db,
                int(run.id),
                row.product,
                collected.items.get(sku),
                collected.offers_by_sku.get(sku, []),
                sold.get(sku, 0),
                marketplace_id=marketplace_id,
                now=now,
                errors=errors,
                policy=policy,
                sync_error=collected.problems.get(sku),
            )
            products_updated += int(applied.product_updated)
            listings_updated += int(applied.listing_updated)
            conflicts += applied.conflicts
            drift_detected += int(applied.drift_detected)
            missing_listings += int(applied.missing_flagged)
            changes_recorded += applied.changes_recorded

        # The same feed that just counted the sales says which parcels those sales belong to,
        # so the pick list is refreshed here rather than in a second pass (0 extra calls).
        label_details, label_calls = _collect_label_details(db, client, orders, resolved)
        dispatch_units = (
            dispatch_service.record_units(
                db,
                orders,
                marketplace_id=marketplace_id,
                label_details=label_details,
            )
            if orders
            else 0
        )
        finished = utcnow()
        ebay_calls = client.tracker.api_calls - calls_before
        run.status = (
            SyncRunStatus.COMPLETED_WITH_ERRORS
            if (errors or orders_error)
            else SyncRunStatus.COMPLETED
        )
        run.products_scanned = len(rows)
        run.products_updated = products_updated
        run.listings_updated = listings_updated
        run.skipped = len(skipped)
        run.conflicts = conflicts
        run.drift_detected = drift_detected
        run.missing_listings = missing_listings
        run.changes_recorded = changes_recorded
        run.ebay_calls = ebay_calls
        run.orders_error = orders_error
        run.errors = list(errors) if errors else None
        run.finished_at = finished
        db.flush()
        outcome = SyncOutcome(
            marketplace_id=marketplace_id,
            run_id=int(run.id),
            scope=scope.value,
            inventory_items=len(collected.items),
            offers_seen=sum(len(offers) for offers in collected.offers_by_sku.values()),
            orders_seen=len(orders),
            products_scanned=len(rows),
            products_updated=products_updated,
            listings_updated=listings_updated,
            sold_skus=len(sold),
            dispatch_units=dispatch_units,
            label_calls=label_calls,
            ebay_calls=ebay_calls,
            skipped=skipped,
            conflicts=conflicts,
            drift_detected=drift_detected,
            missing_listings=missing_listings,
            changes_recorded=changes_recorded,
            started_at=started,
            finished_at=finished,
            orders_error=orders_error,
            errors=tuple(errors),
        )
    except Exception:
        run.status = SyncRunStatus.FAILED
        run.finished_at = utcnow()
        run.ebay_calls = client.tracker.api_calls - calls_before
        run.errors = list(errors) or ["The sync run failed."]
        db.flush()
        raise

    logger.info(
        "Inventory sync (%s, %s): %d product(s) scanned, %d updated, %d call(s)%s",
        marketplace_id,
        scope.value,
        outcome.products_scanned,
        outcome.products_updated,
        outcome.ebay_calls,
        " — order feed unavailable" if orders_error else "",
    )
    return outcome


def plan_sync(
    db: Session,
    *,
    settings: Settings | None = None,
    product_id: int | None = None,
    product_ids: Sequence[int] | None = None,
    include_untracked: bool = False,
    include_orders: bool = True,
) -> SyncPlan:
    """Price a sync before spending it — **0 eBay calls** (local rows only).

    A catalogue walk's item-page count cannot be known without calling eBay, so it is estimated
    from the number of eligible app-linked rows (at least one page when there is anything to
    sync). ``include_untracked=True`` adds one offer lookup per untracked eBay SKU at runtime,
    which this local estimate cannot count. ``label_calls`` prices the optional per-order label
    follow-up: the open untracked eBay parcels on this device, capped by
    ``EBAY_LABEL_DETAIL_MAX_CALLS`` (0 when the pass is switched off).
    """
    resolved = settings or get_settings()
    marketplace_id = resolved.ebay_marketplace_id
    scope = _scope_for(product_id=product_id, product_ids=product_ids)
    selected = _select_scope(
        db, marketplace_id=marketplace_id, product_id=product_id, product_ids=product_ids
    )
    rows = selected.rows
    eligible_count = len(rows)
    if scope is SyncScope.CATALOGUE:
        page_size = max(1, int(resolved.ebay_sync_page_size))
        inventory_calls = _ceil_div(eligible_count, page_size) if eligible_count else 0
        offer_lookups = eligible_count
        per_item_calls = 1
    else:
        inventory_calls = eligible_count
        offer_lookups = eligible_count
        per_item_calls = 2
    orders_calls = 1 if include_orders and eligible_count else 0
    label_calls = _label_detail_estimate(db, resolved) if orders_calls else 0

    items = tuple(
        SyncPlanItem(
            product_id=int(entry.row.product.id),
            sku_code=str(entry.row.product.sku_code or ""),
            title=entry.row.product.title,
            eligible=entry.skip_code is None,
            code=entry.skip_code,
            message=entry.skip_message,
            calls=per_item_calls if entry.skip_code is None else 0,
        )
        for entry in selected.entries
    )
    return SyncPlan(
        marketplace_id=marketplace_id,
        scope=scope.value,
        include_untracked=include_untracked,
        include_orders=include_orders,
        items=items,
        inventory_calls=inventory_calls,
        offer_lookups=offer_lookups,
        orders_calls=orders_calls,
        label_calls=label_calls,
    )


def _ceil_div(numerator: int, denominator: int) -> int:
    return (numerator + denominator - 1) // denominator


def _scope_for(*, product_id: int | None, product_ids: Sequence[int] | None) -> SyncScope:
    """Resolve the requested scope, rejecting ambiguous or oversized requests (0 calls)."""
    if product_id is not None and product_ids is not None:
        raise ValidationAppError(
            "Pass product_id or product_ids, not both.",
            code="INVALID_SYNC_TARGET",
        )
    if product_id is not None:
        return SyncScope.SINGLE
    if product_ids is not None:
        ids = list(dict.fromkeys(int(pid) for pid in product_ids))
        if not ids:
            raise ValidationAppError(
                "Select at least one product to sync.", code="NO_SYNC_TARGETS"
            )
        if len(ids) > MAX_SELECTED_ITEMS:
            raise ValidationAppError(
                f"Sync at most {MAX_SELECTED_ITEMS} listings in one request.",
                code="TOO_MANY_SYNC_ITEMS",
                details={"max": MAX_SELECTED_ITEMS, "requested": len(ids)},
            )
        return SyncScope.SELECTED
    return SyncScope.CATALOGUE


def _select_scope(
    db: Session,
    *,
    marketplace_id: str,
    product_id: int | None,
    product_ids: Sequence[int] | None,
) -> _Scope:
    """Load the candidate rows and decide, with 0 calls, which are eligible."""
    candidates: list[inventory_service.InventoryRow]
    if product_id is not None:
        candidates = [
            inventory_service.get_inventory_row(
                db, int(product_id), marketplace_id=marketplace_id
            )
        ]
    elif product_ids is not None:
        ids = list(dict.fromkeys(int(pid) for pid in product_ids))
        candidates = [
            inventory_service.get_inventory_row(db, pid, marketplace_id=marketplace_id)
            for pid in ids
        ]
    else:
        candidates = inventory_service.scan_rows(db, marketplace_id)
    in_flight = publisher.active_run_overlaps(db, [int(row.product.id) for row in candidates])
    entries = []
    for row in candidates:
        code, message = _skip_for(row, in_flight)
        entries.append(_ScopeEntry(row=row, skip_code=code, skip_message=message))
    return _Scope(entries=tuple(entries))


def _skip_for(
    row: inventory_service.InventoryRow, in_flight: dict[int, int]
) -> tuple[str | None, str | None]:
    """The pre-call skip code, checked in the documented order (first match wins)."""
    product = row.product
    listing = row.listing
    if product.status in LOCKED_PRODUCT_STATUSES:
        return (
            SKIP_STATUS_LOCKED,
            f"{product.status.value} products cannot be synced from eBay.",
        )
    run_id = in_flight.get(int(product.id))
    if run_id is not None:
        return SKIP_PUBLISH_IN_FLIGHT, f"Already queued in active publish run #{run_id}."
    if inventory_service.refresh_pending(product, listing):
        return (
            SKIP_REFRESH_PENDING,
            "A stock refresh withdrew this offer and has not republished it yet — "
            "finish the refresh first.",
        )
    if listing is None or not str(listing.ebay_offer_id or "").strip():
        return SKIP_NOT_LISTED, "This product has no eBay offer to sync."
    if not _product_sku(product):
        return SKIP_NO_SKU, "This product has no SKU to look eBay up by."
    return None, None


# --------------------------------------------------------------------------- #
# Collecting eBay's side
# --------------------------------------------------------------------------- #
def _collect_catalogue(
    client: EbayClient,
    rows: list[inventory_service.InventoryRow],
    marketplace_id: str,
    settings: Settings,
    *,
    include_untracked: bool = False,
) -> _Collected:
    """One paged item walk, then one offer lookup per app-linked SKU.

    Only ``GET /sell/inventory/v1/inventory_item`` can be walked account-wide; the offer
    collection answers ``25707`` without a ``sku``. By default the SKUs asked about are the
    ones our catalogue tracks (``include_untracked=True`` adds eBay-only SKUs).
    """
    page_size = int(settings.ebay_sync_page_size)
    max_pages = int(settings.ebay_sync_max_pages)
    items: dict[str, dict[str, Any]] = {}
    for item in inventory.iter_inventory_items(client, page_size=page_size, max_pages=max_pages):
        sku = _sku(item)
        if sku:
            items[sku] = item

    skus = {_product_sku(row.product) for row in rows}
    if include_untracked:
        skus |= set(items)
    skus.discard("")
    offers_by_sku, problems = _collect_offers(client, marketplace_id, skus)
    return _Collected(items=items, offers_by_sku=offers_by_sku, problems=problems)


def _collect_targeted(
    client: EbayClient,
    rows: list[inventory_service.InventoryRow],
    marketplace_id: str,
) -> _Collected:
    """Two targeted calls per SKU instead of a page walk — single-row and selected sync."""
    items: dict[str, dict[str, Any]] = {}
    offers_by_sku: dict[str, list[dict[str, Any]]] = {}
    problems: dict[str, str] = {}
    seen: set[str] = set()
    for row in rows:
        sku = _product_sku(row.product)
        if not sku or sku in seen:
            continue
        seen.add(sku)
        try:
            item = inventory.get_inventory_item(client, sku)
        except EbayApiError as exc:
            problems[sku] = _item_lookup_error(exc)
            item = None
        if item:
            items[sku] = item
        found, offer_problems = _collect_offers(client, marketplace_id, {sku})
        offers_by_sku.update(found)
        problems.update(offer_problems)
    return _Collected(items=items, offers_by_sku=offers_by_sku, problems=problems)


def _collect_offers(
    client: EbayClient, marketplace_id: str, skus: Iterable[str]
) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
    """One offer lookup per SKU, plus the SKUs eBay refused to answer for.

    A SKU whose lookup fails (``25707`` on a malformed local SKU, a transient ``500``) is
    recorded and skipped: the catalogue keeps syncing and the row it belongs to carries the
    reason in ``last_sync_error``. A ``404`` never reaches here — :func:`offers.get_offers_for_sku`
    reads it as "no offer yet", which is a state, not an error.
    """
    found: dict[str, list[dict[str, Any]]] = defaultdict(list)
    problems: dict[str, str] = {}
    for sku in sorted(skus):
        try:
            rows = offers.get_offers_for_sku(client, sku, marketplace_id=marketplace_id)
        except EbayApiError as exc:
            problems[sku] = _offer_lookup_error(exc)
            logger.warning("Offer lookup failed for %s: %s", sku, exc.message)
            continue
        if rows:
            found[sku] = rows
    return dict(found), problems


def _offer_lookup_error(exc: EbayApiError) -> str:
    """A per-SKU sentence for ``last_sync_error``, quoting eBay's own reason when it gave one."""
    detail = format_ebay_errors(exc.errors) or exc.message
    return f"eBay refused the offer lookup ({detail})."


def _item_lookup_error(exc: EbayApiError) -> str:
    detail = format_ebay_errors(exc.errors) or exc.message
    return f"eBay refused the inventory item lookup ({detail})."


def _collect_orders(
    client: EbayClient, settings: Settings
) -> tuple[list[dict[str, Any]], str | None]:
    """Orders in the lookback window; a refused feed degrades the run instead of failing it."""
    since, until = fulfillment.sales_window(settings)
    try:
        rows = list(
            fulfillment.iter_orders(
                client,
                since=since,
                until=until,
                page_size=int(settings.ebay_sync_page_size),
                max_pages=int(settings.ebay_sync_max_pages),
            )
        )
    except EbayError as exc:
        reason = _orders_error(exc)
        logger.warning("Order feed unavailable during inventory sync: %s", reason)
        return [], reason
    return rows, None


def _label_detail_estimate(db: Session, settings: Settings) -> int:
    """Upper bound on the label follow-up calls a sync may spend — **0 calls**, local rows only.

    The real number is decided per order from the feed (a parcel whose payload already carried
    its ``shipments[]`` needs no call at all); what this can count is the work still open on the
    device: eBay rows that have not left yet and still have no tracking number. It is capped by
    ``EBAY_LABEL_DETAIL_MAX_CALLS`` exactly like the real pass, so the estimate can never
    under-report what the sync is allowed to spend.
    """
    cap = _label_detail_cap(settings)
    if cap == 0:
        return 0
    pending = int(
        db.scalar(
            select(func.count())
            .select_from(DispatchUnit)
            .where(
                DispatchUnit.channel == "EBAY",
                DispatchUnit.dispatched_at.is_(None),
                or_(
                    DispatchUnit.tracking_code.is_(None),
                    func.trim(DispatchUnit.tracking_code) == "",
                ),
            )
        )
        or 0
    )
    return min(pending, cap)


def _label_detail_cap(settings: Settings) -> int:
    """How many per-order label lookups this configuration allows (0 disables the pass)."""
    if not settings.ebay_label_detail_enabled:
        return 0
    return max(0, int(settings.ebay_label_detail_max_calls))


def _collect_label_details(
    db: Session,
    client: EbayClient,
    orders: Sequence[Mapping[str, Any]],
    settings: Settings,
) -> tuple[dict[str, list[dict[str, Any]]], int]:
    """Fetch label details for the few orders whose feed payload named no ``shipments[]``.

    The inline ``shipments[]`` is free and answers for most parcels, so this is the exception:
    one ``GET /order/{orderId}/shipping_fulfillment`` per order that is fulfilled and silent
    about its shipment, capped by ``EBAY_LABEL_DETAIL_MAX_CALLS`` and switchable off with
    ``EBAY_LABEL_DETAIL_ENABLED``. An order that already has a tracking number stored is skipped,
    so a second sync inside the lookback window spends nothing on the parcels it already knows.
    A refused lookup is logged and forgotten — a label detail is a nicety, never a reason to fail
    a run.

    Returns ``(details, calls)``: the fulfillment records keyed by order id, and how many calls
    were attempted.
    """
    cap = _label_detail_cap(settings)
    if cap == 0:
        return {}, 0
    candidates = _label_detail_order_ids(db, orders)[:cap]
    details: dict[str, list[dict[str, Any]]] = {}
    calls = 0
    for order_id in candidates:
        calls += 1
        try:
            rows = fulfillment.get_shipping_fulfillment(client, order_id)
        except EbayError as exc:
            logger.warning(
                "Shipping fulfillment lookup failed for order %s: %s", order_id, exc.message
            )
            continue
        if rows:
            details[order_id] = rows
    return details, calls


def _label_detail_order_ids(
    db: Session, orders: Sequence[Mapping[str, Any]]
) -> list[str]:
    """The order ids worth a follow-up call: fulfilled, silent about shipments, untracked here."""
    wanted: list[str] = []
    for order in orders:
        if not isinstance(order, Mapping):
            continue
        order_id = str(order.get("orderId") or "").strip()
        if not order_id or order_id in wanted:
            continue
        shipments = order.get("shipments")
        if isinstance(shipments, list) and shipments:
            continue  # the inline payload already answered for this parcel
        if not _order_is_fulfilled(order):
            continue
        wanted.append(order_id)
    if not wanted:
        return []
    tracked = {
        str(ref)
        for ref in db.scalars(
            select(DispatchUnit.ebay_order_id).where(
                DispatchUnit.channel == "EBAY",
                DispatchUnit.ebay_order_id.in_(wanted),
                DispatchUnit.tracking_code.is_not(None),
                func.trim(DispatchUnit.tracking_code) != "",
            )
        )
    }
    return [order_id for order_id in wanted if order_id not in tracked]


def _order_is_fulfilled(order: Mapping[str, Any]) -> bool:
    """``True`` when the order *or* any of its line items is ``FULFILLED`` (a label exists)."""
    status = fulfillment.FULFILLED_STATUS
    if str(order.get("orderFulfillmentStatus") or "").strip().upper() == status:
        return True
    items = order.get("lineItems")
    if not isinstance(items, list):
        return False
    return any(
        isinstance(item, Mapping)
        and str(item.get("lineItemFulfillmentStatus") or "").strip().upper() == status
        for item in items
    )


def _orders_error(exc: EbayError) -> str:
    """A sentence the UI can show, keeping eBay's own wording for anything non-403."""
    status = getattr(exc, "http_status", None)
    if status == 403:
        return (
            "eBay refused the orders feed (403). The sell.fulfillment scope is missing from the "
            "refresh token, so quantity_sold could not be refreshed."
        )
    return f"The orders feed could not be read: {exc.message}"


# --------------------------------------------------------------------------- #
# Applying eBay's side
# --------------------------------------------------------------------------- #
def _apply_product(
    db: Session,
    run_id: int | None,
    product: Product,
    item: dict[str, Any] | None,
    product_offers: list[dict[str, Any]],
    units_sold: int,
    *,
    marketplace_id: str,
    now: datetime,
    errors: list[str],
    policy: dict[str, Any],
    sync_error: str | None = None,
) -> _Applied:
    """Write one product's eBay state onto ``products`` and its ``product_listings`` row."""
    offer = _primary_offer(product_offers, product)
    ebay_quantity = _ebay_quantity(item, offer)
    offer_available = inventory.offer_available_quantity(offer)
    ebay_price_cents, ebay_currency = _offer_price(offer)
    raw_offer_status = _raw_offer_status(offer)
    ebay_listing_status = _offer_listing_status(offer)
    status = _offer_status(offer)
    offer_id = _offer_id(offer) or str(product.ebay_offer_id or "").strip()
    listing_id = _listing_id(offer)
    # The orders feed is windowed, so a sale can predate it; the listing's own ``soldQuantity``
    # still counts it. The larger of the two keeps both signals honest without double counting.
    sold_count = max(units_sold, inventory.offer_listing_sold_quantity(offer) or 0)
    # eBay keeps the offer published while the count reaches zero, so "published at 0 units
    # after some sold" is the one shape that is really a SOLD listing. The offer proves it
    # three ways — its own ``availableQuantity: 0``, an ``OUT_OF_STOCK`` listing status, or a
    # count of zero — and any one of them is enough: the bulk ``GET /inventory_item``
    # collection has been seen still reporting ``1`` for a listing that had sold out, so that
    # count must never be the reason a sale is passed over.
    sold_out = (
        status is OfferStatus.PUBLISHED
        and sold_count > 0
        and (
            ebay_quantity == 0
            or offer_available == 0
            or ebay_listing_status == LISTING_STATUS_OUT_OF_STOCK
        )
    )
    # A product we believed was live, which eBay now knows nothing about: worth reporting,
    # but never a reason to abort the run or to blank the stored numbers.
    missing = offer is None and item is None and not sync_error and _claims_ebay_presence(product)

    listing = _listing_row(db, product, marketplace_id, offer_id)

    # Only the offer itself bringing stock back may republish a listing eBay has already sold
    # out. A stale item count, an offer that stays silent and a missing offer all leave it
    # SOLD, so consecutive catalogue syncs can neither undo a sale nor flip the row back and
    # forth between SOLD and LIVE.
    restocked = offer_available is not None and offer_available > 0
    if (
        listing is not None
        and listing.offer_status is OfferStatus.SOLD
        and status in (OfferStatus.PUBLISHED, None)
        and not restocked
    ):
        sold_out = True
    if sold_out:
        # Nothing is left to sell: a stale count must not put units back on a sold-out row.
        ebay_quantity = 0

    # A listing we believed was PUBLISHED that eBay now reports UNPUBLISHED (or with a dead
    # listingStatus) ended on eBay, not a refresh crash — treating it as ENDED keeps it out of
    # ``refresh_pending``.
    external_end = (
        listing is not None
        and listing.offer_status is OfferStatus.PUBLISHED
        and product.status in LIVE_PRODUCT_STATUSES
        and (
            raw_offer_status == "UNPUBLISHED"
            or ebay_listing_status in EXTERNALLY_ENDED_LISTING_STATUSES
        )
    )
    if external_end:
        status = OfferStatus.ENDED

    # A listing this app ended itself (withdraw → ENDED) comes back from eBay as an UNPUBLISHED
    # offer, which maps to CREATED. That is the *withdrawn* offer, not a fresh one waiting to be
    # published: downgrading the row would relabel an ended listing as "not listed" and light
    # ``refresh_pending`` — an "End & recreate" prompt that would republish the old copy.
    app_ended = (
        listing is not None
        and listing.offer_status is OfferStatus.ENDED
        and product.status is ProductStatus.ENDED
        and status is OfferStatus.CREATED
    )
    if app_ended:
        status = OfferStatus.ENDED

    product_updated = False
    conflicts = 0
    recorded = 0
    drift_flag = False
    missing_flagged = False

    if listing is not None:
        # Self-heal: a listing previously flagged missing has reappeared on eBay.
        if listing.missing_on_ebay_at is not None and not missing and not sync_error:
            listing.missing_on_ebay_at = None
            sync_changes.resolve_open_changes(
                db,
                int(product.id),
                kind=SyncChangeKind.LISTING_MISSING,
                resolution=SyncChangeResolution.AUTO_RESOLVED,
                message="The listing reappeared on eBay.",
                now=now,
            )

        # Price and quantity: 3-way merge against this row (the last agreed value).
        price_result = _merge_field(
            db,
            run_id,
            product,
            listing,
            kind=SyncChangeKind.PRICE,
            field="price_cents",
            ebay_value=ebay_price_cents,
            local_value=product.price_cents,
            ancestor_value=listing.price_cents,
            now=now,
        )
        if price_result.product_changed and price_result.local_value is not None:
            product.price_cents = int(price_result.local_value)
            product_updated = True
        if price_result.set_ancestor:
            listing.price_cents = price_result.ancestor_value
            if ebay_currency:
                listing.currency = ebay_currency
                if product.currency != ebay_currency:
                    product.currency = ebay_currency
                    product_updated = True
        conflicts += int(price_result.conflict)
        recorded += int(price_result.recorded)

        quantity_result = _merge_field(
            db,
            run_id,
            product,
            listing,
            kind=SyncChangeKind.QUANTITY,
            field="quantity",
            ebay_value=ebay_quantity,
            local_value=int(product.quantity or 0),
            ancestor_value=int(listing.quantity) if listing.quantity is not None else None,
            now=now,
        )
        if quantity_result.product_changed and quantity_result.local_value is not None:
            product.quantity = int(quantity_result.local_value)
            product_updated = True
        if quantity_result.set_ancestor and quantity_result.ancestor_value is not None:
            listing.quantity = int(quantity_result.ancestor_value)
        conflicts += int(quantity_result.conflict)
        recorded += int(quantity_result.recorded)

        # Offer/listing status, units sold and the sync stamps.
        final_status = OfferStatus.SOLD if sold_out else status
        if final_status is not None:
            listing.offer_status = final_status
        if sold_count > 0:
            listing.quantity_sold = max(int(listing.quantity_sold or 0), sold_count)
            listing.sold_at = listing.sold_at or now
        if offer is not None:
            listing.raw = offer
        if final_status is OfferStatus.ENDED:
            sync_changes.mark_listing_ended(product, listing, now=now)
            listing.ended_at = listing.ended_at or now
        elif listing_id:
            listing.ebay_listing_id = listing_id
        listing.last_synced_at = now
        listing.last_sync_error = (
            NO_EBAY_RECORD_ERROR if missing else (sync_error or None)
        )
        listing.updated_at = now

    if missing:
        _note_error(errors, product, NO_EBAY_RECORD_ERROR)
        if product.status is ProductStatus.PUBLISHED and listing is not None:
            listing.missing_on_ebay_at = listing.missing_on_ebay_at or now
            missing_flagged = True
            sync_changes.upsert_open_change(
                db,
                run_id=run_id,
                product_id=int(product.id),
                listing_id=int(listing.id),
                kind=SyncChangeKind.LISTING_MISSING,
                ebay_value=None,
                local_value=str(product.ebay_listing_id or "") or None,
                message=NO_EBAY_RECORD_ERROR,
                now=now,
            )
            recorded += 1
            if _missing_grace_elapsed(listing, policy, now):
                status_before = product.status
                listing.offer_status = OfferStatus.ENDED
                listing.missing_on_ebay_at = None
                listing.last_sync_error = None
                listing.ended_at = listing.ended_at or now
                listing.updated_at = now
                sync_changes.mark_listing_ended(product, listing, now=now)
                sync_changes.resolve_open_changes(
                    db,
                    int(product.id),
                    kind=SyncChangeKind.LISTING_MISSING,
                    resolution=SyncChangeResolution.MARKED_ENDED,
                    message="No longer on eBay after the grace window; marked ended.",
                    now=now,
                )
                if product.status is not ProductStatus.ENDED:
                    approval_service.record_status(
                        db,
                        product,
                        ProductStatus.ENDED,
                        reason="Listing no longer exists on eBay",
                        actor=StatusActor.EBAY,
                    )
                    product.ended_at = product.ended_at or now
                    product_updated = True
                    recorded += _record_status_change(
                        db,
                        run_id,
                        product,
                        listing,
                        status_before,
                        now=now,
                        message="Marked ended: the listing no longer exists on eBay.",
                    )
    if sync_error:
        _note_error(errors, product, sync_error)

    if listing is not None:
        if (
            offer is not None
            and item is not None
            and not missing
            and not sync_error
            and listing.offer_status is OfferStatus.PUBLISHED
        ):
            drift = _detect_content_drift(product, item, offer)
            if drift:
                drift_flag = True
                auto_pull = bool(policy.get("auto_pull_content", False))
                recorded += _apply_content_drift(
                    db, run_id, product, listing, drift, auto_pull=auto_pull, now=now
                )
                if auto_pull:
                    product_updated = True
            else:
                _clear_content_drift(db, product, listing, now=now)
        elif listing.offer_status is not OfferStatus.PUBLISHED and (
            listing.drift_fields is not None or listing.drift_detected_at is not None
        ):
            _clear_content_drift(
                db,
                product,
                listing,
                now=now,
                message="The listing is no longer live; drift flags cleared.",
            )

    # Mirror identifiers onto the product (never the dead listing id once ended).
    mirrored: list[tuple[str, str | None]] = [("ebay_offer_id", offer_id or None)]
    if not (listing is not None and listing.offer_status is OfferStatus.ENDED):
        mirrored.append(("ebay_listing_id", listing_id or None))
    for attribute, value in mirrored:
        if not value:
            continue
        if getattr(product, attribute) != value:
            setattr(product, attribute, value)
            product_updated = True
    product.last_ebay_sync_at = now

    previous_status = product.status
    if _apply_status(db, product, status, sold_out=sold_out, restocked=restocked, now=now):
        product_updated = True
        recorded += _record_status_change(
            db, run_id, product, listing, previous_status, now=now
        )

    return _Applied(
        product_updated=product_updated,
        listing_updated=listing is not None,
        conflicts=conflicts,
        drift_detected=drift_flag,
        missing_flagged=missing_flagged,
        changes_recorded=recorded,
    )


def _merge_field(
    db: Session,
    run_id: int | None,
    product: Product,
    listing: ProductListing | None,
    *,
    kind: SyncChangeKind,
    field: str,
    ebay_value: int | None,
    local_value: int | None,
    ancestor_value: int | None,
    now: datetime,
) -> _MergeResult:
    """3-way merge one numeric field: apply eBay-only changes, keep local on a conflict."""
    if ebay_value is None:
        return _MergeResult(local_value=local_value)
    current = None if local_value is None else int(local_value)
    ebay_int = int(ebay_value)

    # Legacy rows never synced: there is no ancestor, so adopting eBay's value is the baseline.
    legacy = (
        listing is None
        or listing.last_synced_at is None
        or ancestor_value is None
    )
    if legacy:
        changed = current != ebay_int
        recorded = 0
        if changed:
            recorded = _record_applied(
                db,
                run_id,
                product,
                listing,
                kind=kind,
                field=field,
                ebay_value=ebay_int,
                local_value=current,
                now=now,
            )
        return _MergeResult(
            local_value=ebay_int,
            product_changed=changed,
            recorded=recorded,
            set_ancestor=True,
            ancestor_value=ebay_int,
        )

    assert ancestor_value is not None  # narrowed by the legacy check above
    base = int(ancestor_value)
    ebay_changed = ebay_int != base
    local_changed = current != base
    if not ebay_changed:
        # eBay's side has not moved: the operator's local value wins, nothing to write.
        return _MergeResult(local_value=current)
    if not local_changed or current == ebay_int:
        # eBay-only change (or both sides converged on the same value): apply it.
        changed = current != ebay_int
        recorded = _record_applied(
            db,
            run_id,
            product,
            listing,
            kind=kind,
            field=field,
            ebay_value=ebay_int,
            local_value=current,
            now=now,
        )
        return _MergeResult(
            local_value=ebay_int,
            product_changed=changed,
            recorded=recorded,
            set_ancestor=True,
            ancestor_value=ebay_int,
        )

    # Both sides changed and still disagree: keep the local value and flag the conflict once.
    sync_changes.upsert_open_change(
        db,
        run_id=run_id,
        product_id=int(product.id),
        listing_id=int(listing.id) if listing is not None else None,
        kind=kind,
        ebay_value=ebay_int,
        local_value=current,
        message=f"eBay and the local listing both changed the {field.replace('_', ' ')}.",
        now=now,
    )
    return _MergeResult(local_value=current, conflict=True, recorded=True)


def _record_applied(
    db: Session,
    run_id: int | None,
    product: Product,
    listing: ProductListing | None,
    *,
    kind: SyncChangeKind,
    field: str,
    ebay_value: Any,
    local_value: Any,
    now: datetime,
) -> int:
    sync_changes.record_change(
        db,
        run_id=run_id,
        product_id=int(product.id),
        listing_id=int(listing.id) if listing is not None else None,
        kind=kind,
        field=field,
        ebay_value=ebay_value,
        local_value=local_value,
        resolution=SyncChangeResolution.APPLIED_FROM_EBAY,
        message=f"Applied eBay's {field.replace('_', ' ')}.",
        now=now,
    )
    return 1


def _record_status_change(
    db: Session,
    run_id: int | None,
    product: Product,
    listing: ProductListing | None,
    previous: ProductStatus,
    *,
    now: datetime,
    message: str | None = None,
) -> int:
    if product.status is previous:
        return 0
    sync_changes.record_change(
        db,
        run_id=run_id,
        product_id=int(product.id),
        listing_id=int(listing.id) if listing is not None else None,
        kind=SyncChangeKind.STATUS,
        ebay_value=product.status.value,
        local_value=previous.value,
        resolution=SyncChangeResolution.APPLIED_FROM_EBAY,
        message=message
        or f"Status changed from {previous.value} to {product.status.value} on eBay.",
        now=now,
    )
    return 1


def _missing_grace_elapsed(
    listing: ProductListing, policy: dict[str, Any], now: datetime
) -> bool:
    """``True`` when a missing listing has stayed missing long enough to auto-end."""
    if not bool(policy.get("auto_end_missing", True)):
        return False
    missing_since = listing.missing_on_ebay_at
    if missing_since is None:
        return False
    try:
        grace_minutes = max(0, int(policy.get("missing_grace_minutes", 0)))
    except (TypeError, ValueError):
        grace_minutes = 60
    return (now - missing_since) >= timedelta(minutes=grace_minutes)


# --------------------------------------------------------------------------- #
# Content drift
# --------------------------------------------------------------------------- #
def _detect_content_drift(
    product: Product, item: dict[str, Any], offer: dict[str, Any]
) -> dict[str, tuple[Any, Any]]:
    """Fields where eBay's copy differs from the local listing: ``{field: (ebay, local)}``."""
    drift: dict[str, tuple[Any, Any]] = {}
    ebay_product = item.get("product") if isinstance(item, dict) else None
    if isinstance(ebay_product, dict):
        ebay_title = str(ebay_product.get("title") or "").strip()
        if ebay_title and ebay_title != str(product.title or "").strip():
            drift["title"] = (ebay_title, product.title)
        if "description" in ebay_product:
            ebay_description = str(ebay_product.get("description") or "").strip()
            if ebay_description != str(product.description or "").strip():
                drift["description"] = (ebay_description, product.description)
        if isinstance(ebay_product.get("aspects"), dict):
            ebay_aspects = _normalise_ebay_aspects(ebay_product["aspects"])
            local_aspects = _normalise_local_aspects(product.item_specifics)
            if ebay_aspects != local_aspects:
                drift["item_specifics"] = (ebay_aspects, local_aspects)
    ebay_condition = ""
    if isinstance(item, dict):
        ebay_condition = (
            str(item.get("condition") or item.get("conditionCode") or "").strip().upper()
        )
    if ebay_condition and ebay_condition != str(product.condition_code or "").strip().upper():
        drift["condition_code"] = (ebay_condition, product.condition_code)
    ebay_category = str(offer.get("categoryId") or "").strip() if isinstance(offer, dict) else ""
    if ebay_category and ebay_category != str(product.category_id or "").strip():
        drift["category_id"] = (ebay_category, product.category_id)
    return drift


def _normalise_ebay_aspects(raw: dict[str, Any]) -> dict[str, str]:
    """Flatten eBay's ``{Aspect: [values]}`` to the strings the drawer edits.

    ``Brand`` and ``MPN`` are skipped: they mirror ``products.brand`` / ``product_code`` and
    are sent alongside the item specifics by the mapper, so comparing them here would flag
    every live listing as drifted.
    """
    flat: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key or "").strip()
        if not name or name in {"Brand", "MPN"}:
            continue
        if isinstance(value, (list, tuple)):
            flattened = ", ".join(str(part).strip() for part in value if str(part).strip())
        else:
            flattened = "" if value is None else str(value).strip()
        if flattened:
            flat[name] = flattened
    return flat


def _normalise_local_aspects(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    flat: dict[str, str] = {}
    for key, value in raw.items():
        name = str(key or "").strip()
        if not name or name in {"Brand", "MPN"}:
            continue
        text = "" if value is None else str(value).strip()
        if text:
            flat[name] = text
    return flat


def _apply_content_drift(
    db: Session,
    run_id: int | None,
    product: Product,
    listing: ProductListing,
    drift: dict[str, tuple[Any, Any]],
    *,
    auto_pull: bool,
    now: datetime,
) -> int:
    """Record each drifted field (flag-only by default; ``auto_pull`` writes it locally)."""
    recorded = 0
    open_rows = [
        row
        for row in sync_changes.list_changes(db, int(product.id), open_only=True)
        if row.kind is SyncChangeKind.CONTENT
    ]
    for row in open_rows:
        if row.field and row.field not in drift:
            sync_changes.resolve_open_changes(
                db,
                int(product.id),
                kind=SyncChangeKind.CONTENT,
                resolution=SyncChangeResolution.AUTO_RESOLVED,
                field=row.field,
                message=f"eBay's {row.field} matches the local listing again.",
                now=now,
            )
    for field_name, (ebay_value, local_value) in drift.items():
        if auto_pull:
            sync_changes.apply_content_field(product, field_name, ebay_value)
            sync_changes.record_change(
                db,
                run_id=run_id,
                product_id=int(product.id),
                listing_id=int(listing.id),
                kind=SyncChangeKind.CONTENT,
                field=field_name,
                ebay_value=ebay_value,
                local_value=local_value,
                resolution=SyncChangeResolution.APPLIED_FROM_EBAY,
                message=f"Applied eBay's {field_name.replace('_', ' ')}.",
                now=now,
            )
        else:
            sync_changes.upsert_open_change(
                db,
                run_id=run_id,
                product_id=int(product.id),
                listing_id=int(listing.id),
                kind=SyncChangeKind.CONTENT,
                field=field_name,
                ebay_value=ebay_value,
                local_value=local_value,
                message=f"eBay's {field_name.replace('_', ' ')} differs from the local listing.",
                now=now,
            )
        recorded += 1
    sync_changes.recompute_drift_fields(db, listing)
    return recorded


def _clear_content_drift(
    db: Session,
    product: Product,
    listing: ProductListing,
    *,
    now: datetime,
    message: str = "Listing content matches eBay again.",
) -> None:
    """Self-heal: close open CONTENT rows and clear ``drift_fields`` when nothing drifted."""
    open_rows = [
        row
        for row in sync_changes.list_changes(db, int(product.id), open_only=True)
        if row.kind is SyncChangeKind.CONTENT
    ]
    if open_rows:
        sync_changes.resolve_open_changes(
            db,
            int(product.id),
            kind=SyncChangeKind.CONTENT,
            resolution=SyncChangeResolution.AUTO_RESOLVED,
            message=message,
            now=now,
        )
    if listing.drift_fields is not None or listing.drift_detected_at is not None:
        sync_changes.recompute_drift_fields(db, listing)


# --------------------------------------------------------------------------- #
# Status and small readers
# --------------------------------------------------------------------------- #
def _apply_status(
    db: Session,
    product: Product,
    status: OfferStatus | None,
    *,
    sold_out: bool,
    restocked: bool,
    now: datetime,
) -> bool:
    """Move the product's status when eBay's answer says it moved (audited, ``actor=EBAY``)."""
    if status is OfferStatus.ENDED:
        if product.status not in LIVE_PRODUCT_STATUSES:
            return False
        approval_service.record_status(
            db, product, ProductStatus.ENDED, reason="Ended on eBay", actor=StatusActor.EBAY
        )
        product.ended_at = product.ended_at or now
        return True

    if status is OfferStatus.SOLD:
        if product.status is ProductStatus.SOLD:
            return False
        approval_service.record_status(
            db, product, ProductStatus.SOLD, reason="Sold on eBay", actor=StatusActor.EBAY
        )
        product.sold_at = product.sold_at or now
        return True

    if status is not OfferStatus.PUBLISHED:
        return False

    if sold_out and product.status is ProductStatus.PUBLISHED:
        # Every unit that existed has left the shelf: the listing is out of stock *because*
        # it sold out, which is a SOLD item, not merely a zero-quantity one.
        approval_service.record_status(
            db, product, ProductStatus.SOLD, reason="Sold out on eBay", actor=StatusActor.EBAY
        )
        product.sold_at = product.sold_at or now
        return True

    if product.status is ProductStatus.SOLD:
        if not restocked:
            # A sold row stays sold: only the offer reporting stock back may publish it again.
            return False
        approval_service.record_status(
            db,
            product,
            ProductStatus.PUBLISHED,
            reason="Back in stock on eBay",
            actor=StatusActor.EBAY,
        )
        return True

    if product.status in (ProductStatus.PUBLISHING, ProductStatus.PUBLISH_FAILED):
        # Our ledger thought the run never finished; eBay says the offer is live.
        approval_service.record_status(
            db,
            product,
            ProductStatus.PUBLISHED,
            reason="eBay reports this offer as published",
            actor=StatusActor.EBAY,
        )
        product.published_at = product.published_at or now
        return True
    return False


def _listing_row(
    db: Session, product: Product, marketplace_id: str, offer_id: str
) -> ProductListing | None:
    """The ledger row for this product's offer, created when eBay knows an offer we do not."""
    rows = list(
        db.scalars(
            select(ProductListing)
            .where(ProductListing.product_id == product.id)
            .order_by(ProductListing.id.desc())
        )
    )
    resolved_offer_id = offer_id or str(product.ebay_offer_id or "").strip()
    if resolved_offer_id:
        for row in rows:
            if row.ebay_offer_id == resolved_offer_id:
                return row
        created = ProductListing(
            product_id=product.id,
            marketplace_id=marketplace_id,
            ebay_offer_id=resolved_offer_id,
        )
        db.add(created)
        db.flush()
        return created
    for row in rows:
        if row.marketplace_id == marketplace_id:
            return row
    return rows[0] if rows else None


def _primary_offer(rows: list[dict[str, Any]], product: Product) -> dict[str, Any] | None:
    """The offer we already know by id, else the first live one, else the first row."""
    if not rows:
        return None
    known = str(product.ebay_offer_id or "").strip()
    if known:
        for row in rows:
            if _offer_id(row) == known:
                return row

    def rank(row: dict[str, Any]) -> bool:
        return str(row.get("status") or "").upper() not in offers.LIVE_OFFER_STATUSES

    return min(rows, key=rank)


def _offer_status(offer: dict[str, Any] | None) -> OfferStatus | None:
    """eBay's ``Offer.status`` as our enum (``None`` when eBay sent something unknown)."""
    if not isinstance(offer, dict):
        return None
    return OFFER_STATUS_MAP.get(_raw_offer_status(offer))


def _raw_offer_status(offer: dict[str, Any] | None) -> str:
    if not isinstance(offer, dict):
        return ""
    return str(offer.get("status") or "").strip().upper()


def _offer_listing_status(offer: dict[str, Any] | None) -> str:
    if not isinstance(offer, dict):
        return ""
    listing = offer.get("listing")
    if isinstance(listing, dict):
        nested = str(listing.get("listingStatus") or "").strip().upper()
        if nested:
            return nested
    return str(offer.get("listingStatus") or "").strip().upper()


def _ebay_quantity(item: dict[str, Any] | None, offer: dict[str, Any] | None) -> int | None:
    """Units eBay says are left for one SKU, from the item block and the offer's own count.

    ``GET /sell/inventory/v1/inventory_item`` is the documented source
    (``availability.shipToLocationAvailability.quantity``), but the collection a catalogue sync
    walks has been observed both without that block — which used to leave every sold-out sale
    looking live, because ``None`` is not ``0`` — and still reporting a stale ``1`` for a
    listing whose offer had already sold out. The offer the same run already looked up carries
    ``availableQuantity``, so the two are reconciled here: when both are present the smaller
    wins, which keeps a stale bulk count from inflating stock above what the offer will still
    sell. One present is the answer; both missing means "eBay told us nothing" and nothing is
    written.
    """
    item_quantity = inventory.availability_quantity(item)
    offer_quantity = inventory.offer_available_quantity(offer)
    if item_quantity is not None and offer_quantity is not None:
        return min(item_quantity, offer_quantity)
    if item_quantity is not None:
        return item_quantity
    return offer_quantity


def _offer_price(offer: dict[str, Any] | None) -> tuple[int | None, str]:
    """``(price_cents, currency)`` from ``pricingSummary.price`` (``(None, "")`` when absent)."""
    if not isinstance(offer, dict):
        return None, ""
    summary = offer.get("pricingSummary")
    price = summary.get("price") if isinstance(summary, dict) else None
    if not isinstance(price, dict):
        return None, ""
    return money_to_cents(price), str(price.get("currency") or "").strip().upper()


def _offer_id(offer: dict[str, Any] | None) -> str:
    if not isinstance(offer, dict):
        return ""
    return str(offer.get("offerId") or "").strip()


def _listing_id(offer: dict[str, Any] | None) -> str:
    """``listing.listingId``, or the flat ``listingId`` a withdrawn offer answers with."""
    if not isinstance(offer, dict):
        return ""
    listing = offer.get("listing")
    if isinstance(listing, dict):
        nested = str(listing.get("listingId") or "").strip()
        if nested:
            return nested
    return str(offer.get("listingId") or "").strip()


def _sku(entry: dict[str, Any]) -> str:
    return str(entry.get("sku") or "").strip()


def _product_sku(product: Product) -> str:
    """The key a sync indexes a product by — trimmed, so a stray space costs no lookup."""
    return str(product.sku_code or "").strip()


def _claims_ebay_presence(product: Product) -> bool:
    """``True`` when our rows say this product *should* exist on eBay."""
    return bool(
        str(product.ebay_offer_id or "").strip() or str(product.ebay_listing_id or "").strip()
    ) or product.status in LIVE_PRODUCT_STATUSES


def _note_error(errors: list[str], product: Product, message: str) -> None:
    """Keep the first few per-row problems for the response (a 500-row run stays readable)."""
    if len(errors) >= MAX_REPORTED_ERRORS:
        return
    errors.append(f"{product.sku_code}: {message}")


__all__ = [
    "LIVE_PRODUCT_STATUSES",
    "LOCKED_PRODUCT_STATUSES",
    "MAX_REPORTED_ERRORS",
    "MAX_SELECTED_ITEMS",
    "NO_EBAY_RECORD_ERROR",
    "OFFER_STATUS_MAP",
    "SKIP_NOT_LISTED",
    "SKIP_NO_SKU",
    "SKIP_PUBLISH_IN_FLIGHT",
    "SKIP_REFRESH_PENDING",
    "SKIP_STATUS_LOCKED",
    "SyncOutcome",
    "SyncPlan",
    "SyncPlanItem",
    "SyncSkip",
    "plan_sync",
    "sync_inventory",
]
