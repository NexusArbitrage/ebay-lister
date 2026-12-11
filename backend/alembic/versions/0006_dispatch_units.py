"""dispatch units — the pick list behind an eBay sale

An order tells you *what* sold; it does not tell the warehouse *what to pull off the shelf and
pack*. ``products.quantity_sold`` (revision 0005) counts a listing's history, which is not the
same thing: it never says which order is still open, and it cannot be ticked off one parcel at a
time. This revision adds the missing work item.

``dispatch_units`` holds one row per ``(eBay order, SKU)`` pair:

* ``quantity`` — units of that SKU on that order, deliberately summed across duplicate line items;
* ``ordered_at`` — eBay's ``creationDate``, so the list can age the oldest parcel first;
* ``picked_at`` — a nullable stamp rather than a delete, so the pack history survives and a later
  sync cannot resurrect a unit the operator already pulled from the shelf.

Purely additive: one new table with two indexes, no rebuild of an existing table, and a plain
``DROP TABLE`` on the way down (the only rows lost are pick-list rows, which the next inventory
sync recreates from the same orders feed).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-11 09:20:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CREATE_TABLE = """
CREATE TABLE dispatch_units (
    id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    sku_code VARCHAR(64) NOT NULL,
    ebay_order_id VARCHAR(64) NOT NULL,
    marketplace_id VARCHAR(32) NOT NULL,
    quantity INTEGER DEFAULT 1 NOT NULL,
    ordered_at DATETIME,
    picked_at DATETIME,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_dispatch_units_quantity_positive CHECK (quantity >= 1),
    FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE CASCADE,
    CONSTRAINT uq_dispatch_units_order_sku UNIQUE (ebay_order_id, sku_code)
)
"""

#: ``ix_dispatch_units_picked_at`` is the pick list's own read path (``picked_at IS NULL``).
_INDEXES = (
    "CREATE INDEX ix_dispatch_units_picked_at ON dispatch_units (picked_at)",
    "CREATE INDEX ix_dispatch_units_product ON dispatch_units (product_id)",
)


def upgrade() -> None:
    """Add the pick-list table (one row per order and SKU)."""
    op.execute("DROP TABLE IF EXISTS dispatch_units")
    op.execute(_CREATE_TABLE)
    for statement in _INDEXES:
        op.execute(statement)


def downgrade() -> None:
    """Drop the pick list; the next sync rebuilds it from the orders feed."""
    op.execute("DROP TABLE IF EXISTS dispatch_units")
