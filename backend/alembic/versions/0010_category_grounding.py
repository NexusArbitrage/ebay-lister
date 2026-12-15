"""Category grounding: suggestion cache, product source/candidates, aux call counter

Session B / Phase 2 auto-category allocation needs three additive pieces of storage:

1. ``ebay_category_suggestions`` — a per-query cache of eBay Taxonomy's
   ``getCategorySuggestions`` answer, keyed by ``(category_tree_id, query_key)`` with the
   parsed payload and the moment it was fetched. Each distinct listing title is one metered
   Taxonomy call; the 30-day TTL (``EBAY_CATEGORY_SUGGESTION_TTL_DAYS``) keeps a re-draft of
   the same item free while staying well inside eBay's 5,000 calls/day limit.
2. ``products.category_source`` + ``products.category_candidates`` — who chose the current
   category (``"manual"`` or ``"ai"``; ``NULL`` on every pre-0010 row, which the service
   treats as a human decision and never overwrites) and the 3–5 runner-up suggestions the
   review UI renders as chips (JSON list of
   ``{category_id, category_name, category_path, relevancy, selectable, source}``).
3. ``ai_generations.aux_provider_calls`` — the secondary text-only aspect-fill call(s) a
   generation spent on top of the main vision call, so ``calls_today`` (the daily budget
   guard) counts every provider call rather than only the rows in ``ai_generations``.

All three are additive and defaulted: an upgraded install keeps every existing category,
and a pre-0010 category (``category_source IS NULL``) is preserved exactly as it was.
Downgrade drops the two product columns, the counter and the cache table, so
``upgrade head`` → ``downgrade -1`` → ``upgrade head`` round-trips cleanly.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-15 09:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the suggestion cache, the product category columns and the aux call counter."""
    op.create_table(
        "ebay_category_suggestions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("marketplace_id", sa.String(length=32), nullable=False),
        sa.Column("category_tree_id", sa.String(length=16), nullable=False),
        sa.Column("query_key", sa.String(length=255), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False, server_default=sa.text("'{}'")),
        sa.Column(
            "fetched_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.text("CURRENT_TIMESTAMP"),
        ),
        sa.UniqueConstraint(
            "category_tree_id",
            "query_key",
            name="uq_ebay_category_suggestions_tree_query",
        ),
    )
    op.create_index(
        "ix_ebay_category_suggestions_fetched_at",
        "ebay_category_suggestions",
        ["fetched_at"],
    )

    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.add_column(sa.Column("category_source", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("category_candidates", sa.JSON(), nullable=True))

    with op.batch_alter_table("ai_generations", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "aux_provider_calls",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )


def downgrade() -> None:
    """Drop the aux counter, the two product columns and the suggestion cache."""
    with op.batch_alter_table("ai_generations", schema=None) as batch_op:
        batch_op.drop_column("aux_provider_calls")

    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.drop_column("category_candidates")
        batch_op.drop_column("category_source")

    op.drop_index(
        "ix_ebay_category_suggestions_fetched_at",
        table_name="ebay_category_suggestions",
    )
    op.drop_table("ebay_category_suggestions")
