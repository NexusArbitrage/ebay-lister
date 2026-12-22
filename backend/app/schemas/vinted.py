"""Vinted (via Dotb) schemas — the mirror views, the invoicing ledger and the sync payloads.

Money is integer cents in the order's own ``currency`` (``payout_cents`` may be negative);
timestamps are UTC and serialise with an explicit offset (``UtcDatetime``). Nothing here is
a write to Vinted: the Phase 1B request schemas (``VintedInvoiceGenerateRequest``,
``VintedOrderItemVatUpdate``) and the Phase 2A payout schemas (``VintedPayoutCreateRequest``,
``VintedBankCsvImportRequest`` …) only touch the local mirror and the local ledger (0 Dotb
calls), and the provider's write methods still refuse while ``VINTED_WRITE_ENABLED=false``.
"""

from __future__ import annotations

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.db.enums import (
    VintedEventStatus,
    VintedInvoiceDocType,
    VintedOrderLifecycle,
    VintedVatTreatment,
)
from app.schemas.common import UtcDatetime

SyncRunStatus = Literal["RUNNING", "COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"]
SyncTrigger = Literal["MANUAL", "WORKER"]


class VintedAccountRead(BaseModel):
    """One mirrored Vinted account (``GET /accounts``)."""

    model_config = ConfigDict(from_attributes=True)

    dotb_account_id: str
    login: str | None = None
    vinted_id: int | None = None
    country: str | None = None
    channel: str | None = None
    desktop_connected: bool | None = None
    desktop_last_seen_at: UtcDatetime | None = None
    bridge_connected: bool | None = None
    bridge_last_seen_at: UtcDatetime | None = None
    token_scopes: str | None = None
    first_seen_at: UtcDatetime
    last_synced_at: UtcDatetime


class VintedOrderRead(BaseModel):
    """One mirrored Vinted order with its derived money-cycle state."""

    model_config = ConfigDict(from_attributes=True)

    dotb_order_id: str
    account_login: str | None = None
    buyer_login: str | None = None
    buyer_name: str | None = None
    buyer_country_code: str | None = None
    customer_id: str | None = None
    title: str | None = None
    status: str | None = None
    normalized_status: str | None = None
    transaction_user_status: str | None = None
    lifecycle_state: VintedOrderLifecycle
    order_date: UtcDatetime | None = None
    status_updated_at: UtcDatetime | None = None
    shipping_deadline_date: UtcDatetime | None = None
    ready_for_pickup_at: UtcDatetime | None = None
    delivered_at: UtcDatetime | None = None
    estimated_clear_at: UtcDatetime | None = None
    cleared_at: UtcDatetime | None = None
    refunded_at: UtcDatetime | None = None
    cancelled_at: UtcDatetime | None = None
    withdrawn_at: UtcDatetime | None = None
    currency: str | None = None
    original_price_cents: int | None = None
    subtotal_cents: int | None = None
    subtotal_vat_cents: int | None = None
    shipping_cents: int | None = None
    shipping_vat_cents: int | None = None
    service_fee_cents: int | None = None
    vat_rate: str | None = None
    payout_cents: int | None = None
    gross_profit_cents: int | None = None
    total_cost_cents: int | None = None
    item_count: int = 0
    dotb_invoice_id: str | None = None
    vinted_order_uuid: str | None = None
    vinted_transaction_id: int | None = None
    vinted_conversation_uuid: str | None = None
    vinted_conversation_id: int | None = None
    carrier_name: str | None = None
    tracking_code: str | None = None
    tracking_url: str | None = None
    shipping_label_url: str | None = None
    note: str | None = None
    ship_name: str | None = None
    ship_line1: str | None = None
    ship_line2: str | None = None
    ship_city: str | None = None
    ship_postal_code: str | None = None
    ship_country_code: str | None = None
    first_seen_at: UtcDatetime
    last_synced_at: UtcDatetime


