"""Seller Hub change ledger — recording, self-healing and conflict resolution.

Every difference an inventory sync finds is written here as a :class:`ListingSyncChange`
row. Two kinds stay **open** (``resolution == CONFLICT``) until somebody settles them:

* a price/quantity conflict — both sides changed since the listing last agreed;
* a content drift field or a missing listing — flagged, never auto-written.

``recompute_drift_fields`` rebuilds ``product_listings.drift_fields`` from the open CONTENT
rows, which is what makes a drift flag disappear the moment its cause does.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError, NotFoundError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import (
    AdStatus,
    OfferStatus,
    ProductStatus,
    StatusActor,
    SyncChangeKind,
    SyncChangeResolution,
)
from app.models.ebay import ListingSyncChange, ProductListing
from app.models.product import Product

logger = get_logger("inventory.changes")

#: The one resolution value that still needs an operator's attention.
OPEN_RESOLUTION: Final = SyncChangeResolution.CONFLICT

#: The fields content drift may flag, in the order the UI lists them.
CONTENT_DRIFT_FIELDS: Final = (
    "title",
    "description",
    "item_specifics",
    "condition_code",
    "category_id",
)

#: What ``POST /inventory/changes/{id}/resolve`` accepts.
ResolveAction = Literal["ACKNOWLEDGE", "PULL_LOCALLY", "PUSH_LOCAL", "MARK_ENDED"]

ACTION_ACKNOWLEDGE: Final = "ACKNOWLEDGE"
ACTION_PULL_LOCALLY: Final = "PULL_LOCALLY"
ACTION_PUSH_LOCAL: Final = "PUSH_LOCAL"
ACTION_MARK_ENDED: Final = "MARK_ENDED"

CODE_CHANGE_NOT_OPEN: Final = "SYNC_CHANGE_NOT_OPEN"
CODE_ACTION_NOT_SUPPORTED: Final = "SYNC_ACTION_NOT_SUPPORTED"
CODE_NOT_LIVE_FOR_PUSH: Final = "LISTING_NOT_LIVE"


@dataclass(frozen=True, slots=True)
class ResolveOutcome:
    """What one resolver action did — the updated change plus the calls it spent."""

    change: ListingSyncChange
    product: Product
    listing: ProductListing | None
    ebay_calls: int = 0
    message: str | None = None


def record_change(
    db: Session,
    *,
    run_id: int | None,
    product_id: int,
    listing_id: int | None,
    kind: SyncChangeKind,
    resolution: SyncChangeResolution,
    field: str | None = None,
    ebay_value: Any = None,
    local_value: Any = None,
    message: str | None = None,
    now: datetime | None = None,
) -> ListingSyncChange:
    """Append one change row (the caller commits)."""
    moment = now or utcnow()
    change = ListingSyncChange(
        sync_run_id=run_id,
        product_id=product_id,
        listing_id=listing_id,
        kind=kind,
        field=field,
        ebay_value=ebay_value,
        local_value=local_value,
        resolution=resolution,
        message=message,
        resolved_at=None if resolution is OPEN_RESOLUTION else moment,
        created_at=moment,
        updated_at=moment,
    )
    db.add(change)
    db.flush()
    return change


def find_open_change(
    db: Session, product_id: int, *, kind: SyncChangeKind, field: str | None = None
) -> ListingSyncChange | None:
    """The open row for this product/kind/field, if one exists."""
    query = select(ListingSyncChange).where(
        ListingSyncChange.product_id == product_id,
        ListingSyncChange.kind == kind,
        ListingSyncChange.resolution == OPEN_RESOLUTION,
    )
    if field is not None:
        query = query.where(ListingSyncChange.field == field)
    return db.scalar(query.order_by(ListingSyncChange.id.desc()))


def upsert_open_change(
    db: Session,
    *,
    run_id: int | None,
    product_id: int,
    listing_id: int | None,
    kind: SyncChangeKind,
    field: str | None = None,
    ebay_value: Any = None,
    local_value: Any = None,
    message: str | None = None,
    now: datetime | None = None,
) -> ListingSyncChange:
    """Record an open change, refreshing the existing row instead of duplicating it.

    A conflict that survives several sync runs must stay *one* row, otherwise every sync would
    grow the change list the operator has to read.
    """
    moment = now or utcnow()
    existing = find_open_change(db, product_id, kind=kind, field=field)
    if existing is not None:
        existing.sync_run_id = run_id
        existing.listing_id = listing_id
        existing.ebay_value = ebay_value
        existing.local_value = local_value
        existing.message = message
        existing.updated_at = moment
        return existing
    return record_change(
        db,
        run_id=run_id,
        product_id=product_id,
        listing_id=listing_id,
        kind=kind,
        field=field,
        ebay_value=ebay_value,
        local_value=local_value,
        resolution=OPEN_RESOLUTION,
        message=message,
        now=moment,
    )


def resolve_open_changes(
    db: Session,
    product_id: int,
    *,
    kind: SyncChangeKind,
    resolution: SyncChangeResolution,
    field: str | None = None,
    message: str | None = None,
    now: datetime | None = None,
) -> int:
    """Close matching open rows with ``resolution``; returns how many were closed."""
    moment = now or utcnow()
    query = select(ListingSyncChange).where(
        ListingSyncChange.product_id == product_id,
        ListingSyncChange.kind == kind,
        ListingSyncChange.resolution == OPEN_RESOLUTION,
    )
    if field is not None:
        query = query.where(ListingSyncChange.field == field)
    rows = list(db.scalars(query))
    for row in rows:
        row.resolution = resolution
        row.resolved_at = moment
        row.updated_at = moment
        if message is not None:
            row.message = message
    if rows:
        db.flush()
    return len(rows)


def list_changes(
    db: Session, product_id: int, *, open_only: bool = False
) -> list[ListingSyncChange]:
    """Every change row for one product, oldest first (open ones flagged first by the UI)."""
    query = select(ListingSyncChange).where(ListingSyncChange.product_id == product_id)
    if open_only:
        query = query.where(ListingSyncChange.resolution == OPEN_RESOLUTION)
    return list(db.scalars(query.order_by(ListingSyncChange.id)))


def recompute_drift_fields(db: Session, listing: ProductListing | None) -> None:
    """Rebuild ``listing.drift_fields`` from the open CONTENT rows (self-healing on close)."""
    if listing is None:
        return
    # Sessions run with autoflush=False, so a resolution mutated in this transaction must be
    # flushed before the open-row query can see it.
    db.flush()
    rows = list(
        db.scalars(
            select(ListingSyncChange).where(
                ListingSyncChange.product_id == listing.product_id,
                ListingSyncChange.listing_id == listing.id,
                ListingSyncChange.kind == SyncChangeKind.CONTENT,
                ListingSyncChange.resolution == OPEN_RESOLUTION,
            )
        )
    )
    found = {str(row.field) for row in rows if row.field}
    fields: list[str] = [name for name in CONTENT_DRIFT_FIELDS if name in found]
    for name in sorted(found):
        if name not in fields:
            fields.append(name)
    listing.drift_fields = fields or None
    if fields:
        listing.drift_detected_at = listing.drift_detected_at or utcnow()
    else:
        listing.drift_detected_at = None
    listing.updated_at = utcnow()


def mark_listing_ended(
    product: Product, listing: ProductListing | None, *, now: datetime | None = None
) -> None:
    """Record an eBay listing as gone: archive its id and drop stale ad state (0 calls).

    Called whenever a sync (or the resolver) marks a listing ``ENDED``. Keeping the dead id
    in ``previous_listing_id`` is what makes "what happened to listing X?" answerable, while
    clearing ``ebay_listing_id`` stops the next sync treating it as live. Any Promoted Listings
    ad behind the dead listing is cleared so a stale ``ACTIVE`` badge cannot survive.
    """
    moment = now or utcnow()
    dead_id = str(product.ebay_listing_id or "").strip()
    if not dead_id and listing is not None:
        dead_id = str(listing.ebay_listing_id or "").strip()
    if dead_id:
        product.previous_listing_id = dead_id
    product.ebay_listing_id = None
    if listing is not None:
        listing.ebay_listing_id = None
        listing.ended_at = listing.ended_at or moment
        if listing.ad_id or listing.ad_status in (AdStatus.ACTIVE, AdStatus.PAUSED):
            listing.ad_id = None
            listing.ad_status = AdStatus.ENDED
        listing.updated_at = moment


# --------------------------------------------------------------------------- #
# Resolving
# --------------------------------------------------------------------------- #
def resolve_change(
    db: Session,
    change_id: int,
    action: ResolveAction,
    *,
    settings: Settings | None = None,
    client: Any = None,
) -> ResolveOutcome:
    """Apply one operator decision to an open change row (the route commits)."""
    change = db.get(ListingSyncChange, int(change_id))
    if change is None:
        raise NotFoundError(
            f"Sync change {change_id} does not exist.", details={"change_id": change_id}
        )
    if change.resolution is not OPEN_RESOLUTION:
        raise ConflictError(
            "This change has already been resolved.",
            code=CODE_CHANGE_NOT_OPEN,
            details={"change_id": change.id, "resolution": change.resolution.value},
        )
    product = db.get(Product, change.product_id)
    if product is None:
        raise NotFoundError(
            f"Product {change.product_id} does not exist.",
            details={"product_id": change.product_id},
        )
    listing = _listing_for(db, product, change)
    resolved = settings or get_settings()
    now = utcnow()
    tracker = getattr(client, "tracker", None)
    calls_before = int(getattr(tracker, "api_calls", 0))

    if action == ACTION_ACKNOWLEDGE:
        _acknowledge(db, change, listing, now)
        message = "Change acknowledged; local values kept."
    elif action == ACTION_PULL_LOCALLY:
        message = _pull_locally(db, change, product, listing, now)
    elif action == ACTION_PUSH_LOCAL:
        message = _push_local(
            db, change, product, listing, client=client, settings=resolved, now=now
        )
    elif action == ACTION_MARK_ENDED:
        message = _mark_ended(db, change, product, listing, now)
    else:  # pragma: no cover - the route schema narrows the literal
        raise ConflictError(f"Unsupported action {action!r}.", code=CODE_ACTION_NOT_SUPPORTED)

    product.updated_at = now
    db.flush()
    ebay_calls = int(getattr(tracker, "api_calls", 0)) - calls_before
    return ResolveOutcome(
        change=change,
        product=product,
        listing=listing,
        ebay_calls=max(0, ebay_calls),
        message=message,
    )


def _listing_for(db: Session, product: Product, change: ListingSyncChange) -> ProductListing | None:
    if change.listing_id is not None:
        row = db.get(ProductListing, change.listing_id)
        if row is not None:
            return row
    return db.scalar(
        select(ProductListing)
        .where(ProductListing.product_id == product.id)
        .order_by(ProductListing.id.desc())
    )


def _finish(
    change: ListingSyncChange,
    resolution: SyncChangeResolution,
    now: datetime,
    message: str | None = None,
) -> None:
    change.resolution = resolution
    change.resolved_at = now
    change.updated_at = now
    if message is not None:
        change.message = message


def _acknowledge(
    db: Session,
    change: ListingSyncChange,
    listing: ProductListing | None,
    now: datetime,
) -> None:
    _finish(change, SyncChangeResolution.ACKNOWLEDGED, now)
    if change.kind is SyncChangeKind.CONTENT:
        recompute_drift_fields(db, listing)
    elif change.kind is SyncChangeKind.LISTING_MISSING and listing is not None:
        listing.missing_on_ebay_at = None
        listing.updated_at = now


def _pull_locally(
    db: Session,
    change: ListingSyncChange,
    product: Product,
    listing: ProductListing | None,
    now: datetime,
) -> str:
    """Adopt eBay's value locally (no validators — eBay's answer is the source of truth)."""
    if change.kind is SyncChangeKind.PRICE:
        if not isinstance(change.ebay_value, int):
            raise ConflictError(
                "eBay did not report a usable price for this change.",
                code=CODE_ACTION_NOT_SUPPORTED,
                details={"change_id": change.id},
            )
        product.price_cents = int(change.ebay_value)
        if listing is not None:
            # The listing row is the 3-way merge ancestor: keep it in step with the adopted value.
            listing.price_cents = int(change.ebay_value)
            listing.updated_at = now
        _finish(change, SyncChangeResolution.PULLED_LOCALLY, now)
        return "Price updated from eBay."
    if change.kind is SyncChangeKind.QUANTITY:
        if not isinstance(change.ebay_value, int):
            raise ConflictError(
                "eBay did not report a usable quantity for this change.",
                code=CODE_ACTION_NOT_SUPPORTED,
                details={"change_id": change.id},
            )
        product.quantity = max(0, int(change.ebay_value))
        if listing is not None:
            listing.quantity = max(0, int(change.ebay_value))
            listing.updated_at = now
        _finish(change, SyncChangeResolution.PULLED_LOCALLY, now)
        return "Quantity updated from eBay."
    if change.kind is SyncChangeKind.CONTENT:
        field = str(change.field or "")
        apply_content_field(product, field, change.ebay_value)
        _finish(change, SyncChangeResolution.PULLED_LOCALLY, now)
        recompute_drift_fields(db, listing)
        return f"Local {field.replace('_', ' ')} updated from eBay."
    raise ConflictError(
        "Pulling locally does not apply to this change.",
        code=CODE_ACTION_NOT_SUPPORTED,
        details={"change_id": change.id, "kind": change.kind.value},
    )


def _push_local(
    db: Session,
    change: ListingSyncChange,
    product: Product,
    listing: ProductListing | None,
    *,
    client: Any,
    settings: Settings,
    now: datetime,
) -> str:
    """Send the local value to eBay, then record it as pushed (eBay is written first)."""
    from app.services import inventory_service
    from app.services.ebay.errors import EbayError

    if client is None:
        raise ConflictError(
            "An eBay client is required to push a change.",
            code=CODE_ACTION_NOT_SUPPORTED,
            details={"change_id": change.id},
        )
    offer_id = str(listing.ebay_offer_id or "").strip() if listing is not None else ""
    if listing is None or not offer_id:
        raise ConflictError(
            "This product has no eBay offer to update.",
            code=CODE_NOT_LIVE_FOR_PUSH,
            details={"product_id": product.id, "change_id": change.id},
        )
    if listing.offer_status is not OfferStatus.PUBLISHED:
        raise ConflictError(
            "Only a live listing can be updated on eBay.",
            code=CODE_NOT_LIVE_FOR_PUSH,
            details={"product_id": product.id, "offer_id": offer_id},
        )
    try:
        if change.kind is SyncChangeKind.PRICE:
            inventory_service._push_price_quantity(
                client, product, offer_id, {"price_cents": product.price_cents}, settings
            )
            listing.price_cents = product.price_cents
            label = "Price"
        elif change.kind is SyncChangeKind.QUANTITY:
            inventory_service._push_price_quantity(
                client, product, offer_id, {"quantity": product.quantity}, settings
            )
            listing.quantity = int(product.quantity or 0)
            label = "Quantity"
        elif change.kind is SyncChangeKind.CONTENT:
            inventory_service._push_content(db, client, product, offer_id, settings)
            label = "Listing content"
        else:
            raise ConflictError(
                "Pushing locally does not apply to this change.",
                code=CODE_ACTION_NOT_SUPPORTED,
                details={"change_id": change.id, "kind": change.kind.value},
            )
    except EbayError:
        # eBay refused: leave the change open so the operator can retry or pull instead.
        db.rollback()
        raise
    listing.updated_at = now
    _finish(change, SyncChangeResolution.PUSHED_TO_EBAY, now)
    recompute_drift_fields(db, listing)
    return f"{label} pushed to eBay."


def _mark_ended(
    db: Session,
    change: ListingSyncChange,
    product: Product,
    listing: ProductListing | None,
    now: datetime,
) -> str:
    from app.services import approval_service

    if product.status is not ProductStatus.ENDED:
        approval_service.record_status(
            db,
            product,
            ProductStatus.ENDED,
            reason="Marked ended from Seller Hub sync changes",
            actor=StatusActor.USER,
        )
    product.ended_at = product.ended_at or now
    if listing is not None:
        listing.offer_status = OfferStatus.ENDED
        listing.missing_on_ebay_at = None
    mark_listing_ended(product, listing, now=now)
    _finish(change, SyncChangeResolution.MARKED_ENDED, now)
    return "Listing marked ended."


def apply_content_field(product: Product, field: str, value: Any) -> None:
    """Write one eBay content value onto the product without running the copy validators."""
    if field == "title":
        product.title = None if value is None else str(value)
    elif field == "description":
        product.description = None if value is None else str(value)
    elif field == "item_specifics":
        product.item_specifics = dict(value) if isinstance(value, dict) else {}
    elif field == "condition_code":
        product.condition_code = None if value is None else str(value)
    elif field == "category_id":
        product.category_id = None if value is None else str(value)
    else:
        raise ConflictError(
            f"Content field {field!r} cannot be pulled.",
            code=CODE_ACTION_NOT_SUPPORTED,
            details={"field": field},
        )


__all__ = [
    "ACTION_ACKNOWLEDGE",
    "ACTION_MARK_ENDED",
    "ACTION_PULL_LOCALLY",
    "ACTION_PUSH_LOCAL",
    "CODE_ACTION_NOT_SUPPORTED",
    "CODE_CHANGE_NOT_OPEN",
    "CODE_NOT_LIVE_FOR_PUSH",
    "CONTENT_DRIFT_FIELDS",
    "OPEN_RESOLUTION",
    "ResolveAction",
    "ResolveOutcome",
    "apply_content_field",
    "find_open_change",
    "list_changes",
    "mark_listing_ended",
    "recompute_drift_fields",
    "record_change",
    "resolve_change",
    "resolve_open_changes",
    "upsert_open_change",
]
