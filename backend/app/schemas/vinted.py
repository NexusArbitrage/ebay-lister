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


# --------------------------------------------------------------------------- #
# Stage 2A — the listing bridge (Dotb pending items) and the taxonomy cache
# --------------------------------------------------------------------------- #
class VintedListingPhotoRead(BaseModel):
    """One local photo and how much of it Dotb has (the photo set there is append-only)."""

    photo_id: int
    filename: str
    sort_index: int
    uploaded: bool = False
    missing_on_disk: bool = False


class VintedListingRead(BaseModel):
    """One ``vinted_listings`` row — the local record of a draft on its way to Vinted."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int | None = None
    sku_code: str | None = None
    dotb_account_id: str | None = None
    dotb_item_id: str | None = None
    vinted_id: int | None = None
    source: str
    status: str
    dotb_item_status: str | None = None
    vinted_status: str | None = None
    title: str | None = None
    description: str | None = None
    price_cents: int | None = None
    currency: str | None = None
    catalog_id: int | None = None
    brand_id: int | None = None
    brand_text: str | None = None
    status_id: int | None = None
    size_id: int | None = None
    package_size_id: int | None = None
    color_ids: list[int] = Field(default_factory=list)
    item_attributes: list[dict[str, object]] = Field(default_factory=list)
    model: dict[str, object] | None = None
    parcel: dict[str, object] | None = None
    location: str | None = None
    purchase_price_cents: int | None = None
    photos_synced: int = 0
    photos_fingerprint: str | None = None
    dotb_photos: list[dict[str, object]] = Field(default_factory=list)
    schedule_id: str | None = None
    schedule_status: str | None = None
    publish_wanted: bool | None = None
    publish_at: UtcDatetime | None = None
    schedule_finished_at: UtcDatetime | None = None
    schedule_error_code: str | None = None
    schedule_error_detail: str | None = None
    last_error: str | None = None
    attempts: int = 0
    created_at: UtcDatetime
    updated_at: UtcDatetime
    last_synced_at: UtcDatetime
    published_at: UtcDatetime | None = None
    #: Filled by the route (never stored): still a Dotb pending item, so still editable.
    editable: bool = True
    photos: list[VintedListingPhotoRead] = Field(default_factory=list)

    @field_validator("color_ids", "item_attributes", "dotb_photos", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        return [] if value is None else value

    @field_validator("source", "status", mode="before")
    @classmethod
    def _enum_to_value(cls, value: object) -> object:
        return getattr(value, "value", value)


class VintedItemAttributeInput(BaseModel):
    """``{"code": "skirt_length", "ids": [392]}`` — one catalog attribute's picked options."""

    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=64)
    ids: list[int] = Field(default_factory=list, max_length=20)


class VintedParcelInput(BaseModel):
    """The measured parcel Vinted's shipping limits are checked against."""

    model_config = ConfigDict(extra="forbid")

    dimensions: dict[str, float]
    weight: float


class VintedListingCreateRequest(BaseModel):
    """Body for ``POST /vinted/listings`` — a **local** draft, 0 Dotb calls."""

    model_config = ConfigDict(extra="forbid")

    product_id: int | None = None
    sku_code: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=255)
    description: str | None = None
    price_cents: int | None = None
    price: str | None = Field(default=None, max_length=32)
    currency: str | None = Field(default=None, max_length=8)
    catalog_id: int | None = None
    brand_id: int | None = None
    brand_text: str | None = Field(default=None, max_length=120)
    status_id: int | None = None
    size_id: int | None = None
    package_size_id: int | None = None
    color_ids: list[int] = Field(default_factory=list, max_length=2)
    item_attributes: list[VintedItemAttributeInput] = Field(default_factory=list, max_length=50)
    model: dict[str, object] | None = None
    parcel: VintedParcelInput | None = None
    location: str | None = Field(default=None, max_length=64)
    purchase_price_cents: int | None = None


class VintedListingUpdateRequest(BaseModel):
    """Body for ``PATCH /vinted/listings/{id}`` — only the keys sent are changed."""

    model_config = ConfigDict(extra="forbid")

    sku_code: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, max_length=255)
    description: str | None = None
    price_cents: int | None = None
    price: str | None = Field(default=None, max_length=32)
    currency: str | None = Field(default=None, max_length=8)
    catalog_id: int | None = None
    brand_id: int | None = None
    brand_text: str | None = Field(default=None, max_length=120)
    status_id: int | None = None
    size_id: int | None = None
    package_size_id: int | None = None
    color_ids: list[int] | None = Field(default=None, max_length=2)
    item_attributes: list[VintedItemAttributeInput] | None = None
    model: dict[str, object] | None = None
    parcel: VintedParcelInput | None = None
    location: str | None = Field(default=None, max_length=64)
    purchase_price_cents: int | None = None


