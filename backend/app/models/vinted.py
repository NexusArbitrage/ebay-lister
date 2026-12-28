"""Vinted via Dotb: the account/order/event mirror and the invoicing ledger.

Phase 1A is **read-only**: every row here is written by :mod:`app.services.vinted.sync` from
the Dotb Public REST API v1 (or, for events, by the dormant webhook receiver), never by a
write back to Vinted. Six tables:

* :class:`VintedAccount` — one row per Vinted account Dotb reports (``GET /accounts``), with
  the ``desktop`` / ``bridge`` connection state and the token's scopes.
* :class:`VintedOrder` — one row per Dotb order (``GET /orders``), unique on the Dotb uuid.
  Money is integer cents in the order's own currency (``payout_cents`` may be negative);
  ``lifecycle_state`` is **our** derived money-cycle state (see
  :class:`~app.db.enums.VintedOrderLifecycle`) and ``delivered_at`` / ``estimated_clear_at`` /
  ``cleared_at`` / ``refunded_at`` / ``cancelled_at`` record when each transition happened.
  ``withdrawn_at`` is reserved for Phase 2. ``raw`` keeps the last payload Dotb sent.
* :class:`VintedOrderItem` — the order's line items, unique on the Dotb item id and upserted
  in place (an item removed from the order is deleted). ``product_id`` links the local
  product by SKU: re-derived whenever ``sku`` is non-blank, preserved when it is blank.
* :class:`VintedEvent` — mirrored Dotb events (``GET /events`` or webhook deliveries),
  deduplicated on the Dotb event id so both sources share one key. ``source`` is plain
  ``String(16)``: ``POLL`` or ``WEBHOOK``.
* :class:`VintedSyncRun` — one audit row per sync: window, counts, Dotb calls and errors.
* :class:`VintedInvoice` — the Phase 1B invoicing ledger (invoices and credit notes),
  created in ``0018``: unique ``invoice_number``, unique ``(doc_type, sequence_number)`` and a
  CHECK that ``gross_cents = net_cents + vat_cents`` (no non-negative CHECK — a credit note's
  amounts are negated). Migration ``0019`` adds ``tax_point_date``, ``related_invoice_id``,
  the ``lines`` / ``vat_breakdown`` snapshots, the frozen ``notes`` footer and the unique
  ``(order_id, doc_type)`` index. Migration ``0020`` adds ``tax_point_source``
  (``PAYOUT`` / ``REFUND`` / ``ISSUED``).
* :class:`VintedPayout` — the Phase 2A cash-basis withdrawal ledger (migration ``0020``): one
  row per bank withdrawal, unique on the deterministic ``row_hash`` so a re-imported statement
  is a no-op. A payout is reconciled exactly when
  ``difference_cents = amount_cents − (allocated_orders_cents + adjustments_cents) == 0``.
  ``vinted_orders.vinted_payout_id`` links the orders it batched (and ``withdrawn_at`` is
  stamped from its ``payout_date``); ``vinted_invoices.tax_point_date`` is the cash-basis tax
  point, so the invoice is dated by the withdrawal and not by the issue moment.
* :class:`VintedPayoutAdjustment` — the signed non-order lines of a withdrawal (``PROMO_FEE``,
  ``BUMP``, ``WARDROBE_SPOTLIGHT``, ``BALANCE_SPEND``, ``OTHER``), cascaded with the payout.
* :class:`VintedListing` — the Stage 2A listing bridge (migration ``0026``): one row per item
  we prepare for Vinted from a local product. ``dotb_item_id`` / ``vinted_id`` are the durable
  evidence a listing exists on Dotb / on Vinted (see ``ROADMAP.md`` P2-12: a Vinted publish
  needs both). ``status`` is **our** ladder (``LOCAL`` → ``PENDING`` → ``VINTED_DRAFT`` /
  ``SCHEDULED`` → ``LIVE``), and the schedule bookkeeping (``schedule_*``, ``publish_at``) is
  filled in by Stage 2B. Migration ``0026`` also adds ``vinted_accounts.is_selling`` /
  ``is_default_selling`` (the selling-account lock) and the two Stage 2B listing counters on
  ``vinted_sync_runs``.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow
from app.db.enums import (
    SyncRunStatus,
    SyncTrigger,
    VintedEventStatus,
    VintedInvoiceDocType,
    VintedListingSource,
    VintedListingStatus,
    VintedOrderLifecycle,
    VintedVatTreatment,
    enum_type,
)

if TYPE_CHECKING:
    from app.models.product import Product


class VintedAccount(Base):
    """One Vinted account Dotb reports for this token (``GET /accounts``)."""

    __tablename__ = "vinted_accounts"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: Dotb's account uuid (unique — the natural key of every sync upsert).
    dotb_account_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    login: Mapped[str | None] = mapped_column(sa.String(128))
    #: Vinted's numeric account id.
    vinted_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    country: Mapped[str | None] = mapped_column(sa.String(8))
    #: ``desktop`` (Dotb Desktop profile) or ``bridge`` (the browser extension).
    channel: Mapped[str | None] = mapped_column(sa.String(16))
    #: ``desktop`` block: is the profile connected right now, and when was it last seen.
    desktop_connected: Mapped[bool | None] = mapped_column(sa.Boolean)
    desktop_last_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: ``bridge`` block: is the extension live right now, and when was it last seen.
    bridge_connected: Mapped[bool | None] = mapped_column(sa.Boolean)
    bridge_last_seen_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: ``DOTB_API_SCOPES`` at the time of the sync (informational — what the token can read).
    token_scopes: Mapped[str | None] = mapped_column(sa.Text)
    #: The selling-account lock (migration 0026): ``is_selling`` marks an account listings may
    #: be created on, ``is_default_selling`` picks the one pre-selected in the UI. Both default
    #: ``False``: an account is opted in by the owner, never by a sync.
    is_selling: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )
    is_default_selling: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.text("0")
    )
    first_seen_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    last_synced_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    raw: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)

    orders: Mapped[list[VintedOrder]] = relationship(back_populates="account")

    __table_args__ = (
        sa.UniqueConstraint("dotb_account_id", name="uq_vinted_accounts_dotb_account_id"),
        sa.Index("ix_vinted_accounts_login", "login"),
    )


class VintedOrder(Base):
    """One Vinted order as Dotb mirrors it (``GET /orders``)."""

    __tablename__ = "vinted_orders"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: Dotb's order uuid — the natural key every sync upsert (and ``GET /orders/{id}``) uses.
    dotb_order_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    account_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("vinted_accounts.id", ondelete="SET NULL")
    )
    #: The withdrawal that batched this order (migration 0020); ``None`` = not yet batched.
    vinted_payout_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("vinted_payouts.id", ondelete="SET NULL")
    )
    account_login: Mapped[str | None] = mapped_column(sa.String(128))
    #: Buyer display fields (the full buyer block lives in ``raw``).
    buyer_login: Mapped[str | None] = mapped_column(sa.String(128))
    buyer_name: Mapped[str | None] = mapped_column(sa.String(255))
    buyer_country_code: Mapped[str | None] = mapped_column(sa.String(8))
    customer_id: Mapped[str | None] = mapped_column(sa.String(64))
    title: Mapped[str | None] = mapped_column(sa.String(512))
    #: Vinted's raw status and Dotb's normalized status, verbatim.
    status: Mapped[str | None] = mapped_column(sa.String(32))
    normalized_status: Mapped[str | None] = mapped_column(sa.String(32))
    transaction_user_status: Mapped[str | None] = mapped_column(sa.String(64))
    #: Our derived money-cycle state (the CHECK doubles as a typo guard).
    lifecycle_state: Mapped[VintedOrderLifecycle] = mapped_column(
        enum_type(VintedOrderLifecycle, "ck_vinted_orders_lifecycle_state"),
        nullable=False,
        default=VintedOrderLifecycle.IN_TRANSIT,
        server_default=VintedOrderLifecycle.IN_TRANSIT.value,
    )
    order_date: Mapped[datetime | None] = mapped_column(sa.DateTime)
    status_updated_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    shipping_deadline_date: Mapped[datetime | None] = mapped_column(sa.DateTime)
    ready_for_pickup_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: The lifecycle transition timestamps. ``withdrawn_at`` is reserved for Phase 2.
    delivered_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    estimated_clear_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    cleared_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    refunded_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    cancelled_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    withdrawn_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    # --- money (integer cents in ``currency``; ``payout_cents`` may be negative) ---- #
    currency: Mapped[str | None] = mapped_column(sa.String(8))
    original_price_cents: Mapped[int | None] = mapped_column(sa.Integer)
    subtotal_cents: Mapped[int | None] = mapped_column(sa.Integer)
    subtotal_vat_cents: Mapped[int | None] = mapped_column(sa.Integer)
    shipping_cents: Mapped[int | None] = mapped_column(sa.Integer)
    shipping_vat_cents: Mapped[int | None] = mapped_column(sa.Integer)
    service_fee_cents: Mapped[int | None] = mapped_column(sa.Integer)
    vat_rate: Mapped[str | None] = mapped_column(sa.String(16))
    payout_cents: Mapped[int | None] = mapped_column(sa.Integer)
    gross_profit_cents: Mapped[int | None] = mapped_column(sa.Integer)
    total_cost_cents: Mapped[int | None] = mapped_column(sa.Integer)
    item_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    # --- identifiers --------------------------------------------------------------- #
    #: Dotb's ``invoice_id`` on the order (not our own invoicing ledger).
    dotb_invoice_id: Mapped[str | None] = mapped_column(sa.String(64))
    vinted_order_uuid: Mapped[str | None] = mapped_column(sa.String(64))
    vinted_transaction_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    vinted_conversation_uuid: Mapped[str | None] = mapped_column(sa.String(64))
    vinted_conversation_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    # --- shipping / note ------------------------------------------------------------ #
    carrier_name: Mapped[str | None] = mapped_column(sa.String(64))
    tracking_code: Mapped[str | None] = mapped_column(sa.String(128))
    tracking_url: Mapped[str | None] = mapped_column(sa.String(512))
    shipping_label_url: Mapped[str | None] = mapped_column(sa.String(1024))
    note: Mapped[str | None] = mapped_column(sa.String(500))
    ship_name: Mapped[str | None] = mapped_column(sa.String(128))
    ship_line1: Mapped[str | None] = mapped_column(sa.String(255))
    ship_line2: Mapped[str | None] = mapped_column(sa.String(255))
    ship_city: Mapped[str | None] = mapped_column(sa.String(128))
    ship_postal_code: Mapped[str | None] = mapped_column(sa.String(32))
    ship_country_code: Mapped[str | None] = mapped_column(sa.String(8))
    #: The two timestamps the mirror carries — no redundant created_at/updated_at.
    first_seen_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    last_synced_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    raw: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)

    account: Mapped[VintedAccount | None] = relationship(back_populates="orders")
    payout: Mapped[VintedPayout | None] = relationship(back_populates="orders")
    items: Mapped[list[VintedOrderItem]] = relationship(
        back_populates="order",
        cascade="all, delete-orphan",
        order_by="VintedOrderItem.id",
    )

    __table_args__ = (
        sa.UniqueConstraint("dotb_order_id", name="uq_vinted_orders_dotb_order_id"),
        sa.Index("ix_vinted_orders_account", "account_id"),
        sa.Index("ix_vinted_orders_normalized_status", "normalized_status"),
        sa.Index("ix_vinted_orders_lifecycle_state", "lifecycle_state"),
        sa.Index("ix_vinted_orders_order_date", "order_date"),
        sa.Index("ix_vinted_orders_estimated_clear_at", "estimated_clear_at"),
        sa.Index("ix_vinted_orders_payout", "vinted_payout_id"),
    )


class VintedOrderItem(Base):
    """One line item of a Vinted order, linked to the local product by SKU."""

    __tablename__ = "vinted_order_items"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    order_id: Mapped[int] = mapped_column(
        sa.ForeignKey("vinted_orders.id", ondelete="CASCADE"), nullable=False
    )
    #: Dotb's item uuid — the key the sync upserts on (items removed from the order go).
    dotb_order_item_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    vinted_item_id: Mapped[str | None] = mapped_column(sa.String(64))
    vinted_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    title: Mapped[str | None] = mapped_column(sa.String(512))
    catalog_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    #: The SKU Dotb carries for the item; matched against ``products.sku_code``.
    sku: Mapped[str | None] = mapped_column(sa.String(64))
    #: Local product link: set from ``sku`` when non-blank, preserved when blank.
    product_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("products.id", ondelete="SET NULL")
    )
    location: Mapped[str | None] = mapped_column(sa.String(64))
    thumbnail_url: Mapped[str | None] = mapped_column(sa.String(1024))
    supplier_link: Mapped[str | None] = mapped_column(sa.String(1024))
    original_price_cents: Mapped[int | None] = mapped_column(sa.Integer)
    selling_price_cents: Mapped[int | None] = mapped_column(sa.Integer)
    purchase_price_cents: Mapped[int | None] = mapped_column(sa.Integer)
    currency: Mapped[str | None] = mapped_column(sa.String(8))
    #: Per-order VAT override (migration 0019): ``STANDARD`` / ``ZERO`` or ``NULL`` = inherit.
    #: Locked once the order has an invoice — the document snapshots the treatment it used.
    vat_treatment_override: Mapped[VintedVatTreatment | None] = mapped_column(
        enum_type(VintedVatTreatment, "ck_vinted_order_items_vat_treatment"), nullable=True
    )
    first_seen_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    last_synced_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    order: Mapped[VintedOrder] = relationship(back_populates="items")

    __table_args__ = (
        sa.UniqueConstraint(
            "dotb_order_item_id", name="uq_vinted_order_items_dotb_order_item_id"
        ),
        sa.Index("ix_vinted_order_items_order", "order_id"),
        sa.Index("ix_vinted_order_items_sku", "sku"),
        sa.Index("ix_vinted_order_items_product", "product_id"),
    )


class VintedEvent(Base):
    """One mirrored Dotb event (polled via ``GET /events`` or delivered by webhook)."""

    __tablename__ = "vinted_events"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: Dotb's event id. Webhook deliveries use the body's ``id`` (falling back to the
    #: ``webhook-id`` header) so both sources dedupe on the same key.
    event_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: ``POLL`` or ``WEBHOOK`` — plain ``String(16)`` on purpose (not a CHECK enum).
    source: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="POLL", server_default="POLL"
    )
    event_type: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: The Dotb order the event refers to, when one could be extracted (no FK: the event
    #: can arrive before the order row exists).
    dotb_order_id: Mapped[str | None] = mapped_column(sa.String(64))
    #: Dotb's ``created_at`` for the event.
    created_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    received_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    status: Mapped[VintedEventStatus] = mapped_column(
        enum_type(VintedEventStatus, "ck_vinted_events_status"),
        nullable=False,
        default=VintedEventStatus.PENDING,
        server_default=VintedEventStatus.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    processed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    error: Mapped[str | None] = mapped_column(sa.Text)
    payload: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)

    __table_args__ = (
        sa.UniqueConstraint("event_id", name="uq_vinted_events_event_id"),
        sa.Index("ix_vinted_events_type", "event_type"),
        sa.Index("ix_vinted_events_status", "status"),
        sa.Index("ix_vinted_events_order", "dotb_order_id"),
        sa.Index("ix_vinted_events_created_at", "created_at"),
    )


class VintedSyncRun(Base):
    """One Vinted sync: window, counts, Dotb calls spent and any errors."""

    __tablename__ = "vinted_sync_runs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    trigger: Mapped[SyncTrigger] = mapped_column(
        enum_type(SyncTrigger, "ck_vinted_sync_runs_trigger"),
        nullable=False,
        default=SyncTrigger.MANUAL,
        server_default=SyncTrigger.MANUAL.value,
    )
    status: Mapped[SyncRunStatus] = mapped_column(
        enum_type(SyncRunStatus, "ck_vinted_sync_runs_status"),
        nullable=False,
        default=SyncRunStatus.RUNNING,
        server_default=SyncRunStatus.RUNNING.value,
    )
    window_start: Mapped[datetime | None] = mapped_column(sa.DateTime)
    window_end: Mapped[datetime | None] = mapped_column(sa.DateTime)
    accounts_synced: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    orders_fetched: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    orders_created: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    orders_upserted: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    items_upserted: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    items_removed: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    products_linked: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    events_fetched: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    events_processed: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    events_ignored: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    events_failed: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    orders_cleared: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: Invoices auto-issued by this run (migration 0019; 0 Dotb calls).
    invoices_issued: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: Credit notes auto-issued by this run for refunded/cancelled invoiced orders (0019).
    credit_notes_issued: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: Wardrobe rows read and listings upserted by this run (migration 0026; Stage 2B fills
    #: them — a Phase 1A sync leaves both at 0 because it mirrors orders, not listings).
    listings_fetched: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    listings_upserted: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    dotb_calls: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    errors: Mapped[list[str] | None] = mapped_column(sa.JSON)
    started_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    __table_args__ = (
        sa.Index("ix_vinted_sync_runs_started_at", "started_at"),
        sa.Index("ix_vinted_sync_runs_status", "status"),
    )


class VintedInvoice(Base):
    """The Phase 1B invoicing ledger: one invoice or credit note (written from Phase 1B)."""

    __tablename__ = "vinted_invoices"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: The order the document explains (kept if the order row is later removed).
    order_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("vinted_orders.id", ondelete="SET NULL")
    )
    #: The human-facing number, e.g. ``VIN-0001`` — unique across both doc types.
    invoice_number: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    doc_type: Mapped[VintedInvoiceDocType] = mapped_column(
        enum_type(VintedInvoiceDocType, "ck_vinted_invoices_doc_type"),
        nullable=False,
        default=VintedInvoiceDocType.INVOICE,
        server_default=VintedInvoiceDocType.INVOICE.value,
    )
    #: The per-doc-type counter value (unique within its doc type).
    sequence_number: Mapped[int | None] = mapped_column(sa.Integer)
    issued_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: The HMRC tax point (migration 0019): ``NULL`` until Phase 2 populates it from the
    #: payment/refund settlement — under UK VAT Cash Accounting it is the payment date, and
    #: the PDF prints the cash-accounting wording while this is empty.
    tax_point_date: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: Where ``tax_point_date`` came from (migration 0020): ``PAYOUT``, ``REFUND`` or
    #: ``ISSUED`` (a credit-note fallback dated by its issue moment).
    tax_point_source: Mapped[str | None] = mapped_column(sa.String(16))
    currency: Mapped[str] = mapped_column(
        sa.String(8), nullable=False, default="GBP", server_default="GBP"
    )
    #: All three may be negative on a ``CREDIT_NOTE`` (0018 placed no non-negative CHECK).
    net_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    vat_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    gross_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: The VAT rate(s) printed on the document: ``"20"``, ``"0"`` or ``"MIXED"``.
    vat_rate: Mapped[str | None] = mapped_column(sa.String(16))
    #: The invoice a ``CREDIT_NOTE`` cancels (migration 0019); ``NULL`` on an invoice.
    related_invoice_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("vinted_invoices.id", ondelete="SET NULL")
    )
    #: Snapshot of the lines at issue time (migration 0019): identity, treatment, rate and
    #: the apportioned integer-cent amounts, so the document can be reprinted unchanged.
    lines: Mapped[list[dict[str, Any]] | None] = mapped_column(sa.JSON)
    #: Snapshot of the per-rate totals printed in the VAT breakdown (migration 0019).
    vat_breakdown: Mapped[list[dict[str, Any]] | None] = mapped_column(sa.JSON)
    #: The footer note frozen at issue time (migration 0019) — a credit note copies its
    #: invoice's snapshot, so a later settings edit never rewrites an issued document.
    notes: Mapped[str | None] = mapped_column(sa.Text)
    #: Snapshots of the seller identity and buyer/order at issue time.
    seller_snapshot: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    buyer_snapshot: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    order: Mapped[VintedOrder | None] = relationship()
    related_invoice: Mapped[VintedInvoice | None] = relationship(remote_side="VintedInvoice.id")

    __table_args__ = (
        sa.UniqueConstraint("invoice_number", name="uq_vinted_invoices_invoice_number"),
        sa.UniqueConstraint(
            "doc_type", "sequence_number", name="uq_vinted_invoices_doc_sequence"
        ),
        sa.CheckConstraint(
            "gross_cents = net_cents + vat_cents", name="ck_vinted_invoices_gross_cents"
        ),
        #: One document of each type per order (migration 0019): an order is invoiced once and
        #: its invoice is credited at most once. Multiple ``NULL`` order ids stay legal.
        sa.Index("uq_vinted_invoices_order_doc", "order_id", "doc_type", unique=True),
        sa.Index("ix_vinted_invoices_order", "order_id"),
        sa.Index("ix_vinted_invoices_issued_at", "issued_at"),
        sa.Index("ix_vinted_invoices_related", "related_invoice_id"),
    )


class VintedPayout(Base):
    """One bank withdrawal from Vinted (Phase 2A, migration 0020) — the cash-basis ledger."""

    __tablename__ = "vinted_payouts"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: The date the money left Vinted / landed in the bank, stored at 00:00 UTC.
    payout_date: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False)
    #: Signed integer cents in ``currency`` (a payout is positive; a clawback may not be).
    amount_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    currency: Mapped[str] = mapped_column(
        sa.String(8), nullable=False, default="GBP", server_default="GBP"
    )
    #: ``CSV`` (a bank statement import) or ``MANUAL`` (the one-click Record withdrawal flow).
    source: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="CSV", server_default="CSV"
    )
    bank_reference: Mapped[str | None] = mapped_column(sa.String(255))
    description: Mapped[str | None] = mapped_column(sa.String(512))
    #: The Dotb account the owner attributed the withdrawal to, when they picked one.
    dotb_account_id: Mapped[str | None] = mapped_column(sa.String(64))
    #: Deterministic fingerprint of the row, UNIQUE — a re-imported statement changes nothing.
    row_hash: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: The three totals the CHECK locks together:
    #: ``difference_cents = amount_cents - (allocated_orders_cents + adjustments_cents)``.
    allocated_orders_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    adjustments_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    difference_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    adjustments: Mapped[list[VintedPayoutAdjustment]] = relationship(
        back_populates="payout",
        cascade="all, delete-orphan",
        order_by="VintedPayoutAdjustment.id",
    )
    orders: Mapped[list[VintedOrder]] = relationship(
        back_populates="payout", order_by="VintedOrder.id"
    )

    @property
    def reconciled(self) -> bool:
        """``True`` when the orders plus the adjustments add up to the banked amount."""
        return int(self.difference_cents or 0) == 0

    __table_args__ = (
        sa.UniqueConstraint("row_hash", name="uq_vinted_payouts_row_hash"),
        sa.CheckConstraint(
            "difference_cents = amount_cents - (allocated_orders_cents + adjustments_cents)",
            name="ck_vinted_payouts_difference",
        ),
        sa.Index("ix_vinted_payouts_payout_date", "payout_date"),
        sa.Index("ix_vinted_payouts_source", "source"),
    )


class VintedPayoutAdjustment(Base):
    """One signed non-order line of a withdrawal (a promo fee, a bump, a balance spend…)."""

    __tablename__ = "vinted_payout_adjustments"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    vinted_payout_id: Mapped[int] = mapped_column(
        sa.ForeignKey("vinted_payouts.id", ondelete="CASCADE"), nullable=False
    )
    #: ``PROMO_FEE`` / ``BUMP`` / ``WARDROBE_SPOTLIGHT`` / ``BALANCE_SPEND`` / ``OTHER`` —
    #: plain ``String(32)`` on purpose, so an unknown type never aborts an import.
    adjustment_type: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    description: Mapped[str] = mapped_column(
        sa.String(255), nullable=False, default="", server_default=""
    )
    #: Signed integer cents: an addition to the withdrawal is positive, a deduction negative.
    amount_cents: Mapped[int] = mapped_column(sa.Integer, nullable=False)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    payout: Mapped[VintedPayout] = relationship(back_populates="adjustments")

    __table_args__ = (
        sa.Index("ix_vinted_payout_adjustments_payout", "vinted_payout_id"),
    )


class VintedListing(Base):
    """One item on its way to Vinted — the Stage 2A listing bridge (migration ``0026``).

    The three identities are deliberately separate columns, because each one is a *different*
    promise:

    * ``dotb_item_id`` (unique) — Dotb accepted the pending item (``POST /items``). Until it is
      set, nothing exists outside this database;
    * ``vinted_id`` (unique, nullable) — Vinted has the listing (Dotb sets it once the item is
      imported). ``NULL`` means "not on Vinted", which is exactly what the roadmap's
      draft-first rule keys on;
    * ``sku_code`` / ``product_id`` — the local product the row was built from (``SET NULL``:
      deleting the product must not delete the audit trail of what was published).

    ``status`` is our own ladder, never a copy of Dotb's ``status`` (that is kept verbatim in
    ``dotb_item_status``). ``item_payload`` is the exact JSON body last sent to Dotb — the
    audit of what we asked for, while ``raw`` keeps the last item Dotb answered with.
    """

    __tablename__ = "vinted_listings"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)

    # --- identity --------------------------------------------------------------- #
    product_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("products.id", ondelete="SET NULL")
    )
    sku_code: Mapped[str | None] = mapped_column(sa.String(64))
    #: The mirrored account the item was created on (``SET NULL`` keeps the row if it goes).
    account_id: Mapped[int | None] = mapped_column(
        sa.ForeignKey("vinted_accounts.id", ondelete="SET NULL")
    )
    #: Dotb's account uuid — every ``/items`` call is scoped by it, so it is kept verbatim.
    dotb_account_id: Mapped[str | None] = mapped_column(sa.String(64))
    #: Dotb's item uuid: ``POST /items`` returns it and every later call takes it.
    dotb_item_id: Mapped[str | None] = mapped_column(sa.String(64))
    #: Vinted's numeric listing id — ``NULL`` until the item is on Vinted.
    vinted_id: Mapped[int | None] = mapped_column(sa.BigInteger)

    # --- lifecycle -------------------------------------------------------------- #
    source: Mapped[VintedListingSource] = mapped_column(
        enum_type(VintedListingSource, "ck_vinted_listings_source"),
        nullable=False,
        default=VintedListingSource.LOCAL,
        server_default=VintedListingSource.LOCAL.value,
    )
    status: Mapped[VintedListingStatus] = mapped_column(
        enum_type(VintedListingStatus, "ck_vinted_listings_status"),
        nullable=False,
        default=VintedListingStatus.LOCAL,
        server_default=VintedListingStatus.LOCAL.value,
    )
    #: Dotb's own ``status`` (``pending`` / ``imported``) and Vinted's wardrobe status
    #: (``active`` / ``draft`` / ``sold`` …), verbatim — ours is ``status`` above.
    dotb_item_status: Mapped[str | None] = mapped_column(sa.String(32))
    vinted_status: Mapped[str | None] = mapped_column(sa.String(32))
    #: Set when a sync noticed the Dotb item is gone (deleted there, not here).
    missing_on_dotb_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    first_seen_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    last_synced_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    sold_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    # --- payload inputs (what the item is) --------------------------------------- #
    title: Mapped[str | None] = mapped_column(sa.String(255))
    description: Mapped[str | None] = mapped_column(sa.Text)
    #: Integer cents in ``currency`` — the wire format is a decimal string (``"29.90"``).
    price_cents: Mapped[int | None] = mapped_column(sa.Integer)
    currency: Mapped[str | None] = mapped_column(sa.String(8))
    catalog_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    brand_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    brand_text: Mapped[str | None] = mapped_column(sa.String(120))
    #: Vinted condition id (``GET /catalogs/{id}/options`` → ``conditions``).
    status_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    size_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    package_size_id: Mapped[int | None] = mapped_column(sa.BigInteger)
    color_ids: Mapped[list[int] | None] = mapped_column(sa.JSON)
    #: ``[{"code": "skirt_length", "ids": [392]}]`` — replaced whole on PATCH.
    item_attributes: Mapped[list[dict[str, Any]] | None] = mapped_column(sa.JSON)
    model: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    parcel: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    #: Dotb-only inventory fields (never sent to Vinted).
    location: Mapped[str | None] = mapped_column(sa.String(64))
    purchase_price_cents: Mapped[int | None] = mapped_column(sa.Integer)

    # --- photo bookkeeping ------------------------------------------------------- #
    #: How many photos Dotb accepted for this item (the photo set is **append-only** there).
    photos_synced: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: SHA-1 of the ordered ``photo.id:revision`` list that was uploaded — a local reorder or
    #: re-crop changes the fingerprint, and that is what a re-push compares.
    photos_fingerprint: Mapped[str | None] = mapped_column(sa.String(64))
    #: Dotb's ``photos`` array verbatim (``image_no`` + ``url``, which may be null).
    dotb_photos: Mapped[list[dict[str, Any]] | None] = mapped_column(sa.JSON)

    # --- scheduling (Stage 2B fills these) --------------------------------------- #
    schedule_id: Mapped[str | None] = mapped_column(sa.String(64))
    schedule_status: Mapped[str | None] = mapped_column(sa.String(32))
    #: Whether the queued publish goes live (``true``) or leaves a Vinted draft (``false``).
    publish_wanted: Mapped[bool | None] = mapped_column(sa.Boolean)
    publish_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    schedule_finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    schedule_error_code: Mapped[str | None] = mapped_column(sa.String(64))
    schedule_error_detail: Mapped[str | None] = mapped_column(sa.Text)

    # --- audit -------------------------------------------------------------------- #
    #: The JSON body last sent to Dotb (the item fields only — never a token).
    item_payload: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    raw: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    product: Mapped[Product | None] = relationship()
    account: Mapped[VintedAccount | None] = relationship()

    __table_args__ = (
        sa.UniqueConstraint("dotb_item_id", name="uq_vinted_listings_dotb_item_id"),
        sa.UniqueConstraint("vinted_id", name="uq_vinted_listings_vinted_id"),
        sa.CheckConstraint(
            "price_cents IS NULL OR price_cents >= 0",
            name="ck_vinted_listings_price_cents_non_negative",
        ),
        sa.CheckConstraint(
            "purchase_price_cents IS NULL OR purchase_price_cents >= 0",
            name="ck_vinted_listings_purchase_price_cents_non_negative",
        ),
        sa.Index("ix_vinted_listings_product", "product_id"),
        sa.Index("ix_vinted_listings_sku_code", "sku_code"),
        sa.Index("ix_vinted_listings_account", "account_id"),
        sa.Index("ix_vinted_listings_status", "status"),
        sa.Index("ix_vinted_listings_publish_at", "publish_at"),
    )


__all__ = [
    "VintedAccount",
    "VintedEvent",
    "VintedInvoice",
    "VintedListing",
    "VintedOrder",
    "VintedOrderItem",
    "VintedPayout",
    "VintedPayoutAdjustment",
    "VintedSyncRun",
]