class VintedOrderItemRead(BaseModel):
    """One line item of a mirrored order, linked to the local product by SKU.

    ``vat_treatment_override`` is the per-order correction (``None`` = inherit);
    ``resolved_vat_treatment`` is what an invoice would print right now — the three-tier
    resolution: override → product → zero-rated catalog ids → ``STANDARD``.
    """

    model_config = ConfigDict(from_attributes=True)

    dotb_order_item_id: str
    vinted_item_id: str | None = None
    vinted_id: int | None = None
    title: str | None = None
    catalog_id: int | None = None
    sku: str | None = None
    product_id: int | None = None
    location: str | None = None
    thumbnail_url: str | None = None
    supplier_link: str | None = None
    original_price_cents: int | None = None
    selling_price_cents: int | None = None
    purchase_price_cents: int | None = None
    currency: str | None = None
    vat_treatment_override: VintedVatTreatment | None = None
    resolved_vat_treatment: VintedVatTreatment | None = None
    first_seen_at: UtcDatetime
    last_synced_at: UtcDatetime


class VintedInvoiceLineRead(BaseModel):
    """One snapshot line of an issued invoice: identity, treatment, rate and amounts."""

    dotb_order_item_id: str | None = None
    sku: str | None = None
    title: str = ""
    catalog_id: int | None = None
    product_id: int | None = None
    quantity: int = 1
    vat_treatment: VintedVatTreatment = VintedVatTreatment.STANDARD
    vat_rate: str = "0"
    vat_rate_pct: float = 0.0
    item_price_cents: int = 0
    apportioned_delta_cents: int = 0
    net_cents: int = 0
    vat_cents: int = 0
    gross_cents: int = 0


class VintedVatBreakdownRead(BaseModel):
    """One row of the invoice's per-rate VAT breakdown."""

    vat_rate: str = "0"
    vat_rate_pct: float = 0.0
    vat_treatment: VintedVatTreatment = VintedVatTreatment.STANDARD
    net_cents: int = 0
    vat_cents: int = 0
    gross_cents: int = 0