class VintedListingListResponse(BaseModel):
    """``GET /vinted/listings`` — one page of rows plus the total."""

    items: list[VintedListingRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class VintedListingPreviewResponse(BaseModel):
    """``GET /vinted/listings/{id}/payload`` — the exact body a push would send (0 calls)."""

    listing_id: int
    payload: dict[str, object] = Field(default_factory=dict)


class VintedListingPushResponse(BaseModel):
    """The result of "Prepare Dotb draft" — a pending item, never a publish."""

    listing: VintedListingRead
    dotb_item_id: str | None = None
    created: bool = False
    photos_uploaded: int = 0
    photos_total: int = 0
    dotb_calls: int = 0


class VintedListingDeleteResponse(BaseModel):
    """``DELETE /vinted/listings/{id}`` — the row is gone and the pending item with it."""

    listing_id: int
    dotb_item_id: str | None = None
    deleted_on_dotb: bool = False
    dotb_calls: int = 0


# --------------------------------------------------------------------------- #
# Stage 2B — the paced publish schedule (POST /items/{id}/schedule and friends)
# --------------------------------------------------------------------------- #
class VintedListingScheduleRequest(BaseModel):
    """``POST /vinted/listings/{id}/schedule`` — queue the publish (or only the draft).

    ``publish_at`` is optional: leave it out and the pacer picks the moment (inside the local
    publishing window, at least ``min_lead_minutes`` away, never on a full day). Send it and the
    moment is used as given, in UTC or with any offset. ``publish: false`` creates the Vinted
    **draft** instead of publishing (still one-way: no edits after that).
    """

    model_config = ConfigDict(extra="forbid")

    publish_at: UtcDatetime | None = None
    publish: bool = True


class VintedListingScheduleResponse(BaseModel):
    """What one schedule (or one cancel) did — the row plus the moment Dotb was given."""

    listing: VintedListingRead
    schedule_id: str | None = None
    publish: bool = True
    #: The moment the item will publish (null after a cancel), in the policy timezone.
    publish_at: UtcDatetime | None = None
    dotb_calls: int = 0
    warnings: list[str] = Field(default_factory=list)


class VintedBulkScheduleRequest(BaseModel):
    """``POST /vinted/listings/schedule`` — one paced batch, **one** Dotb call."""

    model_config = ConfigDict(extra="forbid")

    listing_ids: list[int] = Field(min_length=1, max_length=50)
    publish: bool = True

    @field_validator("listing_ids")
    @classmethod
    def _no_duplicates(cls, value: list[int]) -> list[int]:
        if len(set(value)) != len(value):
            raise ValueError("listing_ids must not repeat a listing.")
        return value


class VintedBulkScheduleResponse(BaseModel):
    """One outcome per listing, in the order they were sent, plus the slot each one got."""

    items: list[VintedListingScheduleResponse] = Field(default_factory=list)
    scheduled: int = 0
    publish: bool = True
    dotb_calls: int = 0


class VintedSellingAccountRead(BaseModel):
    """An account plus whether it is opted in as a selling account."""

    model_config = ConfigDict(from_attributes=True)

    dotb_account_id: str
    login: str | None = None
    country: str | None = None
    is_selling: bool = False
    is_default_selling: bool = False


class VintedSellingAccountListResponse(BaseModel):
    """``GET /vinted/selling-account`` — every account with the lock's current state."""

    items: list[VintedSellingAccountRead] = Field(default_factory=list)
    configured: bool = False
    selling_account_id: str | None = None
    country: str = "GB"
    currency: str = "GBP"


class VintedSellingAccountUpdate(BaseModel):
    """``PUT /vinted/selling-account`` — opt an account in (or out) as the selling account."""

    model_config = ConfigDict(extra="forbid")

    dotb_account_id: str = Field(min_length=1, max_length=64)
    is_selling: bool = True
    is_default: bool = True


class VintedListingSettingsRead(BaseModel):
    """``GET /vinted/listing-settings`` — the stored ``vinted.listing`` document."""

    document: dict[str, object] = Field(default_factory=dict)
    max_photos: int = 20
    title_max_chars: int = 100
    description_max_chars: int = 2000
    country: str = "GB"
    currency: str = "GBP"


class VintedListingSettingsUpdate(BaseModel):
    """``PUT /vinted/listing-settings`` — any subset of the ``vinted.listing`` keys."""

    model_config = ConfigDict(extra="forbid")

    selling_account_id: str | None = Field(default=None, max_length=64)
    country: str | None = Field(default=None, max_length=8)
    currency: str | None = Field(default=None, max_length=8)
    default_catalog_id: int | None = None
    default_status_id: int | None = None
    default_package_size_id: int | None = None
    max_photos: int | None = Field(default=None, ge=1, le=20)
    title_max_chars: int | None = Field(default=None, ge=5, le=100)
    description_max_chars: int | None = Field(default=None, ge=5, le=2000)
    publish_spacing_min_minutes: int | None = Field(default=None, ge=1)
    publish_spacing_max_minutes: int | None = Field(default=None, ge=1)
    publish_window_start_hour: int | None = Field(default=None, ge=0, le=23)
    publish_window_end_hour: int | None = Field(default=None, ge=1, le=24)
    publish_timezone: str | None = Field(default=None, max_length=64)
    max_publishes_per_day: int | None = Field(default=None, ge=1, le=200)
    min_lead_minutes: int | None = Field(default=None, ge=0)


class VintedCatalogRead(BaseModel):
    """One Vinted catalog node (``GET /catalogs``)."""

    model_config = ConfigDict(extra="allow")

    id: int
    title: str | None = None
    parent_id: int | None = None
    is_root: bool | None = None
    children: list[dict[str, object]] = Field(default_factory=list)

    @field_validator("children", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        return [] if value is None else value


class VintedCatalogListResponse(BaseModel):
    """``GET /vinted/taxonomy/catalogs`` — the tree for the selling account's country."""

    country: str | None = None
    cached: bool = False
    items: list[VintedCatalogRead] = Field(default_factory=list)


class VintedCatalogOptionsResponse(BaseModel):
    """``GET /vinted/taxonomy/catalogs/{id}/options`` — conditions, sizes, attributes, limits."""

    catalog_id: int
    country: str | None = None
    conditions: list[dict[str, object]] = Field(default_factory=list)
    sizes: list[dict[str, object]] = Field(default_factory=list)
    package_sizes: list[dict[str, object]] = Field(default_factory=list)
    item_attributes: list[dict[str, object]] = Field(default_factory=list)
    parcel_measurements: dict[str, object] | None = None
    #: The documented default picks for this catalog (the ``standard`` package size …).
    defaults: dict[str, object] = Field(default_factory=dict)

    @field_validator("conditions", "sizes", "package_sizes", "item_attributes", mode="before")
    @classmethod
    def _none_to_empty(cls, value: object) -> object:
        return [] if value is None else value


class VintedBrandRead(BaseModel):
    """One brand row (``GET /brands?q=``)."""

    model_config = ConfigDict(extra="allow")

    id: int
    title: str | None = None


class VintedColorRead(BaseModel):
    """One color row (``GET /colors``)."""

    model_config = ConfigDict(extra="allow")

    id: int
    title: str | None = None
    hex: str | None = None
    code: str | None = None


class VintedBrandListResponse(BaseModel):
    """``GET /vinted/taxonomy/brands?q=`` — the brand search results (cached one hour)."""

    q: str = ""
    cached: bool = False
    items: list[VintedBrandRead] = Field(default_factory=list)


class VintedColorListResponse(BaseModel):
    """``GET /vinted/taxonomy/colors`` — every Vinted color for the country."""

    country: str | None = None
    cached: bool = False
    items: list[VintedColorRead] = Field(default_factory=list)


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
    "VintedBrandListResponse",
    "VintedBrandRead",
    "VintedCatalogListResponse",
    "VintedCatalogOptionsResponse",
    "VintedCatalogRead",
    "VintedColorListResponse",
    "VintedColorRead",
    "VintedEventListResponse",
    "VintedEventRead",
    "VintedGenerateSkipRead",
    "VintedInvoiceGenerateRequest",
    "VintedInvoiceGenerateResponse",
    "VintedInvoiceLineRead",
    "VintedInvoiceListResponse",
    "VintedInvoiceRead",
    "VintedItemAttributeInput",
    "VintedListingCreateRequest",
    "VintedListingDeleteResponse",
    "VintedListingListResponse",
    "VintedListingPhotoRead",
    "VintedListingPreviewResponse",
    "VintedListingPushResponse",
    "VintedListingRead",
    "VintedListingSettingsRead",
    "VintedListingSettingsUpdate",
    "VintedListingUpdateRequest",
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
    "VintedParcelInput",
    "VintedPayoutRead",
    "VintedPayoutStrategy",
    "VintedSellingAccountListResponse",
    "VintedSellingAccountRead",
    "VintedSellingAccountUpdate",
    "VintedSyncRequest",
    "VintedSyncResponse",
    "VintedSyncRunRead",
    "VintedSyncStatusResponse",
    "VintedVatBreakdownRead",
    "VintedVatRateRowRead",
    "VintedVatSummaryResponse",
    "VintedWebhookAck",
]

