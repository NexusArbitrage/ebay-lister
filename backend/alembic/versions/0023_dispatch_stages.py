"""Dispatch stages: packed / dispatched stamps and what the eBay orders feed knows about a parcel

A pick row used to carry one stamp (``picked_at``) and nothing else, so a parcel the operator
had already pulled disappeared from the queue and eBay's own shipping evidence was never
stored. This revision adds the two stamps the queue was missing plus the carrier details that
came with the feed:

* ``dispatch_units.packed_at`` — the parcel is boxed (the *Packed* stage);
* ``dispatch_units.dispatched_at`` — the parcel left. Stamped by the operator or, for free, by
  the eBay inventory sync when the orders feed already reports the order or line ``FULFILLED``;
* ``dispatch_units.carrier_name`` and ``dispatch_units.tracking_code`` — the shipment's
  ``shippingCarrierCode`` / ``shipmentTrackingNumber``, both **nullable**: nothing is guessed for
  a row eBay has not reported a shipment for (a Vinted row keeps reading its own mirror);
* ``ix_dispatch_units_channel_dispatched`` — serves both the stage filter and the queue's
  default read ("every parcel that has not left yet").

``stage`` itself is **not** a column: it is derived from the three stamps
(``OPEN`` / ``PICKED`` / ``PACKED`` / ``DISPATCHED``, :attr:`app.models.dispatch.DispatchUnit.stage`),
so there is no enum to keep in sync with them.

Every column is nullable and additive, which is why this uses plain ``ALTER TABLE ADD COLUMN``
instead of Alembic's batch rebuild: a rebuild would lose the unnamed CHECK constraints SQLite
cannot reflect, and ``0020``'s downgrade guard already owns that risk. Downgrade drops the index
and the four columns — the pick history (``picked_at``) is untouched either way.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-27 10:00:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

DISPATCH_STAGE_INDEX = "ix_dispatch_units_channel_dispatched"
DISPATCH_STAGE_COLUMNS: tuple[str, ...] = (
    "tracking_code",
    "carrier_name",
    "dispatched_at",
    "packed_at",
)


def upgrade() -> None:
    """Add the pack/dispatch stamps and the carrier details the orders feed can fill in."""
    op.add_column("dispatch_units", sa.Column("packed_at", sa.DateTime(), nullable=True))
    op.add_column("dispatch_units", sa.Column("dispatched_at", sa.DateTime(), nullable=True))
    op.add_column("dispatch_units", sa.Column("carrier_name", sa.String(length=64), nullable=True))
    op.add_column(
        "dispatch_units", sa.Column("tracking_code", sa.String(length=128), nullable=True)
    )
    op.create_index(
        DISPATCH_STAGE_INDEX, "dispatch_units", ["channel", "dispatched_at"]
    )


def downgrade() -> None:
    """Drop the stamps and carrier details; ``picked_at`` (the pick history) stays."""
    op.drop_index(DISPATCH_STAGE_INDEX, table_name="dispatch_units")
    for column in DISPATCH_STAGE_COLUMNS:
        op.drop_column("dispatch_units", column)
