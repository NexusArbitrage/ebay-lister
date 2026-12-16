"""Promoted Listings Standard: products.ad_rate_pct, listing ad columns, run ad summary

Session P6 adds the storage the Promoted Listings (Cost-Per-Sale) integration needs:

1. ``products.ad_rate_pct`` — the per-item ad rate override (a percentage). ``NULL`` means
   "use the account default" (``pricing.margin_defaults.ad_rate_percent``), ``0`` is an
   explicit opt-out and ``2.0..100.0`` promotes at that rate. Additive and nullable, so an
   upgrade changes no listing: every existing product keeps the old account-default behaviour.
2. ``product_listings.ad_id`` / ``ad_rate_pct`` / ``ad_status`` — what eBay last confirmed
   about the ad behind a listing. All nullable: ``NULL`` means "never promoted / not read yet".
3. ``publish_runs.ad_summary`` — the JSON verdict of the non-fatal post-publish ad stage
   (status, campaign id, promoted/failed counts and each SKU's reason), so a failed ad never
   hides inside the item ledger.
4. ``app_settings['ebay.promoted_listings']`` — the account's campaign link and the
   ``auto_advertise`` switch. Seeded insert-if-missing only (the rule revisions 0007 and 0008
   set): an owner who already linked a campaign must not have it reset by a redeploy.

Downgrade drops the columns/constraints and removes the seeded row, so ``upgrade head`` →
``downgrade -1`` → ``upgrade head`` round-trips cleanly.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-15 12:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


PROMOTED_LISTINGS_KEY = "ebay.promoted_listings"
PROMOTED_LISTINGS_DESCRIPTION = (
    "Promoted Listings Standard: campaign id/name, auto-advertise switch and last verified state."
)

#: The row seeded on upgrade — no campaign linked, auto-advertise ready for when one is.
PROMOTED_LISTINGS_SEED: dict[str, object] = {
    "marketplace_id": "",
    "campaign_id": "",
    "campaign_name": "eBay Lister - Promoted Listings Standard",
    "auto_advertise": True,
    "verified_at": None,
    "campaign_status": None,
}

#: The stored tokens of ``app.db.enums.AdStatus`` (a CHECK constraint cannot import the enum).
AD_STATUS_VALUES = ("ACTIVE", "PAUSED", "ENDED", "REMOVED", "UNKNOWN")


def _seed_promoted_listings() -> None:
    """Insert the Promoted Listings settings document when missing; never overwrite one."""
    connection = op.get_bind()
    exists = connection.execute(
        sa.text("SELECT COUNT(*) FROM app_settings WHERE key = :key"),
        {"key": PROMOTED_LISTINGS_KEY},
    ).scalar_one()
    if exists:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description, updated_at) "
            "VALUES (:key, :value, :description, :updated_at)"
        ),
        {
            "key": PROMOTED_LISTINGS_KEY,
            "value": json.dumps(PROMOTED_LISTINGS_SEED),
            "description": PROMOTED_LISTINGS_DESCRIPTION,
            "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
        },
    )


def upgrade() -> None:
    """Add the ad-rate override, the listing ad columns, the run summary and the seed row."""
    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.add_column(sa.Column("ad_rate_pct", sa.Float(), nullable=True))
        batch_op.create_check_constraint(
            "ck_products_ad_rate_pct_range",
            "ad_rate_pct IS NULL OR (ad_rate_pct >= 0 AND ad_rate_pct <= 100)",
        )

    with op.batch_alter_table("product_listings", schema=None) as batch_op:
        batch_op.add_column(sa.Column("ad_id", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("ad_rate_pct", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("ad_status", sa.String(length=16), nullable=True))
        allowed = ", ".join(f"'{value}'" for value in AD_STATUS_VALUES)
        batch_op.create_check_constraint(
            "ck_product_listings_ad_status",
            f"ad_status IS NULL OR ad_status IN ({allowed})",
        )

    with op.batch_alter_table("publish_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("ad_summary", sa.JSON(), nullable=True))

    _seed_promoted_listings()


def downgrade() -> None:
    """Drop the run summary, the listing ad columns, the override and the seeded row."""
    op.execute(
        sa.text("DELETE FROM app_settings WHERE key = :key").bindparams(
            key=PROMOTED_LISTINGS_KEY
        )
    )

    with op.batch_alter_table("publish_runs", schema=None) as batch_op:
        batch_op.drop_column("ad_summary")

    with op.batch_alter_table("product_listings", schema=None) as batch_op:
        batch_op.drop_constraint("ck_product_listings_ad_status", type_="check")
        batch_op.drop_column("ad_status")
        batch_op.drop_column("ad_rate_pct")
        batch_op.drop_column("ad_id")

    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.drop_constraint("ck_products_ad_rate_pct_range", type_="check")
        batch_op.drop_column("ad_rate_pct")
