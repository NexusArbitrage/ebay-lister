"""Vinted service — **read-only** views over the mirror, plus the two settings seed documents.

Phase 1A reads; nothing here talks to Dotb. The only Dotb call is ``POST /vinted/sync``, which
goes through :func:`app.services.vinted.sync.sync_vinted`.

The two constants below are the *default documents* for the settings rows migration ``0018``
seeds (``accounting.seller_identity`` and ``accounting.vinted_invoicing``). Phase 1B adds the
normalisers and the invoicing flows that consume them; until then they exist so the seed, the
tests and the conftest reset share one contract.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import NotFoundError
from app.db.enums import (
    VintedEventStatus,
    VintedInvoiceDocType,
    VintedListingStatus,
    VintedOrderLifecycle,
)
from app.models.vinted import (
    VintedAccount,
    VintedEvent,
    VintedInvoice,
    VintedListing,
    VintedOrder,
    VintedOrderItem,
    VintedSyncRun,
)
from app.services import settings_service

#: ``app_settings`` key holding the seller identity printed on Vinted invoices (migration 0018).
SELLER_IDENTITY_KEY = "accounting.seller_identity"
SELLER_IDENTITY_DESCRIPTION = (
    "Seller identity printed on Vinted invoices: legal/trading name, address, VAT and "
    "company numbers."
)
#: ``app_settings`` key holding the Vinted invoicing switches and counters (migration 0018).
VINTED_INVOICING_KEY = "accounting.vinted_invoicing"
VINTED_INVOICING_DESCRIPTION = (
    "Vinted invoicing settings: switch, invoice/credit-note prefixes and counters, VAT rate "
    "and when a document is issued."
)
#: ``app_settings`` key holding the Stage 2A listing defaults and pacing (migration 0026).
VINTED_LISTING_KEY = "vinted.listing"
VINTED_LISTING_DESCRIPTION = (
    "Vinted listing defaults: the selling account, catalog/condition defaults, photo and "
    "text limits, and the anti-ban publish spacing window."
)

#: The longest ``q`` search string the service will look at (a LIKE guard, not a limit).
MAX_QUERY_CHARS = 120

#: How many events one order drawer shows at most.
MAX_ORDER_EVENTS = 200


def default_seller_identity() -> dict[str, Any]:
    """A fresh copy of the seeded ``accounting.seller_identity`` document (all blank).

    ``place_of_registration`` (the country the VAT number is registered in) arrived with
    migration 0019; the 0018 columns are unchanged.
    """
    return {
        "legal_name": "",
        "trading_name": "",
        "address_line1": "",
        "address_line2": "",
        "city": "",
        "postal_code": "",
        "country_code": "",
        "email": "",
        "phone": "",
        "vat_registered": False,
        "vat_number": "",
        "company_number": "",
        "place_of_registration": "",
    }


def default_vinted_invoicing() -> dict[str, Any]:
    """A fresh copy of the seeded ``accounting.vinted_invoicing`` document (off by default).

    The three Phase 1B keys (migration 0019) are: ``zero_rated_catalog_ids`` (Vinted catalog
    ids that are zero-rated when nothing more specific says otherwise),
    ``auto_issue_on_sync`` (issue due invoices at the end of a sync, 0 Dotb calls) and
    ``hold_unlinked_for_vat_review`` (hold an order whose lines cannot be classified yet).
    """
    return {
        "enabled": False,
        "invoice_prefix": "VIN",
        "next_invoice_number": 1,
        "credit_note_prefix": "VCN",
        "next_credit_note_number": 1,
        "vat_rate_pct": 0.0,
        "issue_on": "CLEARED_AVAILABLE",
        "notes": "",
        "zero_rated_catalog_ids": [],
        "auto_issue_on_sync": False,
        "hold_unlinked_for_vat_review": True,
    }


def default_vinted_listing() -> dict[str, Any]:
    """A fresh copy of the seeded ``vinted.listing`` document (migration 0026).

    ``selling_account_id`` is a Dotb account uuid (blank = "use the account flagged
    ``is_default_selling``"); ``default_package_size_id`` is ``None`` on purpose — that means
    "the catalog's ``standard: true`` package size". The spacing keys are read by
    :class:`~app.services.vinted.pacing.PacingPolicy`; the ``*_max_chars`` and ``max_photos``
    keys are enforced by :mod:`app.services.vinted.listing_mapper` and the photo uploader.
    """
    return {
        "selling_account_id": None,
        "country": "GB",
        "currency": "GBP",
        "default_catalog_id": None,
        "default_status_id": None,
        "default_package_size_id": None,
        "max_photos": 20,
        "title_max_chars": 100,
        "description_max_chars": 2000,
        "publish_spacing_min_minutes": 8,
        "publish_spacing_max_minutes": 25,
        "publish_window_start_hour": 8,
        "publish_window_end_hour": 20,
        "publish_timezone": "Europe/London",
        "max_publishes_per_day": 20,
        "min_lead_minutes": 5,
    }


@dataclass(frozen=True, slots=True)
class OrderPageView:
    """One page of mirrored orders plus the total matching the filters."""

    items: tuple[VintedOrder, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class OrderDetailView:
    """One order with its items and the events recorded against it."""

    order: VintedOrder
    items: tuple[VintedOrderItem, ...]
    events: tuple[VintedEvent, ...]


@dataclass(frozen=True, slots=True)
class EventPageView:
    """One page of mirrored events plus the total matching the filters."""

    items: tuple[VintedEvent, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class VintedOverview:
    """The Vinted page's status strip: configuration, counts and the last sync run."""

    configured: bool
    webhook_configured: bool
    write_enabled: bool
    direct_publish_enabled: bool
    base_url: str
    scopes: tuple[str, ...]
    accounts: int
    orders: int
    by_lifecycle: dict[str, int]
    events: int
    events_pending: int
    last_run: VintedSyncRun | None
    invoices: int = 0
    credit_notes: int = 0
    invoicing_enabled: bool = False
    #: Stage 2A (migration 0026): how many listing rows exist, by our own status ladder.
    listings: int = 0
    listings_by_status: dict[str, int] = field(default_factory=dict)
    #: ``True`` when at least one Vinted account is marked as a selling account.
    selling_account_configured: bool = False


def list_accounts(db: Session) -> list[VintedAccount]:
    """Every mirrored Vinted account, ordered by login (0 Dotb calls)."""
    return list(
        db.scalars(select(VintedAccount).order_by(VintedAccount.login, VintedAccount.id))
    )


def list_orders(
    db: Session,
    *,
    lifecycle_state: VintedOrderLifecycle | None = None,
    status: str | None = None,
    account_id: str | None = None,
    from_date: date | None = None,
    to_date: date | None = None,
    q: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> OrderPageView:
    """One page of mirrored orders, newest first, with the filters the page offers."""
    conditions = []
    if lifecycle_state is not None:
        conditions.append(VintedOrder.lifecycle_state == lifecycle_state)
    normalized = (status or "").strip().lower()
    if normalized:
        conditions.append(func.lower(VintedOrder.normalized_status) == normalized)
    account_uuid = (account_id or "").strip()
    if account_uuid:
        conditions.append(
            VintedOrder.account_id.in_(
                select(VintedAccount.id).where(VintedAccount.dotb_account_id == account_uuid)
            )
        )
    if from_date is not None:
        conditions.append(VintedOrder.order_date >= datetime.combine(from_date, time.min))
    if to_date is not None:
        conditions.append(VintedOrder.order_date <= datetime.combine(to_date, time.max))
    search = (q or "").strip()[:MAX_QUERY_CHARS]
    if search:
        pattern = f"%{search}%"
        conditions.append(
            or_(
                VintedOrder.buyer_login.ilike(pattern),
                VintedOrder.buyer_name.ilike(pattern),
                VintedOrder.title.ilike(pattern),
                VintedOrder.dotb_order_id.ilike(pattern),
                VintedOrder.items.any(VintedOrderItem.sku.ilike(pattern)),
            )
        )

    total = int(
        db.scalar(select(func.count()).select_from(VintedOrder).where(*conditions)) or 0
    )
    statement = (
        select(VintedOrder)
        .where(*conditions)
        .order_by(VintedOrder.order_date.desc().nullslast(), VintedOrder.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return OrderPageView(
        items=tuple(db.scalars(statement)),
        total=total,
        limit=limit,
        offset=offset,
    )


def get_order_detail(db: Session, dotb_order_id: str) -> OrderDetailView:
    """One order with its items and events; ``NotFoundError`` when it was never synced."""
    order = db.scalar(
        select(VintedOrder).where(VintedOrder.dotb_order_id == dotb_order_id.strip())
    )
    if order is None:
        raise NotFoundError(
            f"Vinted order {dotb_order_id!r} is not in the mirror. Run a sync first.",
            details={"dotb_order_id": dotb_order_id},
        )
    items = tuple(
        db.scalars(
            select(VintedOrderItem)
            .where(VintedOrderItem.order_id == order.id)
            .order_by(VintedOrderItem.id)
        )
    )
    events = tuple(
        db.scalars(
            select(VintedEvent)
            .where(VintedEvent.dotb_order_id == order.dotb_order_id)
            .order_by(VintedEvent.created_at.desc().nullslast(), VintedEvent.id.desc())
            .limit(MAX_ORDER_EVENTS)
        )
    )
    return OrderDetailView(order=order, items=items, events=events)


def list_events(
    db: Session,
    *,
    status: VintedEventStatus | None = None,
    event_type: str | None = None,
    limit: int = 100,
    offset: int = 0,
) -> EventPageView:
    """One page of mirrored events, newest first (0 Dotb calls)."""
    conditions = []
    if status is not None:
        conditions.append(VintedEvent.status == status)
    wanted_type = (event_type or "").strip()
    if wanted_type:
        conditions.append(VintedEvent.event_type == wanted_type)
    total = int(db.scalar(select(func.count()).select_from(VintedEvent).where(*conditions)) or 0)
    statement = (
        select(VintedEvent)
        .where(*conditions)
        .order_by(VintedEvent.created_at.desc().nullslast(), VintedEvent.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return EventPageView(
        items=tuple(db.scalars(statement)), total=total, limit=limit, offset=offset
    )


def latest_run(db: Session) -> VintedSyncRun | None:
    """The most recent sync run (``None`` before the first sync)."""
    return db.scalar(select(VintedSyncRun).order_by(VintedSyncRun.id.desc()).limit(1))


def overview(db: Session, settings: Settings) -> VintedOverview:
    """The status strip: configuration flags, mirror counts and the last run (0 calls)."""
    lifecycle_counts = {
        str(state): int(count)
        for state, count in db.execute(
            select(VintedOrder.lifecycle_state, func.count()).group_by(
                VintedOrder.lifecycle_state
            )
        )
    }
    by_lifecycle = {state.value: 0 for state in VintedOrderLifecycle}
    by_lifecycle.update({str(key): count for key, count in lifecycle_counts.items()})
    accounts = int(db.scalar(select(func.count()).select_from(VintedAccount)) or 0)
    orders = int(db.scalar(select(func.count()).select_from(VintedOrder)) or 0)
    events = int(db.scalar(select(func.count()).select_from(VintedEvent)) or 0)
    events_pending = int(
        db.scalar(
            select(func.count())
            .select_from(VintedEvent)
            .where(VintedEvent.status == VintedEventStatus.PENDING)
        )
        or 0
    )
    invoices = int(
        db.scalar(
            select(func.count())
            .select_from(VintedInvoice)
            .where(VintedInvoice.doc_type == VintedInvoiceDocType.INVOICE)
        )
        or 0
    )
    credit_notes = int(
        db.scalar(
            select(func.count())
            .select_from(VintedInvoice)
            .where(VintedInvoice.doc_type == VintedInvoiceDocType.CREDIT_NOTE)
        )
        or 0
    )
    stored_invoicing = settings_service.get_value(db, VINTED_INVOICING_KEY, {})
    invoicing_enabled = bool(
        stored_invoicing.get("enabled") if isinstance(stored_invoicing, dict) else False
    )
    listing_counts = {
        str(state): int(count)
        for state, count in db.execute(
            select(VintedListing.status, func.count()).group_by(VintedListing.status)
        )
    }
    listings_by_status = {state.value: 0 for state in VintedListingStatus}
    listings_by_status.update({str(key): count for key, count in listing_counts.items()})
    listings = int(db.scalar(select(func.count()).select_from(VintedListing)) or 0)
    selling_account_configured = bool(
        db.scalar(
            select(func.count())
            .select_from(VintedAccount)
            .where(VintedAccount.is_selling.is_(True))
        )
        or 0
    )
    return VintedOverview(
        configured=settings.dotb_configured,
        webhook_configured=settings.dotb_webhook_configured,
        write_enabled=bool(settings.vinted_write_enabled),
        direct_publish_enabled=bool(settings.vinted_direct_publish_enabled),
        base_url=settings.dotb_base_url,
        scopes=tuple(settings.vinted_scope_list),
        accounts=accounts,
        orders=orders,
        by_lifecycle=by_lifecycle,
        events=events,
        events_pending=events_pending,
        last_run=latest_run(db),
        invoices=invoices,
        credit_notes=credit_notes,
        invoicing_enabled=invoicing_enabled,
        listings=listings,
        listings_by_status=listings_by_status,
        selling_account_configured=selling_account_configured,
    )


__all__ = [
    "MAX_ORDER_EVENTS",
    "MAX_QUERY_CHARS",
    "SELLER_IDENTITY_DESCRIPTION",
    "SELLER_IDENTITY_KEY",
    "VINTED_INVOICING_DESCRIPTION",
    "VINTED_INVOICING_KEY",
    "VINTED_LISTING_DESCRIPTION",
    "VINTED_LISTING_KEY",
    "EventPageView",
    "OrderDetailView",
    "OrderPageView",
    "VintedOverview",
    "default_seller_identity",
    "default_vinted_invoicing",
    "default_vinted_listing",
    "get_order_detail",
    "latest_run",
    "list_accounts",
    "list_events",
    "list_orders",
    "overview",
]
