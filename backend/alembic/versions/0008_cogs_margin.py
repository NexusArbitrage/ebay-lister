"""products.cost_cents + products.postage_cost_cents + pricing.margin_defaults

Priority P5 ("COGS, margin and comps") needs two nullable columns on ``products`` and one
``app_settings`` row:

1. ``products.cost_cents`` — what the item cost to acquire (COGS), in pence, mirroring
   ``price_cents``. Nullable on purpose: ``NULL`` means "not known yet". No report may read it
   as £0.00, so a profit total says how many items it covers instead of inventing a zero.
2. ``products.postage_cost_cents`` — the owner's outbound postage *cost* estimate (a
   Large Letter is not a Small Parcel). ``NULL`` inherits the parcel class's default from the
   settings document below, which is why the seeded value for an existing install is nothing
   at all: the upgrade changes no listing and no price.
3. ``app_settings['pricing.margin_defaults']`` — the UK fee assumptions the margin calculator
   uses: final value fee %, the per-order fixed fee, an optional ad rate and each parcel
   class's cost / buyer-paid postage. Seeded insert-if-missing only (the rule revision 0007
   set for the postage presets): an owner who has already tuned the percentages from the
   Settings page must not have them reset by a redeploy.

The fee numbers are **starting points, not eBay's live rates** — UK final value fees vary by
category, promotions and seller type (private sellers pay none on most categories), which is
exactly why they live in an editable document instead of in code.

The document is duplicated from ``app.services.pricing`` rather than imported: a migration is
frozen history and must keep producing the same row even if the module's defaults are tuned
later. The four parcel-class keys match ``app.services.ebay.postage.DEFAULT_PRESET_LABELS``
(``large_letter``, ``small_parcel``, ``medium_parcel``, ``tracked``) so a lookup never misses.

Downgrade drops both columns and removes the seeded row, so ``upgrade head`` → ``downgrade -1``
→ ``upgrade head`` round-trips cleanly.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-13 10:20:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


MARGIN_DEFAULTS_KEY = "pricing.margin_defaults"
MARGIN_DEFAULTS_DESCRIPTION = (
    "UK margin assumptions: final value fee %, per-order fixed fee, optional ad rate and each "
    "parcel class's cost/buyer-paid postage. Starting points, not eBay's live rates."
)

#: The row seeded on upgrade — one fee rule plus the four UK parcel classes P3 names.
MARGIN_DEFAULTS_SEED: dict[str, object] = {
    "currency": "GBP",
    "final_value_fee_percent": 12.8,
    "fixed_fee_cents": 30,
    "ad_rate_percent": 0.0,
    "postage": {
        "large_letter": {"cost_cents": 165, "charged_cents": 165},
        "small_parcel": {"cost_cents": 295, "charged_cents": 295},
        "medium_parcel": {"cost_cents": 495, "charged_cents": 495},
        "tracked": {"cost_cents": 545, "charged_cents": 545},
    },
}


def _seed_margin_defaults() -> None:
    """Insert the assumptions document when missing; never overwrite a tuned one."""
    connection = op.get_bind()
    exists = connection.execute(
        sa.text("SELECT COUNT(*) FROM app_settings WHERE key = :key"),
        {"key": MARGIN_DEFAULTS_KEY},
    ).scalar_one()
    if exists:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description, updated_at) "
            "VALUES (:key, :value, :description, :updated_at)"
        ),
        {
            "key": MARGIN_DEFAULTS_KEY,
            "value": json.dumps(MARGIN_DEFAULTS_SEED),
            "description": MARGIN_DEFAULTS_DESCRIPTION,
            "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
        },
    )


def upgrade() -> None:
    """Add the two cost columns and seed ``pricing.margin_defaults``."""
    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.add_column(sa.Column("cost_cents", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("postage_cost_cents", sa.Integer(), nullable=True))
        batch_op.create_check_constraint(
            "ck_products_cost_cents_non_negative",
            "cost_cents IS NULL OR cost_cents >= 0",
        )
        batch_op.create_check_constraint(
            "ck_products_postage_cost_cents_non_negative",
            "postage_cost_cents IS NULL OR postage_cost_cents >= 0",
        )

    _seed_margin_defaults()


def downgrade() -> None:
    """Drop both cost columns and the seeded assumptions row."""
    op.execute(
        sa.text("DELETE FROM app_settings WHERE key = :key").bindparams(
            key=MARGIN_DEFAULTS_KEY
        )
    )

    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.drop_constraint("ck_products_postage_cost_cents_non_negative", type_="check")
        batch_op.drop_constraint("ck_products_cost_cents_non_negative", type_="check")
        batch_op.drop_column("postage_cost_cents")
        batch_op.drop_column("cost_cents")
