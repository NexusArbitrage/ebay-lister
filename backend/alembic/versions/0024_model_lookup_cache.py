"""Model lookup cache: printed-code identifications and verified product facts (prompt v5)

The listing pipeline gained a pre-pass: transcribe the model / FCC ID printed on the label
photos, then verify what that code identifies with a grounded (web-search) lookup, then draft
the listing from verified facts. Both steps cost money, so both answers are cached here:

* ``ai_identifications`` — what the identify pass read off one product's photo set, keyed by
  ``(product_id, photo_digest, prompt_version)``. A forced re-roll or a new note re-drafts
  without paying for the same photo read again; a changed photo set changes the digest.
* ``ai_model_lookups`` — the verified facts for one printed-code set, keyed by the SHA-256
  ``lookup_key`` of brand + candidate codes, so the same label photographed on two SKUs is one
  paid search. A positive row never expires (``expires_at`` NULL); a negative answer expires
  after ``GEMINI_LOOKUP_NO_MATCH_TTL_DAYS`` so an undocumented code is retried later. The
  normalised ``brand`` + ``matched_code`` index lets a unit whose label shows only part of the
  code set find the positive row it can still trust.
* ``ai_generations.resolved_facts`` — the verified facts that draft was written from, kept for
  the review UI and the audit trail (NULL when nothing was verified).

``resolved_facts`` is nullable and the two tables are new, so this uses plain ``ADD COLUMN``
plus ``create_table`` (no batch rebuild, which would lose 0020's unnamed CHECK constraints).
Downgrade drops both tables and the column; ``upgrade head`` → ``downgrade -1`` → ``upgrade
head`` round-trips cleanly.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-27 12:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

IDENTIFICATION_PHOTO_INDEX = "ix_ai_identifications_product_created"
LOOKUP_BRAND_CODE_INDEX = "ix_ai_model_lookups_brand_matched_code"
LOOKUP_MATCHED_INDEX = "ix_ai_model_lookups_matched"


def upgrade() -> None:
    """Create the two caches and add ``ai_generations.resolved_facts``."""
    op.create_table(
        "ai_identifications",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "product_id",
            sa.Integer(),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("photo_digest", sa.String(length=64), nullable=False),
        sa.Column("prompt_version", sa.String(length=16), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "product_id",
            "photo_digest",
            "prompt_version",
            name="uq_ai_identifications_product_photo_version",
        ),
    )
    op.create_index(
        IDENTIFICATION_PHOTO_INDEX, "ai_identifications", ["product_id", "created_at"]
    )

    op.create_table(
        "ai_model_lookups",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("lookup_key", sa.String(length=64), nullable=False),
        sa.Column("brand", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("codes", sa.JSON(), nullable=True),
        sa.Column("matched", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("matched_code", sa.String(length=64), nullable=True),
        sa.Column("product_name", sa.String(length=255), nullable=True),
        sa.Column("generation", sa.String(length=128), nullable=True),
        sa.Column("mpn", sa.String(length=64), nullable=True),
        sa.Column("confidence", sa.Float(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("lookup_key", name="uq_ai_model_lookups_lookup_key"),
    )
    op.create_index(
        LOOKUP_BRAND_CODE_INDEX, "ai_model_lookups", ["brand", "matched_code"]
    )
    op.create_index(LOOKUP_MATCHED_INDEX, "ai_model_lookups", ["matched"])

    op.add_column("ai_generations", sa.Column("resolved_facts", sa.JSON(), nullable=True))


def downgrade() -> None:
    """Drop the caches and the facts column (a v4 draft is regenerated without them)."""
    op.drop_column("ai_generations", "resolved_facts")
    op.drop_index(LOOKUP_MATCHED_INDEX, table_name="ai_model_lookups")
    op.drop_index(LOOKUP_BRAND_CODE_INDEX, table_name="ai_model_lookups")
    op.drop_table("ai_model_lookups")
    op.drop_index(IDENTIFICATION_PHOTO_INDEX, table_name="ai_identifications")
    op.drop_table("ai_identifications")
