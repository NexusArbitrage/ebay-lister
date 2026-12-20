"""eBay finance transactions: natural-key uniqueness instead of a unique ``transaction_id``

A live probe of ``apiz.ebay.com/sell/finances/v1/transaction`` showed eBay UK is **not**
unique on ``transactionId``: buying a shipping label emits two rows sharing one id — a
``SHIPPING_LABEL`` ``DEBIT`` and a same-amount ``TRANSFER`` ``CREDIT`` (``TRANSFER_FROM``) —
so ``uq_ebay_finance_transactions_transaction_id`` rejected the second row, and the sync's
dict keyed on the id silently overwrote it, leaving each such payout short by the label cost
(real payouts ``7818939487`` and ``7824082255``).

This revision replaces the single-column unique constraint with uniqueness on the natural key
``(transaction_id, transaction_type, COALESCE(booking_entry, ''))`` — ``COALESCE`` because
SQLite treats NULLs as distinct in a unique index, so a NULL ``booking_entry`` must still
collide with itself — and adds a plain index on ``transaction_id`` for the sync's ``IN (...)``
lookup. The four existing non-unique indexes are untouched; ``ebay_transaction_fees`` already
points at the surrogate ``id`` primary key, so its foreign key does not change.

SQLite cannot drop a table constraint in place, so the swap goes through Alembic batch mode
(table rebuild). Downgrade restores the old constraint, which is strictly narrower: a database
that still holds two rows sharing one ``transaction_id`` is refused **before any DDL runs** (the
error names the ids), so the owner can delete the duplicate and retry — SQLite's non-transactional
DDL would otherwise leave the table half-migrated.

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-20 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_UNIQUE = "uq_ebay_finance_transactions_transaction_id"
NATURAL_UNIQUE = "uq_ebay_finance_transactions_natural"
TRANSACTION_ID_INDEX = "ix_ebay_finance_transactions_transaction_id"


def upgrade() -> None:
    """Swap ``UNIQUE(transaction_id)`` for the natural-key unique index."""
    with op.batch_alter_table("ebay_finance_transactions") as batch_op:
        batch_op.drop_constraint(OLD_UNIQUE, type_="unique")
    op.create_index(TRANSACTION_ID_INDEX, "ebay_finance_transactions", ["transaction_id"])
    op.execute(
        sa.text(
            f"CREATE UNIQUE INDEX {NATURAL_UNIQUE} ON ebay_finance_transactions "
            "(transaction_id, transaction_type, COALESCE(booking_entry, ''))"
        )
    )


def downgrade() -> None:
    """Restore ``UNIQUE(transaction_id)`` and drop the natural-key indexes."""
    duplicates = op.get_bind().execute(
        sa.text(
            "SELECT transaction_id FROM ebay_finance_transactions "
            "GROUP BY transaction_id HAVING COUNT(*) > 1 ORDER BY transaction_id LIMIT 5"
        )
    )
    colliding = [str(row[0]) for row in duplicates]
    if colliding:
        raise RuntimeError(
            "Cannot downgrade 0017: ebay_finance_transactions still has rows sharing a "
            f"transaction_id ({', '.join(colliding)}); delete the duplicates first — the "
            "restored UNIQUE(transaction_id) is strictly narrower."
        )
    op.drop_index(NATURAL_UNIQUE, table_name="ebay_finance_transactions")
    op.drop_index(TRANSACTION_ID_INDEX, table_name="ebay_finance_transactions")
    with op.batch_alter_table("ebay_finance_transactions") as batch_op:
        batch_op.create_unique_constraint(OLD_UNIQUE, ["transaction_id"])
