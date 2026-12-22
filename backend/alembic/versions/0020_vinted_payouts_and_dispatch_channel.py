"""Vinted Phase 2A: cash-basis payout reconciliation (+ the Phase 2B dispatch channel)

Phase 1A (``0018``) mirrored orders and Phase 1B (``0019``) issued the invoices, but nothing
recorded the moment the money actually reached the bank. Under **UK VAT Cash Accounting** that
moment — the payout date, not the invoice date — is the tax point. This revision adds the
local cash-basis ledger on top of the mirror and lays the one-column groundwork for the
unified eBay + Vinted dispatch queue (Phase 2B builds the service and routes):

1. ``vinted_payouts`` — one row per bank withdrawal (imported from a bank CSV or recorded by
   hand): the ``payout_date`` (stored at 00:00 UTC), the signed ``amount_cents`` in
   ``currency``, ``source`` (``CSV`` / ``MANUAL``), the bank ``reference`` / ``description``,
   the optional ``dotb_account_id``, and a deterministic ``row_hash`` (UNIQUE) so re-importing
   the same statement is a no-op. The three totals (``allocated_orders_cents``,
   ``adjustments_cents``, ``difference_cents``) are stored and locked by a CHECK:
   ``difference_cents = amount_cents - (allocated_orders_cents + adjustments_cents)``; a payout
   is *reconciled* exactly when ``difference_cents == 0``.
2. ``vinted_payout_adjustments`` — the signed line items a withdrawal carries that are **not**
   an order: ``PROMO_FEE``, ``BUMP``, ``WARDROBE_SPOTLIGHT``, ``BALANCE_SPEND`` or ``OTHER``
   (plain ``VARCHAR(32)`` — an unknown type must never abort an import), each with a
   ``description`` and a signed ``amount_cents`` (an addition positive, a deduction negative).
   ``ON DELETE CASCADE`` from ``vinted_payouts.id``.
3. ``vinted_orders.vinted_payout_id`` — the order → withdrawal link (``SET NULL``), which is
   what makes an order *batched*: an already-batched order can never enter a second payout.
   ``vinted_orders.withdrawn_at`` (already present since ``0018``) is stamped at 00:00 UTC of
   the payout date and never overwritten.
4. ``vinted_invoices.tax_point_source`` — where ``tax_point_date`` came from: ``PAYOUT`` (the
   withdrawal that matched the order), ``REFUND`` (a credit note dated by the refund) or
   ``ISSUED`` (a credit-note fallback dated by the issue moment because no refund date was
   mirrored). ``NULL`` stays legal: an invoice no payout has matched yet has no tax point.
5. ``dispatch_units.channel`` — ``EBAY`` (the default, every existing row) or ``VINTED``, with
   a CHECK; the unique key becomes ``(channel, ebay_order_id, sku_code)`` (the physical
   column keeps its name — the finances COGS join and the existing pick-list UI read it) and
   ``ix_dispatch_units_channel_picked`` serves the per-channel open pick list. The channel
   column is additive: Phase 2A only writes ``EBAY`` rows, so the pick list behaves exactly as
   before until Phase 2B ships the Vinted source and ``/api/v1/dispatch/*``.

SQLite cannot alter a constraint in place, so every change to an existing table goes through
Alembic batch mode (table rebuild).

Downgrade is guarded **before any DDL runs**: it refuses while any ``vinted_payouts`` row
exists (the withdrawal ledger and its tax-point links cannot be reconstructed from ``0019``)
and while any ``dispatch_units`` row carries a channel other than ``EBAY`` (dropping the
column would silently delete Vinted pick-list rows). With those guards passed it drops the
new tables, the new columns/indexes and restores ``uq_dispatch_units_order_sku``.

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-21 14:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DISPATCH_CHANNEL_VALUES = ("EBAY", "VINTED")
OLD_DISPATCH_UNIQUE = "uq_dispatch_units_order_sku"
NEW_DISPATCH_UNIQUE = "uq_dispatch_units_channel_order_sku"
DISPATCH_CHANNEL_CHECK = "ck_dispatch_units_channel"
DISPATCH_CHANNEL_INDEX = "ix_dispatch_units_channel_picked"
ORDER_PAYOUT_FK = "fk_vinted_orders_vinted_payout_id"
ORDER_PAYOUT_INDEX = "ix_vinted_orders_payout"


def _in_clause(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _create_payouts() -> None:
    op.create_table(
        "vinted_payouts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("payout_date", sa.DateTime(), nullable=False),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="GBP"),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="CSV"),
        sa.Column("bank_reference", sa.String(length=255), nullable=True),
        sa.Column("description", sa.String(length=512), nullable=True),
        sa.Column("dotb_account_id", sa.String(length=64), nullable=True),
        sa.Column("row_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "allocated_orders_cents",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
        ),
        sa.Column("adjustments_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("difference_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("row_hash", name="uq_vinted_payouts_row_hash"),
        sa.CheckConstraint(
            "difference_cents = amount_cents - (allocated_orders_cents + adjustments_cents)",
            name="ck_vinted_payouts_difference",
        ),
    )
    op.create_index("ix_vinted_payouts_payout_date", "vinted_payouts", ["payout_date"])
    op.create_index("ix_vinted_payouts_source", "vinted_payouts", ["source"])


def _create_payout_adjustments() -> None:
    op.create_table(
        "vinted_payout_adjustments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "vinted_payout_id",
            sa.Integer(),
            sa.ForeignKey("vinted_payouts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("adjustment_type", sa.String(length=32), nullable=False),
        sa.Column("description", sa.String(length=255), nullable=False, server_default=""),
        sa.Column("amount_cents", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(
        "ix_vinted_payout_adjustments_payout",
        "vinted_payout_adjustments",
        ["vinted_payout_id"],
    )


def _link_orders_and_invoices() -> None:
    with op.batch_alter_table("vinted_orders") as batch_op:
        batch_op.add_column(sa.Column("vinted_payout_id", sa.Integer(), nullable=True))
        batch_op.create_foreign_key(
            ORDER_PAYOUT_FK,
            "vinted_payouts",
            ["vinted_payout_id"],
            ["id"],
            ondelete="SET NULL",
        )
    op.create_index(ORDER_PAYOUT_INDEX, "vinted_orders", ["vinted_payout_id"])

    with op.batch_alter_table("vinted_invoices") as batch_op:
        batch_op.add_column(sa.Column("tax_point_source", sa.String(length=16), nullable=True))


def _add_dispatch_channel() -> None:
    with op.batch_alter_table("dispatch_units") as batch_op:
        batch_op.add_column(
            sa.Column("channel", sa.String(length=16), nullable=False, server_default="EBAY")
        )
        batch_op.create_check_constraint(
            DISPATCH_CHANNEL_CHECK, f"channel IN ({_in_clause(DISPATCH_CHANNEL_VALUES)})"
        )
        batch_op.drop_constraint(OLD_DISPATCH_UNIQUE, type_="unique")
        batch_op.create_unique_constraint(
            NEW_DISPATCH_UNIQUE, ["channel", "ebay_order_id", "sku_code"]
        )
    op.create_index(DISPATCH_CHANNEL_INDEX, "dispatch_units", ["channel", "picked_at"])


def upgrade() -> None:
    """Create the payout ledger and add the dispatch channel column."""
    _create_payouts()
    _create_payout_adjustments()
    _link_orders_and_invoices()
    _add_dispatch_channel()


def downgrade() -> None:
    """Drop the 0020 objects (guarded before any DDL runs)."""
    connection = op.get_bind()
    payouts = int(connection.execute(sa.text("SELECT COUNT(*) FROM vinted_payouts")).scalar_one())
    if payouts:
        raise RuntimeError(
            "Cannot downgrade 0020: vinted_payouts still holds "
            f"{payouts} withdrawal(s); delete them first — the payout ledger (and the tax "
            "points it stamped on vinted_orders / vinted_invoices) cannot be reconstructed "
            "from the 0019 schema."
        )
    foreign_channels = [
        str(row[0])
        for row in connection.execute(
            sa.text("SELECT DISTINCT channel FROM dispatch_units WHERE channel <> 'EBAY'")
        )
    ]
    if foreign_channels:
        raise RuntimeError(
            "Cannot downgrade 0020: dispatch_units still holds rows on channel(s) "
            f"{', '.join(foreign_channels)}; delete them first — the 0019 unique key "
            "(ebay_order_id, sku_code) has no room for them."
        )

    op.drop_index(DISPATCH_CHANNEL_INDEX, table_name="dispatch_units")
    with op.batch_alter_table("dispatch_units") as batch_op:
        batch_op.drop_constraint(NEW_DISPATCH_UNIQUE, type_="unique")
        batch_op.create_unique_constraint(OLD_DISPATCH_UNIQUE, ["ebay_order_id", "sku_code"])
        batch_op.drop_constraint(DISPATCH_CHANNEL_CHECK, type_="check")
        batch_op.drop_column("channel")

    with op.batch_alter_table("vinted_invoices") as batch_op:
        batch_op.drop_column("tax_point_source")

    op.drop_index(ORDER_PAYOUT_INDEX, table_name="vinted_orders")
    with op.batch_alter_table("vinted_orders") as batch_op:
        batch_op.drop_constraint(ORDER_PAYOUT_FK, type_="foreignkey")
        batch_op.drop_column("vinted_payout_id")

    op.drop_index("ix_vinted_payout_adjustments_payout", table_name="vinted_payout_adjustments")
    op.drop_table("vinted_payout_adjustments")
    op.drop_index("ix_vinted_payouts_source", table_name="vinted_payouts")
    op.drop_index("ix_vinted_payouts_payout_date", table_name="vinted_payouts")
    op.drop_table("vinted_payouts")
