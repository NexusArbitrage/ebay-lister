"""Finances schemas — sync estimate/result, payout breakdown, funds summary and CSV rows.

Money is always integer pence in the payout's own currency. ``realized_net_profit_cents`` is
``null`` (never ``0``) until every ``SALE`` order in scope has a known COGS, the same
"``NULL`` is not zero" rule ``app.schemas.pricing`` follows.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import UtcDatetime
from app.schemas.xero import XeroPayoutStateRead

SyncStatus = Literal["RUNNING", "COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED"]
VatScheme = Literal["NONE", "STANDARD", "FLAT_RATE", "MARGIN"]


class SyncEstimateRequest(BaseModel):
    """Body for ``POST /finances/sync/estimate`` — optional window override (0 calls)."""

    model_config = ConfigDict(extra="forbid")

    days: int | None = Field(default=None, ge=1)


class SyncEstimateRead(BaseModel):
    """What a sync will cost and what is already cached."""

    marketplace_id: str
    window_start: UtcDatetime
    window_end: UtcDatetime
    window_days: int
    estimated_calls: int
    local_payouts: int = 0
    local_transactions: int = 0
    last_synced_at: UtcDatetime | None = None
    status: str | None = None
    funds_summary_fetched_at: UtcDatetime | None = None
    finances_scope: bool | None = None


class SyncRequest(BaseModel):
    """Body for ``POST /finances/sync`` — window plus the double-click guard switch."""

    model_config = ConfigDict(extra="forbid")

    days: int | None = Field(default=None, ge=1)
    force: bool = False


class SyncResponse(BaseModel):
    """What the sync did, how many calls it spent and whether every payout reconciled."""

    marketplace_id: str
    window_start: UtcDatetime
    window_end: UtcDatetime
    status: SyncStatus
    skipped: bool = False
    run_id: int | None = None
    payouts_fetched: int = 0
    payouts_upserted: int = 0
    transactions_fetched: int = 0
    transactions_upserted: int = 0
    fees_recorded: int = 0
    reconciled_payouts: int = 0
    unreconciled_payouts: int = 0
    unmatched_transactions: int = 0
    ebay_calls: int = 0
    funds_summary_fetched: bool = False
    errors: list[str] = Field(default_factory=list)
    started_at: UtcDatetime | None = None
    finished_at: UtcDatetime | None = None


class FundsSummaryRead(BaseModel):
    """Available / Processing / On Hold from the cached ``sellerFundsSummary`` (0 calls)."""

    available_cents: int | None = None
    processing_cents: int | None = None
    on_hold_cents: int | None = None
    currency: str | None = None
    fetched_at: UtcDatetime | None = None
    raw_present: bool = False


class BreakdownRead(BaseModel):
    """One payout's full breakdown — mirrors :class:`PayoutBreakdown` field for field."""

    model_config = ConfigDict(from_attributes=True)

    payout_id: str
    payout_status: str
    payout_date: UtcDatetime | None = None
    currency: str
    payout_amount_cents: int
    transaction_count: int = 0
    gross_sales_cents: int = 0
    refunds_cents: int = 0
    shipping_labels_cents: int = 0
    other_charges_cents: int = 0
    transaction_total_cents: int = 0
    selling_fees_cents: int = 0
    ad_fees_cents: int = 0
    other_fees_cents: int = 0
    total_fees_cents: int = 0
    ebay_collected_tax_cents: int = 0
    reconciled: bool = False
    difference_cents: int = 0
    foreign_currency_transactions: int = 0
    net_payout_after_shipping_cents: int = 0
    matched_cogs_cents: int = 0
    cogs_matched_orders: int = 0
    missing_cogs_orders: list[str] = Field(default_factory=list)
    profit_cogs_complete: bool = False
    realized_net_profit_cents: int | None = None
    vat_scheme: VatScheme
    seller_output_vat_cents: int = 0
    fee_input_vat_cents: int = 0
    currencies: list[str] = Field(default_factory=list)
    currency_mismatch: bool = False
    warnings: list[str] = Field(default_factory=list)


