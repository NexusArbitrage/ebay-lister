"""Two-way Seller Hub sync: audit tables, listing drift/missing stamps and the sync policy

Session P8 makes inventory sync reconcile manual eBay-side changes instead of only quantity.
It adds:

1. ``inventory_sync_runs`` — one audit row per sync run (scope, trigger, status, counts and
   calls), so a catalogue walk, a selected run and a single-row sync are all traceable.
2. ``listing_sync_changes`` — one row per difference found or resolved (price/quantity
   conflict, content drift field, missing listing) with the eBay value, the local value and
   the resolution.
3. Additive nullable columns on ``product_listings``: ``drift_fields`` (JSON list of drifted
   content fields), ``drift_detected_at`` and ``missing_on_ebay_at``. An upgraded listing with
   no drift/missing flag is untouched (all NULL), so existing rows keep working.
4. ``app_settings['ebay.sync_policy']`` — the seeded sync policy (``auto_pull_content`` false,
   ``auto_end_missing`` true, ``missing_grace_minutes`` 60), inserted only when missing so an
   owner's edits survive a redeploy.

Downgrade drops the columns, the two tables and the seeded row, so ``upgrade head`` →
``downgrade -1`` → ``upgrade head`` round-trips cleanly.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-16 18:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

SYNC_POLICY_KEY = "ebay.sync_policy"
SYNC_POLICY_DESCRIPTION = (
    "Two-way inventory sync policy: content drift handling, missing-listing grace and auto-end."
)
SYNC_POLICY_SEED: dict[str, object] = {
    "auto_pull_content": False,
    "auto_end_missing": True,
    "missing_grace_minutes": 60,
}

SYNC_SCOPE_VALUES = ("CATALOGUE", "SELECTED", "SINGLE")
SYNC_TRIGGER_VALUES = ("MANUAL", "WORKER")
SYNC_RUN_STATUS_VALUES = ("RUNNING", "COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED")
SYNC_CHANGE_KIND_VALUES = ("PRICE", "QUANTITY", "STATUS", "CONTENT", "LISTING_MISSING")
SYNC_CHANGE_RESOLUTION_VALUES = (
    "APPLIED_FROM_EBAY",
    "CONFLICT",
    "ACKNOWLEDGED",
    "PULLED_LOCALLY",
    "PUSHED_TO_EBAY",
    "MARKED_ENDED",
    "AUTO_RESOLVED",
)


def _in_clause(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _seed_sync_policy() -> None:
    """Insert the sync-policy document when missing; never overwrite an edited one."""
    connection = op.get_bind()
    exists = connection.execute(
        sa.text("SELECT COUNT(*) FROM app_settings WHERE key = :key"),
        {"key": SYNC_POLICY_KEY},
    ).scalar_one()
    if exists:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description, updated_at) "
            "VALUES (:key, :value, :description, :updated_at)"
        ),
        {
            "key": SYNC_POLICY_KEY,
            "value": json.dumps(SYNC_POLICY_SEED),
            "description": SYNC_POLICY_DESCRIPTION,
            "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
        },
    )


def upgrade() -> None:
    """Add the listing drift/missing stamps, the two sync tables and the seed row."""
    with op.batch_alter_table("product_listings", schema=None) as batch_op:
        batch_op.add_column(sa.Column("drift_fields", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("drift_detected_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("missing_on_ebay_at", sa.DateTime(), nullable=True))

    op.create_table(
        "inventory_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("scope", sa.String(length=32), nullable=False, server_default="CATALOGUE"),
        sa.Column("triggered_by", sa.String(length=32), nullable=False, server_default="MANUAL"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="RUNNING"),
        sa.Column("marketplace_id", sa.String(length=32), nullable=False),
        sa.Column("product_id", sa.Integer(), nullable=True),
        sa.Column("requested_ids", sa.JSON(), nullable=True),
        sa.Column("products_scanned", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("products_updated", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("listings_updated", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("skipped", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("conflicts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("drift_detected", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("missing_listings", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("changes_recorded", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("ebay_calls", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("orders_error", sa.Text(), nullable=True),
        sa.Column("errors", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            f"scope IN ({_in_clause(SYNC_SCOPE_VALUES)})",
            name="ck_inventory_sync_runs_scope",
        ),
        sa.CheckConstraint(
            f"triggered_by IN ({_in_clause(SYNC_TRIGGER_VALUES)})",
            name="ck_inventory_sync_runs_triggered_by",
        ),
        sa.CheckConstraint(
            f"status IN ({_in_clause(SYNC_RUN_STATUS_VALUES)})",
            name="ck_inventory_sync_runs_status",
        ),
    )
    op.create_index("ix_inventory_sync_runs_started_at", "inventory_sync_runs", ["started_at"])
    op.create_index("ix_inventory_sync_runs_status", "inventory_sync_runs", ["status"])

    op.create_table(
        "listing_sync_changes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "sync_run_id",
            sa.Integer(),
            sa.ForeignKey("inventory_sync_runs.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "product_id",
            sa.Integer(),
            sa.ForeignKey("products.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "listing_id",
            sa.Integer(),
            sa.ForeignKey("product_listings.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("kind", sa.String(length=32), nullable=False),
        sa.Column("field", sa.String(length=64), nullable=True),
        sa.Column("ebay_value", sa.JSON(), nullable=True),
        sa.Column("local_value", sa.JSON(), nullable=True),
        sa.Column("resolution", sa.String(length=32), nullable=False, server_default="CONFLICT"),
        sa.Column("message", sa.Text(), nullable=True),
        sa.Column("resolved_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            f"kind IN ({_in_clause(SYNC_CHANGE_KIND_VALUES)})",
            name="ck_listing_sync_changes_kind",
        ),
        sa.CheckConstraint(
            f"resolution IN ({_in_clause(SYNC_CHANGE_RESOLUTION_VALUES)})",
            name="ck_listing_sync_changes_resolution",
        ),
    )
    op.create_index(
        "ix_listing_sync_changes_product_resolution",
        "listing_sync_changes",
        ["product_id", "resolution"],
    )
    op.create_index("ix_listing_sync_changes_run", "listing_sync_changes", ["sync_run_id"])
    op.create_index("ix_listing_sync_changes_kind", "listing_sync_changes", ["kind"])

    _seed_sync_policy()


def downgrade() -> None:
    """Drop the two tables, the listing stamps and the seeded policy row."""
    op.execute(
        sa.text("DELETE FROM app_settings WHERE key = :key").bindparams(key=SYNC_POLICY_KEY)
    )
    op.drop_index("ix_listing_sync_changes_kind", table_name="listing_sync_changes")
    op.drop_index("ix_listing_sync_changes_run", table_name="listing_sync_changes")
    op.drop_index(
        "ix_listing_sync_changes_product_resolution", table_name="listing_sync_changes"
    )
    op.drop_table("listing_sync_changes")
    op.drop_index("ix_inventory_sync_runs_status", table_name="inventory_sync_runs")
    op.drop_index("ix_inventory_sync_runs_started_at", table_name="inventory_sync_runs")
    op.drop_table("inventory_sync_runs")

    with op.batch_alter_table("product_listings", schema=None) as batch_op:
        batch_op.drop_column("missing_on_ebay_at")
        batch_op.drop_column("drift_detected_at")
        batch_op.drop_column("drift_fields")
