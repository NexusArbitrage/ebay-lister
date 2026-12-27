"""Dispatch Phase 1: a bought label is not a dispatched parcel, and the sheet carries the buyer

The eBay orders feed used to stamp ``dispatched_at`` the moment it reported an order ``FULFILLED``,
which conflated two different facts: *eBay says the postage is bought* and *someone handed the
parcel over*. This revision adds the columns that keep them apart:

* ``dispatch_units.label_purchased_at`` — eBay reported the order (or line) ``FULFILLED``, so a
  label exists. Stamped by the inventory sync from the orders feed; **never** by an operator tap.
  From here on the feed no longer writes ``dispatched_at`` — only a human does;
* ``dispatch_units.buyer_name`` / ``dispatch_units.buyer_postcode`` — the ``shipTo`` the same
  orders payload already carries (``fulfillmentStartInstructions[].shippingStep.shipTo``), so the
  printable Pick & Pack sheet can name the parcel without a second call. Both nullable: a Vinted
  row reads its buyer from the mirror and leaves the postcode empty until Dotb sends one.

Historical rows are backfilled: an ``EBAY`` row that is already dispatched was auto-dispatched
*because* the feed said ``FULFILLED``, so ``label_purchased_at = dispatched_at`` keeps the queue
from asking for a label on a parcel that has already left. ``VINTED`` rows are deliberately left
alone — a hand-tapped Vinted dispatch proves nothing about postage.

Every column is nullable and additive, which is why this uses plain ``ALTER TABLE ADD COLUMN``
instead of Alembic's batch rebuild: a rebuild would lose the unnamed CHECK constraints SQLite
cannot reflect, and ``0020``'s downgrade guard already owns that risk. No index is added — the
label lookups filter on ``channel`` plus ``ebay_order_id``, which ``0023``'s unique key already
serves. Downgrade drops the three columns; the stage stamps are untouched either way.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-27 14:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DISPATCH_LABEL_COLUMNS: tuple[str, ...] = (
    "buyer_postcode",
    "buyer_name",
    "label_purchased_at",
)

#: Rows the orders feed had already auto-dispatched: the label that caused the dispatch existed.
BACKFILL_LABEL_PURCHASED_AT = sa.text(
    "UPDATE dispatch_units SET label_purchased_at = dispatched_at "
    "WHERE channel = 'EBAY' AND dispatched_at IS NOT NULL AND label_purchased_at IS NULL"
)


def upgrade() -> None:
    """Add the label stamp and the buyer's name/postcode, and backfill history."""
    op.add_column(
        "dispatch_units", sa.Column("label_purchased_at", sa.DateTime(), nullable=True)
    )
    op.add_column("dispatch_units", sa.Column("buyer_name", sa.String(length=128), nullable=True))
    op.add_column(
        "dispatch_units", sa.Column("buyer_postcode", sa.String(length=16), nullable=True)
    )
    op.execute(BACKFILL_LABEL_PURCHASED_AT)


def downgrade() -> None:
    """Drop the label stamp and the buyer details; the stage stamps stay."""
    for column in DISPATCH_LABEL_COLUMNS:
        op.drop_column("dispatch_units", column)