class VintedInvoiceRead(BaseModel):
    """One issued document (invoice or credit note) with its frozen line snapshot."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    order_id: int | None = None
    invoice_number: str
    doc_type: VintedInvoiceDocType
    sequence_number: int | None = None
    issued_at: UtcDatetime | None = None
    tax_point_date: UtcDatetime | None = None
    #: ``PAYOUT`` / ``REFUND`` / ``ISSUED`` — where the tax point came from (migration 0020).
    tax_point_source: str | None = None
    currency: str = "GBP"
    net_cents: int = 0
    vat_cents: int = 0
    gross_cents: int = 0
    #: ``"20"``, ``"0"`` or ``"MIXED"`` — decided by the treatments present.
    vat_rate: str | None = None
    related_invoice_id: int | None = None
    lines: list[VintedInvoiceLineRead] = Field(default_factory=list)
    vat_breakdown: list[VintedVatBreakdownRead] = Field(default_factory=list)
    #: The footer note frozen at issue time (``None`` when the invoice had none).
    notes: str | None = None
    seller_snapshot: dict[str, object] | None = None
    buyer_snapshot: dict[str, object] | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @field_validator("lines", "vat_breakdown", mode="before")
    @classmethod
    def _null_snapshot_to_empty(cls, value: object) -> object:
        """A pre-0019 row (or an empty snapshot) is "no lines", not a validation error."""
        return [] if value is None else value


class VintedInvoiceListResponse(BaseModel):
    """``GET /vinted/invoices`` — one page of issued documents plus the total."""

    items: list[VintedInvoiceRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class VintedInvoiceGenerateRequest(BaseModel):
    """Body for ``POST /vinted/invoices/generate`` (0 Dotb calls).

    ``dotb_order_ids`` narrows the run to specific orders (the drawer's "Issue invoice"
    button sends one id); omitting it considers every mirrored order. ``include_unlinked``
    lets an order with **zero** items through the VAT-review hold — an order with unlinked
    items still waits for a treatment.
    """

    model_config = ConfigDict(extra="forbid")

    include_unlinked: bool = False
    dotb_order_ids: list[str] | None = Field(default=None, max_length=500)

    @field_validator("dotb_order_ids")
    @classmethod
    def _clean_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        cleaned: list[str] = []
        for entry in value:
            text = str(entry).strip()
            if text and text not in cleaned:
                cleaned.append(text)
        return cleaned


class VintedGenerateSkipRead(BaseModel):
    """One order a generate run left alone, and the machine reason why."""

    dotb_order_id: str
    reason: str


class VintedInvoiceGenerateResponse(BaseModel):
    """``POST /vinted/invoices/generate`` — what was issued and what was skipped.

    ``credit_notes`` holds the credit notes the same run auto-issued for invoiced orders
    that are now refunded or cancelled (0 Dotb calls, at most one per invoice).
    """

    issued: list[VintedInvoiceRead] = Field(default_factory=list)
    credit_notes: list[VintedInvoiceRead] = Field(default_factory=list)
    skipped: list[VintedGenerateSkipRead] = Field(default_factory=list)


class VintedOrderItemVatUpdate(BaseModel):
    """Body for ``PATCH /vinted/orders/{id}/items/{item_id}`` (0 Dotb calls).

    ``vat_treatment_override`` is required but nullable: ``"STANDARD"`` / ``"ZERO"`` sets
    the per-order override and ``null`` clears it back to "inherit". Omit the key entirely
    and the request is a 422 — a PATCH must say what it wants, never clear by accident.
    """

    model_config = ConfigDict(extra="forbid")

    vat_treatment_override: VintedVatTreatment | None


class VintedEventRead(BaseModel):
    """One mirrored Dotb event (polled or delivered by webhook)."""

    model_config = ConfigDict(from_attributes=True)

    event_id: str
    source: str
    event_type: str
    dotb_order_id: str | None = None
    created_at: UtcDatetime | None = None
    received_at: UtcDatetime
    status: VintedEventStatus
    attempts: int = 0
    processed_at: UtcDatetime | None = None
    error: str | None = None


class VintedSyncRunRead(BaseModel):
    """One sync run: window, counts, Dotb calls and errors."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    trigger: SyncTrigger
    status: SyncRunStatus
    window_start: UtcDatetime | None = None
    window_end: UtcDatetime | None = None
    accounts_synced: int = 0
    orders_fetched: int = 0
    orders_created: int = 0
    orders_upserted: int = 0
    items_upserted: int = 0
    items_removed: int = 0
    products_linked: int = 0
    events_fetched: int = 0
    events_processed: int = 0
    events_ignored: int = 0
    events_failed: int = 0
    orders_cleared: int = 0
    invoices_issued: int = 0
    credit_notes_issued: int = 0
    dotb_calls: int = 0
    errors: list[str] = Field(default_factory=list)
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None

    @field_validator("errors", mode="before")
    @classmethod
    def _none_errors_to_empty(cls, value: object) -> object:
        """A clean run stores SQL ``NULL`` in ``vinted_sync_runs.errors`` — render ``[]``."""
        return [] if value is None else value


class VintedAccountListResponse(BaseModel):
    """``GET /vinted/accounts``."""

    items: list[VintedAccountRead] = Field(default_factory=list)


