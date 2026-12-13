"""products.postage_preset + products.fulfillment_policy_id + ebay.postage_presets

Priority P3 ("UK economy postage") needs two nullable columns on ``products`` and one
``app_settings`` row:

1. ``products.postage_preset`` — the parcel class an item ships under (``large_letter``,
   ``small_parcel``, ``medium_parcel``, ``tracked``). Nullable on purpose: ``NULL`` means
   "inherit ``ebay.default_policies['fulfillment']``", which is what every existing row does,
   so nothing about an already-published listing changes on upgrade.
2. ``products.fulfillment_policy_id`` — the manual escape hatch that pins a single item to a
   policy the presets do not cover. Also nullable under the same rule, and it beats the preset
   when both are set (see ``mapper.product_policy_override``).
3. ``app_settings['ebay.postage_presets']`` — the four UK parcel classes with **blank** policy
   ids. Seeded insert-if-missing only: an owner who has already pasted the synced ids in from
   the Settings page must not have them wiped by a redeploy, which is why this is not the
   ``INSERT OR IGNORE`` + ``UPDATE`` pattern revision 0003 used for the SEO rules.

The document is duplicated from ``app.services.ebay.postage`` rather than imported: a
migration is frozen history and must keep producing the same row even if the module's defaults
are tuned later.

Downgrade drops both columns and removes the seeded row, so ``upgrade head`` →
``downgrade -1`` → ``upgrade head`` round-trips cleanly.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-11 12:05:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


POSTAGE_PRESETS_KEY = "ebay.postage_presets"
POSTAGE_PRESETS_DESCRIPTION = (
    "Parcel classes mapped to eBay fulfillment policy ids; a blank id inherits the default."
)

#: The row seeded on upgrade — every preset present, every id inheriting for now.
POSTAGE_PRESETS_SEED: dict[str, object] = {
    "default": "small_parcel",
    "presets": {
        "large_letter": {"label": "Large Letter", "fulfillment_policy_id": ""},
        "small_parcel": {"label": "Small Parcel", "fulfillment_policy_id": ""},
        "medium_parcel": {"label": "Medium Parcel", "fulfillment_policy_id": ""},
        "tracked": {"label": "Tracked", "fulfillment_policy_id": ""},
    },
}


def _seed_postage_presets() -> None:
    """Insert the preset document when the row is missing; never overwrite a filled-in one."""
    connection = op.get_bind()
    exists = connection.execute(
        sa.text("SELECT COUNT(*) FROM app_settings WHERE key = :key"),
        {"key": POSTAGE_PRESETS_KEY},
    ).scalar_one()
    if exists:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description, updated_at) "
            "VALUES (:key, :value, :description, :updated_at)"
        ),
        {
            "key": POSTAGE_PRESETS_KEY,
            "value": json.dumps(POSTAGE_PRESETS_SEED),
            "description": POSTAGE_PRESETS_DESCRIPTION,
            "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
        },
    )


def upgrade() -> None:
    """Add the two override columns and seed ``ebay.postage_presets``."""
    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.add_column(sa.Column("postage_preset", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("fulfillment_policy_id", sa.String(length=64), nullable=True)
        )

    _seed_postage_presets()


def downgrade() -> None:
    """Drop both override columns and the seeded preset row."""
    op.execute(
        sa.text("DELETE FROM app_settings WHERE key = :key").bindparams(
            key=POSTAGE_PRESETS_KEY
        )
    )

    with op.batch_alter_table("products", schema=None) as batch_op:
        batch_op.drop_column("fulfillment_policy_id")
        batch_op.drop_column("postage_preset")
