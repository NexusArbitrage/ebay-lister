"""Stale stock refresh: products.refreshed_at, refresh_count and previous_listing_id

Phase 2 / Category 2 / Item 3 ("stale stock end & recreate") withdraws a live offer and
republishes the *same* offer with a fresh listing id. Three additive, nullable columns on
``products`` record what that did:

1. ``refreshed_at`` — when the listing was last withdrawn and republished. This is Day-0 of
   the stale clock: the age the inventory tab and the stale filter use is
   ``COALESCE(refreshed_at, published_at)``, so a row that has never been refreshed ages from
   its first publish and a row that has been refreshed ages from its refresh.
2. ``refresh_count`` — how many successful refreshes the row has had (``0`` for every existing
   row, which is why the server default matters).
3. ``previous_listing_id`` — the ``listingId`` the most recent refresh withdrew. The dead
   listing is no longer on eBay, but keeping its id makes "what happened to listing X?"
   answerable from the row.

Nothing here changes an existing listing: an upgrade leaves every product exactly as it was
(``refreshed_at`` NULL, ``refresh_count`` 0, ``previous_listing_id`` NULL), so the stale clock
of a pre-0012 row is its old ``published_at``.

Downgrade drops the three columns, so ``upgrade head`` → ``downgrade -1`` → ``upgrade head``
round-trips cleanly.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-16 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add the refresh stamps and the withdrawn-listing id to ``products``."""
    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.add_column(sa.Column("refreshed_at", sa.DateTime(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "refresh_count",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
            )
        )
        batch_op.add_column(sa.Column("previous_listing_id", sa.String(length=64), nullable=True))


def downgrade() -> None:
    """Drop the refresh stamps and the withdrawn-listing id."""
    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.drop_column("previous_listing_id")
        batch_op.drop_column("refresh_count")
        batch_op.drop_column("refreshed_at")