class VintedOrderListResponse(BaseModel):
    """``GET /vinted/orders`` — one page plus the total matching the filters."""

    items: list[VintedOrderRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class VintedOrderDetailResponse(BaseModel):
    """``GET /vinted/orders/{dotb_order_id}`` — the order, its items, events and documents."""

    order: VintedOrderRead
    items: list[VintedOrderItemRead] = Field(default_factory=list)
    events: list[VintedEventRead] = Field(default_factory=list)
    #: The order's invoice (and the credit note that cancels it, when issued).
    invoice: VintedInvoiceRead | None = None
    credit_note: VintedInvoiceRead | None = None
    #: ``True`` while the order waits for a VAT treatment (see ``hold_unlinked_for_vat_review``).
    vat_review_hold: bool = False


class VintedEventListResponse(BaseModel):
    """``GET /vinted/events`` — one page plus the total matching the filters."""

    items: list[VintedEventRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 100
    offset: int = 0


class VintedSyncStatusResponse(BaseModel):
    """``GET /vinted/sync/status`` — configuration, counts and the last run (0 Dotb calls)."""

    configured: bool
    webhook_configured: bool
    write_enabled: bool
    direct_publish_enabled: bool
    base_url: str
    scopes: list[str] = Field(default_factory=list)
    accounts: int = 0
    orders: int = 0
    by_lifecycle: dict[str, int] = Field(default_factory=dict)
    events: int = 0
    events_pending: int = 0
    last_run: VintedSyncRunRead | None = None
    invoices: int = 0
    credit_notes: int = 0
    invoicing_enabled: bool = False


class VintedSyncRequest(BaseModel):
    """Body for ``POST /vinted/sync`` — optional lookback override (default 60 days)."""

    model_config = ConfigDict(extra="forbid")

    lookback_days: int | None = Field(default=None, ge=1, le=365)


class VintedSyncResponse(BaseModel):
    """``POST /vinted/sync`` — what the run did and how many Dotb calls it spent."""

    run_id: int | None = None
    trigger: SyncTrigger
    status: SyncRunStatus
    window_start: UtcDatetime | None = None
    window_end: UtcDatetime | None = None
    dotb_calls: int = 0
    accounts_synced: int = 0
    orders_fetched: int = 0
    orders_created: int = 0
    orders_upserted: int = 0
    items_upserted: int = 0
    items_removed: int = 0
    products_linked: int = 0
    events_fetched: int = 0
    events_processed: int = 0
    events_ignored: int = 0
    events_failed: int = 0
    orders_cleared: int = 0
    invoices_issued: int = 0
    credit_notes_issued: int = 0
    #: Dispatch pick rows the run's Vinted derivation wrote (Phase 2B, 0 Dotb calls).
    dispatch_units_recorded: int = 0
    errors: list[str] = Field(default_factory=list)
    started_at: UtcDatetime | None = None
    finished_at: UtcDatetime | None = None


class VintedWebhookAck(BaseModel):
    """``POST /vinted/webhooks/dotb`` — the 2xx the delivery retries stop at."""

    status: Literal["accepted", "duplicate"]
    event_id: str
    event_type: str | None = None


# --------------------------------------------------------------------------- #
# Phase 2A — cash-basis payout reconciliation, VAT summary and the balance bar
# --------------------------------------------------------------------------- #
#: The adjustment types the Record-withdrawal and CSV-import dialogs offer.
VintedAdjustmentType = Literal[
    "PROMO_FEE", "BUMP", "WARDROBE_SPOTLIGHT", "BALANCE_SPEND", "OTHER"
]
#: How a proposal picked its orders.
VintedPayoutStrategy = Literal["EXACT", "FIFO", "SUBSET_SUM", "UNMATCHED"]


class VintedPayoutAdjustmentRead(BaseModel):
    """One signed non-order line of a recorded withdrawal."""

    model_config = ConfigDict(from_attributes=True)

    adjustment_type: str
    description: str = ""
    amount_cents: int
    created_at: UtcDatetime


class VintedPayoutAdjustmentInput(BaseModel):
    """One adjustment to attach: positive adds to the withdrawal, negative deducts."""

    model_config = ConfigDict(extra="forbid")

    adjustment_type: VintedAdjustmentType = "OTHER"
    description: str = Field(default="", max_length=255)
    amount_cents: int


class VintedPayoutOrderRead(BaseModel):
    """One order batched into a withdrawal, with the invoice the payout dated."""

    dotb_order_id: str
    order_date: UtcDatetime | None = None
    cleared_at: UtcDatetime | None = None
    withdrawn_at: UtcDatetime | None = None
    payout_cents: int = 0
    currency: str | None = None
    lifecycle_state: VintedOrderLifecycle
    invoice_number: str | None = None
    tax_point_date: UtcDatetime | None = None
    tax_point_source: str | None = None


class VintedPayoutRead(BaseModel):
    """One recorded withdrawal with its adjustments and orders."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    payout_date: UtcDatetime
    amount_cents: int
    currency: str = "GBP"
    source: str = "CSV"
    bank_reference: str | None = None
    description: str | None = None
    dotb_account_id: str | None = None
    row_hash: str
    allocated_orders_cents: int = 0
    adjustments_cents: int = 0
    difference_cents: int = 0
    reconciled: bool = False
    created_at: UtcDatetime
    adjustments: list[VintedPayoutAdjustmentRead] = Field(default_factory=list)
    orders: list[VintedPayoutOrderRead] = Field(default_factory=list)


class VintedPayoutListResponse(BaseModel):
    """``GET /vinted/payouts`` — one page of withdrawals plus the total."""

    items: list[VintedPayoutRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class VintedMatchOrderRead(BaseModel):
    """One eligible order the matcher considered (cleared, unbatched, priced)."""

    dotb_order_id: str
    order_date: UtcDatetime | None = None
    cleared_at: UtcDatetime | None = None
    payout_cents: int = 0
    currency: str = ""
    lifecycle_state: VintedOrderLifecycle


class VintedPayoutProposalRead(BaseModel):
    """The match a withdrawal would make — the one shape CSV preview and manual preview share."""

    strategy: VintedPayoutStrategy
    matched: list[VintedMatchOrderRead] = Field(default_factory=list)
    amount_cents: int
    currency: str
    allocated_orders_cents: int = 0
    adjustments_cents: int = 0
    difference_cents: int = 0
    reconciled: bool = False
    eligible_count: int = 0
    eligible_total_cents: int = 0


class VintedPayoutMatchPreviewRequest(BaseModel):
    """Body for ``POST /vinted/payouts/match-preview`` (0 writes, 0 Dotb calls)."""

    model_config = ConfigDict(extra="forbid")

    payout_date: date
    amount_cents: int
    currency: str = Field(default="GBP", max_length=8)
    account_id: str | None = Field(default=None, max_length=64)


class VintedPayoutMatchPreviewResponse(BaseModel):
    """The proposal plus every eligible order the dialog can tick by hand."""

    payout_date: date
    currency: str
    proposal: VintedPayoutProposalRead
    eligible: list[VintedMatchOrderRead] = Field(default_factory=list)


class VintedPayoutCreateRequest(BaseModel):
    """Body for ``POST /vinted/payouts`` — the manual "Record withdrawal" confirm."""

    model_config = ConfigDict(extra="forbid")

    payout_date: date
    amount_cents: int
    currency: str = Field(default="GBP", max_length=8)
    dotb_order_ids: list[str] = Field(default_factory=list, max_length=500)
    adjustments: list[VintedPayoutAdjustmentInput] = Field(default_factory=list, max_length=100)
    account_id: str | None = Field(default=None, max_length=64)
    bank_reference: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=512)


class VintedBankCsvPreviewRequest(BaseModel):
    """Body for ``POST /vinted/payouts/import/preview``."""

    model_config = ConfigDict(extra="forbid")

    csv: str


class VintedBankCsvPreviewRowRead(BaseModel):
    """One statement credit line with the match it would make."""

    row_index: int
    payout_date: date
    amount_cents: int
    currency: str
    reference: str = ""
    description: str = ""
    is_vinted_candidate: bool = False
    already_recorded: bool = False
    selected_by_default: bool = False
    proposal: VintedPayoutProposalRead


class VintedBankCsvPreviewResponse(BaseModel):
    """Every credit line of the statement — nothing has been written yet."""

    rows: list[VintedBankCsvPreviewRowRead] = Field(default_factory=list)
    total_rows: int = 0
    vinted_candidates: int = 0
    selected_count: int = 0


class VintedBankCsvImportRowRequest(BaseModel):
    """One confirmed statement line (``dotb_order_ids`` omitted keeps the proposal)."""

    model_config = ConfigDict(extra="forbid")

    row_index: int
    dotb_order_ids: list[str] | None = Field(default=None, max_length=500)
    adjustments: list[VintedPayoutAdjustmentInput] = Field(default_factory=list, max_length=100)


class VintedBankCsvImportRequest(BaseModel):
    """Body for ``POST /vinted/payouts/import`` — omit ``rows`` to import the default picks."""

    model_config = ConfigDict(extra="forbid")

    csv: str
    rows: list[VintedBankCsvImportRowRequest] | None = Field(default=None, max_length=500)


class VintedBankCsvImportResponse(BaseModel):
    """What the import wrote and what it deliberately left alone."""

    imported: list[VintedPayoutRead] = Field(default_factory=list)
    skipped_existing: int = 0
    skipped_unmatched: list[int] = Field(default_factory=list)
    skipped_rows: list[int] = Field(default_factory=list)


class VintedBalanceRowRead(BaseModel):
    """One currency's cash-basis buckets (``unbatched_cleared_cents`` = Available Balance)."""

    currency: str
    pending_in_transit_cents: int = 0
    pending_delivered_hold_cents: int = 0
    unbatched_cleared_cents: int = 0
    withdrawn_cents: int = 0
    in_transit_orders: int = 0
    delivered_hold_orders: int = 0
    unbatched_cleared_orders: int = 0


class VintedBalanceResponse(BaseModel):
    """``GET /vinted/balance`` — the VintedKpiBar's instant sanity check (0 Dotb calls)."""

    currencies: list[VintedBalanceRowRead] = Field(default_factory=list)


class VintedVatRateRowRead(BaseModel):
    """One printed rate's cash-basis totals across the window."""

    vat_rate: str
    vat_rate_pct: float = 0.0
    vat_treatment: VintedVatTreatment = VintedVatTreatment.STANDARD
    document_count: int = 0
    net_cents: int = 0
    vat_cents: int = 0
    gross_cents: int = 0


class VintedVatSummaryResponse(BaseModel):
    """``GET /vinted/vat-summary`` — the cash-basis VAT position for one currency and window."""

    from_date: date | None = None
    to_date: date | None = None
    currency: str = "GBP"
    rows: list[VintedVatRateRowRead] = Field(default_factory=list)
    document_count: int = 0
    invoice_count: int = 0
    credit_note_count: int = 0
    net_cents: int = 0
    vat_cents: int = 0
    gross_cents: int = 0
    pending_tax_point: int = 0
    estimated_tax_points: int = 0
    uninvoiced_cleared: int = 0
    currencies_available: list[str] = Field(default_factory=list)


__all__ = [
    "SyncRunStatus",
    "SyncTrigger",
    "VintedAccountListResponse",
    "VintedAccountRead",
    "VintedAdjustmentType",
    "VintedBalanceResponse",
    "VintedBalanceRowRead",
    "VintedBankCsvImportRequest",
    "VintedBankCsvImportResponse",
    "VintedBankCsvImportRowRequest",
    "VintedBankCsvPreviewRequest",
    "VintedBankCsvPreviewResponse",
    "VintedBankCsvPreviewRowRead",
    "VintedEventListResponse",
    "VintedEventRead",
    "VintedGenerateSkipRead",
    "VintedInvoiceGenerateRequest",
    "VintedInvoiceGenerateResponse",
    "VintedInvoiceLineRead",
    "VintedInvoiceListResponse",
    "VintedInvoiceRead",
    "VintedMatchOrderRead",
    "VintedOrderDetailResponse",
    "VintedOrderItemRead",
    "VintedOrderItemVatUpdate",
    "VintedOrderListResponse",
    "VintedOrderRead",
    "VintedPayoutAdjustmentInput",
    "VintedPayoutAdjustmentRead",
    "VintedPayoutCreateRequest",
    "VintedPayoutListResponse",
    "VintedPayoutMatchPreviewRequest",
    "VintedPayoutMatchPreviewResponse",
    "VintedPayoutOrderRead",
    "VintedPayoutProposalRead",
    "VintedPayoutRead",
    "VintedPayoutStrategy",
    "VintedSyncRequest",
    "VintedSyncResponse",
    "VintedSyncRunRead",
    "VintedSyncStatusResponse",
    "VintedVatBreakdownRead",
    "VintedVatRateRowRead",
    "VintedVatSummaryResponse",
    "VintedWebhookAck",
]