class PayoutRead(BaseModel):
    """The synced payout row (bank-matching metadata included)."""

    model_config = ConfigDict(from_attributes=True)

    payout_id: str
    marketplace_id: str
    payout_status: str
    payout_date: UtcDatetime | None = None
    amount_cents: int
    currency: str
    bank_reference: str | None = None
    instrument_type: str | None = None
    instrument_last4: str | None = None
    transaction_count: int | None = None
    synced_at: UtcDatetime


class PayoutRowRead(BaseModel):
    """One row of the payouts table: the payout plus its computed breakdown."""

    payout: PayoutRead
    breakdown: BreakdownRead


class PayoutListResponse(BaseModel):
    """``GET /finances/payouts`` — a page of payouts with their breakdowns (0 calls)."""

    items: list[PayoutRowRead] = Field(default_factory=list)
    total: int = 0
    limit: int = 50
    offset: int = 0


class FeeRead(BaseModel):
    """One fee line: positive magnitude as eBay reports it, with ``booking_entry`` for direction.

    ``booking_entry == "CREDIT"`` marks a fee credit (a ``REFUND``'s fees, an ad-fee refund);
    ``None`` on a ``REFUND`` parent is treated as a credit by the UI. The breakdown buckets
    and the CSV are signed; the stored/API magnitude stays positive.
    """

    model_config = ConfigDict(from_attributes=True)

    fee_type: str
    amount_cents: int
    currency: str
    booking_entry: str | None = None
    line_item_id: str | None = None
    fee_memo: str | None = None


class TransactionRead(BaseModel):
    """One money movement with its fee lines (``amount_cents`` is signed)."""

    model_config = ConfigDict(from_attributes=True)

    transaction_id: str
    payout_id: str | None = None
    transaction_type: str
    transaction_status: str | None = None
    booking_entry: str | None = None
    transaction_date: UtcDatetime | None = None
    amount_cents: int
    currency: str
    total_fee_amount_cents: int | None = None
    ebay_collected_tax_cents: int | None = None
    order_id: str | None = None
    order_line_item_id: str | None = None
    sales_record_reference: str | None = None
    fees: list[FeeRead] = Field(default_factory=list)


class PayoutDetailResponse(BaseModel):
    """``GET /finances/payouts/{payout_id}`` — breakdown + every transaction (0 calls)."""

    payout: PayoutRead
    breakdown: BreakdownRead
    transactions: list[TransactionRead] = Field(default_factory=list)
    ebay_calls: int = 0
    refreshed: bool = False
    #: The Xero state for this payout: flags plus any staged/pushed documents (0 Xero calls).
    xero: XeroPayoutStateRead | None = None


class SummaryResponse(BaseModel):
    """``GET /finances/summary`` — portfolio KPIs plus the cached funds (0 calls)."""

    marketplace_id: str
    window_start: UtcDatetime
    window_end: UtcDatetime
    window_days: int
    currency: str
    payouts_count: int = 0
    payout_total_cents: int = 0
    gross_sales_cents: int = 0
    refunds_cents: int = 0
    shipping_labels_cents: int = 0
    other_charges_cents: int = 0
    selling_fees_cents: int = 0
    ad_fees_cents: int = 0
    other_fees_cents: int = 0
    total_fees_cents: int = 0
    ebay_collected_tax_cents: int = 0
    reconciled_payouts: int = 0
    unreconciled_payouts: int = 0
    matched_cogs_cents: int = 0
    missing_cogs_orders: int = 0
    profit_cogs_complete: bool = False
    vat_scheme: VatScheme = "NONE"
    seller_output_vat_cents: int = 0
    fee_input_vat_cents: int = 0
    net_payout_after_shipping_cents: int = 0
    realized_net_profit_cents: int | None = None
    mixed_currencies: list[str] = Field(default_factory=list)
    funds: FundsSummaryRead = Field(default_factory=FundsSummaryRead)
    last_synced_at: UtcDatetime | None = None
    warnings: list[str] = Field(default_factory=list)


__all__ = [
    "BreakdownRead",
    "FeeRead",
    "FundsSummaryRead",
    "PayoutDetailResponse",
    "PayoutListResponse",
    "PayoutRead",
    "PayoutRowRead",
    "SummaryResponse",
    "SyncEstimateRead",
    "SyncEstimateRequest",
    "SyncRequest",
    "SyncResponse",
    "SyncStatus",
    "TransactionRead",
    "VatScheme",
]
