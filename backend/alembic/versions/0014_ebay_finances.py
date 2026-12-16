"""eBay Finances mirror: payouts, transactions, fee lines, sync runs and the UK VAT seed

Session P9 mirrors the Sell Finances API (payouts + fee breakdown) so ``GET /finances/*`` is a
0-call local read. It adds:

1. ``ebay_payouts`` — one row per eBay payout (``payout_id`` unique), with the bank-side
   matching metadata (``bank_reference``, ``instrument_type``, ``instrument_last4``,
   ``transaction_count``) the next task's Xero reconciliation needs.
2. ``ebay_finance_transactions`` — one row per money movement, ``amount_cents`` **signed**
   per eBay's ``bookingEntry`` (CREDIT → +, DEBIT → −) so a payout reconciles as a plain
   ``SUM(amount_cents)``. ``payout_id`` is nullable + indexed (transactions can precede
   their payout); ``order_id`` is indexed for COGS matching.
3. ``ebay_transaction_fees`` — the fee lines of a transaction (``line_item_id`` nullable),
   replaced wholesale on every sync.
4. ``ebay_finance_sync_runs`` — one audit row per sync, including the cached
   ``sellerFundsSummary`` JSON so Available / Processing / On Hold renders with 0 calls.
5. ``app_settings['accounting.uk_vat']`` — the UK VAT assumptions seed (NONE / 20 % / 10 %
   flat / fees VAT-inclusive), inserted only when missing so an owner's edits survive.

Enum-like columns (``payout_status``, ``transaction_type``, ``fee_type``) are plain strings:
eBay adds values over time and an unknown one must not violate a CHECK and abort an import.

Downgrade drops the four tables and the seeded row, so ``upgrade head`` → ``downgrade -1`` →
``upgrade head`` round-trips cleanly.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-16 19:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

UK_VAT_KEY = "accounting.uk_vat"
UK_VAT_DESCRIPTION = (
    "UK VAT status for the Finances breakdown: scheme, standard rate, flat rate and whether "
    "eBay fees are VAT-inclusive."
)
UK_VAT_SEED: dict[str, object] = {
    "vat_scheme": "NONE",
    "vat_rate_pct": 20.0,
    "flat_rate_pct": 10.0,
    "ebay_fees_include_vat": True,
}


def _seed_uk_vat() -> None:
    """Insert the UK VAT document when missing; never overwrite an edited one."""
    connection = op.get_bind()
    exists = connection.execute(
        sa.text("SELECT COUNT(*) FROM app_settings WHERE key = :key"),
        {"key": UK_VAT_KEY},
    ).scalar_one()
    if exists:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description, updated_at) "
            "VALUES (:key, :value, :description, :updated_at)"
        ),
        {
            "key": UK_VAT_KEY,
            "value": json.dumps(UK_VAT_SEED),
            "description": UK_VAT_DESCRIPTION,
            "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
        },
    )


def upgrade() -> None:
    """Create the four finance tables and seed ``accounting.uk_vat``."""
    op.create_table(
        "ebay_payouts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("payout_id", sa.String(length=64), nullable=False),
        sa.Column("marketplace_id", sa.String(length=32), nullable=False),
        sa.Column("payout_status", sa.String(length=32), nullable=False, server_default="INITIATED"),
        sa.Column("payout_date", sa.DateTime(), nullable=True),
        sa.Column("amount_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="GBP"),
        sa.Column("bank_reference", sa.String(length=128), nullable=True),
        sa.Column("instrument_type", sa.String(length=32), nullable=True),
        sa.Column("instrument_last4", sa.String(length=8), nullable=True),
        sa.Column("transaction_count", sa.Integer(), nullable=True),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.Column("synced_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("payout_id", name="uq_ebay_payouts_payout_id"),
    )
    op.create_index("ix_ebay_payouts_payout_date", "ebay_payouts", ["payout_date"])
    op.create_index("ix_ebay_payouts_status", "ebay_payouts", ["payout_status"])

    op.create_table(
        "ebay_finance_transactions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("transaction_id", sa.String(length=64), nullable=False),
        sa.Column("payout_id", sa.String(length=64), nullable=True),
        sa.Column("marketplace_id", sa.String(length=32), nullable=False),
        sa.Column("transaction_type", sa.String(length=32), nullable=False),
        sa.Column("transaction_status", sa.String(length=32), nullable=True),
        sa.Column("booking_entry", sa.String(length=16), nullable=True),
        sa.Column("transaction_date", sa.DateTime(), nullable=True),
        sa.Column("amount_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="GBP"),
        sa.Column("total_fee_amount_cents", sa.Integer(), nullable=True),
        sa.Column("total_fee_basis_amount_cents", sa.Integer(), nullable=True),
        sa.Column("ebay_collected_tax_cents", sa.Integer(), nullable=True),
        sa.Column("order_id", sa.String(length=64), nullable=True),
        sa.Column("order_line_item_id", sa.String(length=64), nullable=True),
        sa.Column("sales_record_reference", sa.String(length=64), nullable=True),
        sa.Column("transaction_memo", sa.String(length=255), nullable=True),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.Column("synced_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("transaction_id", name="uq_ebay_finance_transactions_transaction_id"),
    )
    op.create_index(
        "ix_ebay_finance_transactions_payout", "ebay_finance_transactions", ["payout_id"]
    )
    op.create_index("ix_ebay_finance_transactions_order", "ebay_finance_transactions", ["order_id"])
    op.create_index(
        "ix_ebay_finance_transactions_date", "ebay_finance_transactions", ["transaction_date"]
    )
    op.create_index(
        "ix_ebay_finance_transactions_type", "ebay_finance_transactions", ["transaction_type"]
    )

    op.create_table(
        "ebay_transaction_fees",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "finance_transaction_id",
            sa.Integer(),
            sa.ForeignKey("ebay_finance_transactions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("fee_type", sa.String(length=48), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="GBP"),
        sa.Column("booking_entry", sa.String(length=16), nullable=True),
        sa.Column("line_item_id", sa.String(length=64), nullable=True),
        sa.Column("fee_memo", sa.String(length=255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_ebay_transaction_fees_transaction", "ebay_transaction_fees", ["finance_transaction_id"]
    )
    op.create_index("ix_ebay_transaction_fees_type", "ebay_transaction_fees", ["fee_type"])

    op.create_table(
        "ebay_finance_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("marketplace_id", sa.String(length=32), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="RUNNING"),
        sa.Column("window_start", sa.DateTime(), nullable=True),
        sa.Column("window_end", sa.DateTime(), nullable=True),
        sa.Column("payouts_fetched", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("payouts_upserted", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "transactions_fetched", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "transactions_upserted", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("fees_recorded", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("reconciled_payouts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "unreconciled_payouts", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column(
            "unmatched_transactions", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("funds_summary", sa.JSON(), nullable=True),
        sa.Column("funds_summary_fetched_at", sa.DateTime(), nullable=True),
        sa.Column("ebay_calls", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("errors", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_ebay_finance_sync_runs_started_at", "ebay_finance_sync_runs", ["started_at"]
    )
    op.create_index("ix_ebay_finance_sync_runs_status", "ebay_finance_sync_runs", ["status"])

    _seed_uk_vat()


def downgrade() -> None:
    """Drop the four finance tables and the seeded UK VAT row."""
    op.execute(sa.text("DELETE FROM app_settings WHERE key = :key").bindparams(key=UK_VAT_KEY))
    op.drop_index("ix_ebay_finance_sync_runs_status", table_name="ebay_finance_sync_runs")
    op.drop_index("ix_ebay_finance_sync_runs_started_at", table_name="ebay_finance_sync_runs")
    op.drop_table("ebay_finance_sync_runs")
    op.drop_index("ix_ebay_transaction_fees_type", table_name="ebay_transaction_fees")
    op.drop_index("ix_ebay_transaction_fees_transaction", table_name="ebay_transaction_fees")
    op.drop_table("ebay_transaction_fees")
    op.drop_index("ix_ebay_finance_transactions_type", table_name="ebay_finance_transactions")
    op.drop_index("ix_ebay_finance_transactions_date", table_name="ebay_finance_transactions")
    op.drop_index("ix_ebay_finance_transactions_order", table_name="ebay_finance_transactions")
    op.drop_index("ix_ebay_finance_transactions_payout", table_name="ebay_finance_transactions")
    op.drop_table("ebay_finance_transactions")
    op.drop_index("ix_ebay_payouts_status", table_name="ebay_payouts")
    op.drop_index("ix_ebay_payouts_payout_date", table_name="ebay_payouts")
    op.drop_table("ebay_payouts")
