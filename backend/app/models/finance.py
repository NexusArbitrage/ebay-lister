"""eBay Finances mirror: payouts, money movements, fee lines and the sync audit trail.

Four tables, one purpose: make ``GET /finances/*`` a **0-call local read** once a sync has run.

* :class:`EbayPayout` — one row per eBay payout (``payoutId`` is the natural key), with the
  bank-side matching metadata (``bank_reference``, ``instrument_type``, ``instrument_last4``)
  the next task (Xero export) will reconcile against.
* :class:`EbayFinanceTransaction` — one row per eBay money movement. ``amount_cents`` is
  **canonical signed pence**: eBay reports a positive magnitude plus a ``bookingEntry``
  (``CREDIT``/``DEBIT``), and the sign is applied on import so
  ``SUM(amount_cents) == payout.amount_cents`` reconciles on real payloads. ``payout_id`` is
  nullable and indexed because eBay can list a transaction before it lands in a payout.
  ``transaction_id`` alone is **not** unique (a shipping-label purchase emits a
  ``SHIPPING_LABEL`` ``DEBIT`` and a same-amount ``TRANSFER`` ``CREDIT`` sharing one id), so
  rows are unique on the natural key ``(transaction_id, transaction_type, booking_entry)``.
* :class:`EbayTransactionFee` — the fee breakdown of a transaction (``FINAL_VALUE_FEE``,
  ``AD_FEE``, ``SHIPPING_LABEL``, …), stored as positive magnitudes exactly as eBay reports
  them, with ``booking_entry`` telling a charge (``DEBIT``) from a fee **credit**
  (``CREDIT``: a ``REFUND``'s ``marketplaceFees[]`` or a fee-typed ``NON_SALE_CHARGE``
  credit). A line comes from eBay's ``orderLineItems[].marketplaceFees[]`` (or a top-level
  ``marketplaceFees[]``), the top-level ``feeType`` of a ``NON_SALE_CHARGE`` in either
  direction (whose amount *is* the fee), or a ``TOTAL_FEES`` aggregate synthesised from
  ``totalFeeAmount`` when the payload carried no per-fee lines. Replaced wholesale on every
  sync — and re-parsed from the stored ``raw`` payload on a payout refresh — so a re-run can
  never leave stale lines.
* :class:`EbayFinanceSyncRun` — one audit row per sync: window, counts, calls spent and the
  cached ``sellerFundsSummary`` payload (so Available / Processing / On Hold renders with 0
  calls).

Enum-like columns are plain ``String`` on purpose: eBay adds transaction/fee types over time
and an unknown value must land in ``OTHER_FEES`` rather than violate a CHECK constraint and
abort the whole import.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow


class EbayPayout(Base):
    """One eBay payout (the bank deposit) — the anchor the breakdown hangs off."""

    __tablename__ = "ebay_payouts"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    payout_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: ``INITIATED`` / ``SUCCEEDED`` / ``RETRYABLE_FAILED`` / ``TERMINAL_FAILED`` / ``REVERSED``.
    payout_status: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="INITIATED", server_default="INITIATED"
    )
    payout_date: Mapped[datetime | None] = mapped_column(sa.DateTime)
    amount_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    currency: Mapped[str] = mapped_column(
        sa.String(8), nullable=False, default="GBP", server_default="GBP"
    )
    # --- bank-side matching metadata (for the Xero reconciliation) ------- #
    bank_reference: Mapped[str | None] = mapped_column(sa.String(128))
    #: ``BANK_TRANSFER`` and friends, as eBay spells it.
    instrument_type: Mapped[str | None] = mapped_column(sa.String(32))
    instrument_last4: Mapped[str | None] = mapped_column(sa.String(8))
    #: eBay's own ``transactionCount`` for the payout, when the payload carried it.
    transaction_count: Mapped[int | None] = mapped_column(sa.Integer)
    raw: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    synced_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        sa.UniqueConstraint("payout_id", name="uq_ebay_payouts_payout_id"),
        sa.Index("ix_ebay_payouts_payout_date", "payout_date"),
        sa.Index("ix_ebay_payouts_status", "payout_status"),
    )


class EbayFinanceTransaction(Base):
    """One money movement inside (or awaiting) a payout, with its fee lines."""

    __tablename__ = "ebay_finance_transactions"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    transaction_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: The eBay payout id this movement belongs to. Nullable and **not** a foreign key: eBay
    #: lists transactions that have not been paid out yet, and the payout row may arrive later.
    payout_id: Mapped[str | None] = mapped_column(sa.String(64))
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: ``SALE`` / ``REFUND`` / ``DISPUTE`` / ``CREDIT`` / ``DEBIT`` / ``TRANSFER`` /
    #: ``SHIPPING_LABEL`` / ``NON_SALE_CHARGE`` — or anything eBay adds later.
    transaction_type: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    transaction_status: Mapped[str | None] = mapped_column(sa.String(32))
    #: ``CREDIT`` / ``DEBIT`` — informational; the sign is already folded into ``amount_cents``.
    booking_entry: Mapped[str | None] = mapped_column(sa.String(16))
    transaction_date: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: **Signed** pence: ``CREDIT`` -> ``+abs(amount.value)``, ``DEBIT`` -> ``-abs(amount.value)``.
    amount_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    currency: Mapped[str] = mapped_column(
        sa.String(8), nullable=False, default="GBP", server_default="GBP"
    )
    total_fee_amount_cents: Mapped[int | None] = mapped_column(sa.Integer)
    total_fee_basis_amount_cents: Mapped[int | None] = mapped_column(sa.Integer)
    #: Tax eBay collected and remitted on the seller's behalf (kept apart from seller output VAT).
    ebay_collected_tax_cents: Mapped[int | None] = mapped_column(sa.Integer)
    # --- order matching (COGS + Xero invoice matching) ------------------- #
    order_id: Mapped[str | None] = mapped_column(sa.String(64))
    order_line_item_id: Mapped[str | None] = mapped_column(sa.String(64))
    sales_record_reference: Mapped[str | None] = mapped_column(sa.String(64))
    transaction_memo: Mapped[str | None] = mapped_column(sa.String(255))
    raw: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    synced_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    fees: Mapped[list[EbayTransactionFee]] = relationship(
        back_populates="transaction",
        cascade="all, delete-orphan",
        order_by="EbayTransactionFee.id",
    )

    __table_args__ = (
        # eBay is **not** unique on ``transactionId``: a shipping-label purchase emits a
        # ``SHIPPING_LABEL``/``DEBIT`` row and a same-amount ``TRANSFER``/``CREDIT``
        # (``TRANSFER_FROM``) row sharing one id. The natural key adds the type and the
        # nullable booking entry, with ``COALESCE`` so a NULL entry still collides with
        # itself (SQLite treats NULLs as distinct in a unique index).
        sa.Index(
            "uq_ebay_finance_transactions_natural",
            "transaction_id",
            "transaction_type",
            sa.text("COALESCE(booking_entry, '')"),
            unique=True,
        ),
        sa.Index("ix_ebay_finance_transactions_transaction_id", "transaction_id"),
        sa.Index("ix_ebay_finance_transactions_payout", "payout_id"),
        sa.Index("ix_ebay_finance_transactions_order", "order_id"),
        sa.Index("ix_ebay_finance_transactions_date", "transaction_date"),
        sa.Index("ix_ebay_finance_transactions_type", "transaction_type"),
    )


class EbayTransactionFee(Base):
    """One fee line of a transaction — a positive magnitude plus a ``booking_entry``.

    ``booking_entry`` is ``"CREDIT"`` for a fee credit (a refund's returned fees, an ad-fee
    refund) and ``DEBIT``/``None`` for a charge; the breakdown and CSV turn that into a sign.
    """

    __tablename__ = "ebay_transaction_fees"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    finance_transaction_id: Mapped[int] = mapped_column(
        sa.ForeignKey("ebay_finance_transactions.id", ondelete="CASCADE"), nullable=False
    )
    #: ``FINAL_VALUE_FEE`` / ``FINAL_VALUE_FEE_FIXED_PER_ORDER`` / ``AD_FEE`` / ... — free text.
    fee_type: Mapped[str] = mapped_column(sa.String(48), nullable=False)
    #: **Positive magnitude** as eBay reports it; read :attr:`booking_entry` for the direction.
    amount_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    currency: Mapped[str] = mapped_column(
        sa.String(8), nullable=False, default="GBP", server_default="GBP"
    )
    #: ``CREDIT`` marks a fee credit (refund / ad-fee refund); ``DEBIT`` or ``None`` is a charge.
    booking_entry: Mapped[str | None] = mapped_column(sa.String(16))
    #: The order line item the fee belongs to, when eBay (or the importer) tells us.
    line_item_id: Mapped[str | None] = mapped_column(sa.String(64))
    fee_memo: Mapped[str | None] = mapped_column(sa.String(255))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    transaction: Mapped[EbayFinanceTransaction] = relationship(back_populates="fees")

    __table_args__ = (
        sa.Index("ix_ebay_transaction_fees_transaction", "finance_transaction_id"),
        sa.Index("ix_ebay_transaction_fees_type", "fee_type"),
    )


class EbayFinanceSyncRun(Base):
    """One finances sync: window, counts, calls spent and the cached funds summary."""

    __tablename__ = "ebay_finance_sync_runs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    marketplace_id: Mapped[str] = mapped_column(sa.String(32), nullable=False)
    #: ``RUNNING`` / ``COMPLETED`` / ``COMPLETED_WITH_ERRORS`` / ``FAILED``.
    status: Mapped[str] = mapped_column(
        sa.String(32), nullable=False, default="RUNNING", server_default="RUNNING"
    )
    window_start: Mapped[datetime | None] = mapped_column(sa.DateTime)
    window_end: Mapped[datetime | None] = mapped_column(sa.DateTime)
    payouts_fetched: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    payouts_upserted: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    transactions_fetched: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    transactions_upserted: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    fees_recorded: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    reconciled_payouts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    unreconciled_payouts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    unmatched_transactions: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: The verbatim ``getSellerFundsSummary`` answer — what ``GET /finances/summary`` reads.
    funds_summary: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    funds_summary_fetched_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    ebay_calls: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    errors: Mapped[list[str] | None] = mapped_column(sa.JSON)
    started_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    __table_args__ = (
        sa.Index("ix_ebay_finance_sync_runs_started_at", "started_at"),
        sa.Index("ix_ebay_finance_sync_runs_status", "status"),
    )


__all__ = [
    "EbayFinanceSyncRun",
    "EbayFinanceTransaction",
    "EbayPayout",
    "EbayTransactionFee",
]
