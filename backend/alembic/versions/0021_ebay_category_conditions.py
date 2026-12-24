"""Persisted eBay item-condition grades per leaf category (write-through Sell Metadata cache)

``bulkCreateOrReplaceInventoryItem`` only accepts the condition grades the **leaf category**
publishes; sending one it does not publish fails the whole bulk batch with ``25021``/``25002``.
``app.services.ebay.metadata`` already asks eBay once per category and keeps the answer, but it
kept it **in process** only — so a publish run in a fresh process (or after any restart) had
nothing to check against and sent the grade exactly as written. Run 9 lost six of eight items
that way (``USED_GOOD`` against categories that publish only ``1000``/``1500``/``3000``).

This revision adds the durable half of that cache, mirroring ``ebay_category_aspects``:

* ``ebay_category_conditions`` — one row per grade a marketplace publishes for a leaf category:
  ``marketplace_id``, ``category_id``, the Sell Metadata ``condition_id`` (``1000`` / ``3000`` /
  …), the Inventory API ``condition_code`` the mapper sends (``NEW`` / ``USED_EXCELLENT`` / …)
  and eBay's own ``label`` (its ``conditionDescription``).
* ``uq_ebay_category_conditions_marketplace_category_condition`` keeps one row per grade, so a
  re-fetch is an upsert rather than a duplicate; ``ix_ebay_category_conditions_category``
  serves the mapper's per-category read;
  ``ck_ebay_category_conditions_condition_id_positive`` rejects a non-positive id.

A category whose fetch answers nothing writes **no** rows: "never fetched" and "eBay published
nothing" stay distinct states, exactly like the in-process cache. Downgrade drops the table, so
``upgrade head`` → ``downgrade -1`` → ``upgrade head`` round-trips cleanly.

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-24 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create ``ebay_category_conditions`` with its unique key, CHECK and index."""
    op.create_table(
        "ebay_category_conditions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("marketplace_id", sa.String(length=32), nullable=False),
        sa.Column("category_id", sa.String(length=32), nullable=False),
        sa.Column("condition_id", sa.Integer(), nullable=False),
        sa.Column("condition_code", sa.String(length=32), nullable=False),
        sa.Column("label", sa.String(length=128), nullable=False),
        sa.Column("fetched_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "condition_id > 0", name="ck_ebay_category_conditions_condition_id_positive"
        ),
        sa.UniqueConstraint(
            "marketplace_id",
            "category_id",
            "condition_id",
            name="uq_ebay_category_conditions_marketplace_category_condition",
        ),
    )
    op.create_index(
        "ix_ebay_category_conditions_category", "ebay_category_conditions", ["category_id"]
    )


def downgrade() -> None:
    """Drop the persisted condition grades (the in-process cache keeps working)."""
    op.drop_index("ix_ebay_category_conditions_category", table_name="ebay_category_conditions")
    op.drop_table("ebay_category_conditions")
