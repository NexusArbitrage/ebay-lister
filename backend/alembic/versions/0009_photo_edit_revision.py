"""photos.revision + photos.updated_at

The review queue's in-app photo controls (rotate, crop, delete) rewrite the processed
archive in place, so two things were missing:

1. ``photos.revision`` — a monotonic counter bumped by every pixel edit. It is the
   cache-buster (``?v=`` on media URLs, ``-r{n}`` in the R2 key), part of the AI input
   hash (so a rotated photo never reuses a cached generation) and a cheap signal that the
   image bytes changed without touching the source ``sha256`` dedup key.
2. ``photos.updated_at`` — when the row (or its pixels) last changed. Existing rows are
   backfilled with the migration's ``CURRENT_TIMESTAMP``.

Both columns are additive and defaulted, so an upgrade changes no photo and no listing.
Downgrade drops both columns and the check constraint, so ``upgrade head`` →
``downgrade -1`` → ``upgrade head`` round-trips cleanly.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-14 09:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add ``revision`` and ``updated_at`` to ``photos``."""
    with op.batch_alter_table("photos", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )
        batch_op.add_column(
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            )
        )
        batch_op.create_check_constraint(
            "ck_photos_revision_non_negative",
            "revision >= 0",
        )


def downgrade() -> None:
    """Drop both columns and the revision check constraint."""
    with op.batch_alter_table("photos", schema=None) as batch_op:
        batch_op.drop_constraint("ck_photos_revision_non_negative", type_="check")
        batch_op.drop_column("updated_at")
        batch_op.drop_column("revision")
