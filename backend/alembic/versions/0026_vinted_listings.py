"""Vinted Stage 2A: the listing bridge, the selling-account lock and the pacing settings

Phase 1A mirrored Vinted (``0018``), Phase 1B invoiced it (``0019``) and Phase 2A reconciled
the payouts (``0020``) — all of it **read-only**. This revision creates the local half of the
one write path the roadmap allows: preparing a listing on Dotb.

1. ``vinted_listings`` — one row per item we are preparing for Vinted. ``dotb_item_id``
   (UNIQUE) is the proof Dotb accepted the pending item, ``vinted_id`` (UNIQUE, nullable) the
   proof Vinted has it; until ``vinted_id`` is set the row is editable through
   ``PATCH /items/{id}``. ``status`` is our own ladder (``LOCAL`` → ``PENDING`` →
   ``VINTED_DRAFT`` / ``SCHEDULED`` → ``LIVE``) and ``dotb_item_status`` keeps Dotb's word
   verbatim. The payload inputs (title, description, ``price_cents``, catalog, brand, size,
   condition, colours, attributes, model, parcel, Dotb-only ``sku``/``location``/
   ``purchase_price_cents``) are stored with the row so the editor never has to call Dotb just
   to show what was sent; ``photos_synced`` / ``photos_fingerprint`` / ``dotb_photos`` record
   what the **append-only** photo set holds (Dotb has no photo-delete route).
2. ``vinted_accounts.is_selling`` / ``is_default_selling`` — the selling-account lock. Every
   listing is created on an account the owner opted in, pre-selecting the default one. Both
   default to ``0``: a sync never opts an account in.
3. ``vinted_sync_runs.listings_fetched`` / ``listings_upserted`` — the Stage 2B wardrobe
   mirror counters, added now so the columns land in one revision.
4. ``app_settings['vinted.listing']`` — the seeded pacing/limits document: the publish spacing
   window (``publish_spacing_min_minutes`` 8, ``publish_spacing_max_minutes`` 25), the local
   publishing window (``publish_window_start_hour`` 8, ``publish_window_end_hour`` 20,
   ``publish_timezone`` ``Europe/London``), ``max_publishes_per_day`` 20,
   ``min_lead_minutes`` 5, and the item defaults (``selling_account_id``,
   ``country``/``currency``, ``default_catalog_id``, ``default_status_id``,
   ``default_package_size_id`` — ``NULL`` means "the catalog's ``standard: true`` size",
   ``max_photos`` 20, ``title_max_chars`` 100, ``description_max_chars`` 2000). The seed never
   overwrites an edited value.

Downgrade drops the table, the three columns and the seeded settings row. Nothing is
backfilled: no row can exist before this revision.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-28 14:00:00.000000
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: ``app_settings`` key holding the listing/pacing document (mirrors ``VINTED_LISTING_KEY``).
VINTED_LISTING_KEY = "vinted.listing"
VINTED_LISTING_DESCRIPTION = (
    "Vinted listing defaults: the selling account, catalog/condition defaults, photo and "
    "text limits, and the anti-ban publish spacing window."
)

#: The seeded document. Kept as a literal here (a migration never imports app code).
VINTED_LISTING_SEED: dict[str, object] = {
    "selling_account_id": None,
    "country": "GB",
    "currency": "GBP",
    "default_catalog_id": None,
    "default_status_id": None,
    "default_package_size_id": None,
    "max_photos": 20,
    "title_max_chars": 100,
    "description_max_chars": 2000,
    "publish_spacing_min_minutes": 8,
    "publish_spacing_max_minutes": 25,
    "publish_window_start_hour": 8,
    "publish_window_end_hour": 20,
    "publish_timezone": "Europe/London",
    "max_publishes_per_day": 20,
    "min_lead_minutes": 5,
}

LISTING_STATUS_VALUES: tuple[str, ...] = (
    "LOCAL",
    "PENDING",
    "VINTED_DRAFT",
    "SCHEDULED",
    "LIVE",
    "ENDED",
    "FAILED",
)
LISTING_SOURCE_VALUES: tuple[str, ...] = ("LOCAL", "MIRROR")

ACCOUNT_LOCK_COLUMNS: tuple[str, ...] = ("is_default_selling", "is_selling")
SYNC_RUN_COLUMNS: tuple[str, ...] = ("listings_fetched", "listings_upserted")


def _in_clause(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _seed_setting(key: str, value: dict[str, object], description: str) -> None:
    """Insert one settings document when missing; never overwrite an edited one."""
    connection = op.get_bind()
    exists = connection.execute(
        sa.text("SELECT COUNT(*) FROM app_settings WHERE key = :key"), {"key": key}
    ).scalar_one()
    if exists:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description, updated_at) "
            "VALUES (:key, :value, :description, :updated_at)"
        ),
        {
            "key": key,
            "value": json.dumps(value),
            "description": description,
            "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
        },
    )


def _create_listings() -> None:
    op.create_table(
        "vinted_listings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("product_id", sa.Integer(), nullable=True),
        sa.Column("sku_code", sa.String(length=64), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("dotb_account_id", sa.String(length=64), nullable=True),
        sa.Column("dotb_item_id", sa.String(length=64), nullable=True),
        sa.Column("vinted_id", sa.BigInteger(), nullable=True),
        sa.Column("source", sa.String(length=32), nullable=False, server_default="LOCAL"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="LOCAL"),
        sa.Column("dotb_item_status", sa.String(length=32), nullable=True),
        sa.Column("vinted_status", sa.String(length=32), nullable=True),
        sa.Column("missing_on_dotb_at", sa.DateTime(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(), nullable=False),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("sold_at", sa.DateTime(), nullable=True),
        sa.Column("ended_at", sa.DateTime(), nullable=True),
        sa.Column("title", sa.String(length=255), nullable=True),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("price_cents", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=True),
        sa.Column("catalog_id", sa.BigInteger(), nullable=True),
        sa.Column("brand_id", sa.BigInteger(), nullable=True),
        sa.Column("brand_text", sa.String(length=120), nullable=True),
        sa.Column("status_id", sa.BigInteger(), nullable=True),
        sa.Column("size_id", sa.BigInteger(), nullable=True),
        sa.Column("package_size_id", sa.BigInteger(), nullable=True),
        sa.Column("color_ids", sa.JSON(), nullable=True),
        sa.Column("item_attributes", sa.JSON(), nullable=True),
        sa.Column("model", sa.JSON(), nullable=True),
        sa.Column("parcel", sa.JSON(), nullable=True),
        sa.Column("location", sa.String(length=64), nullable=True),
        sa.Column("purchase_price_cents", sa.Integer(), nullable=True),
        sa.Column("photos_synced", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("photos_fingerprint", sa.String(length=64), nullable=True),
        sa.Column("dotb_photos", sa.JSON(), nullable=True),
        sa.Column("schedule_id", sa.String(length=64), nullable=True),
        sa.Column("schedule_status", sa.String(length=32), nullable=True),
        sa.Column("publish_wanted", sa.Boolean(), nullable=True),
        sa.Column("publish_at", sa.DateTime(), nullable=True),
        sa.Column("schedule_finished_at", sa.DateTime(), nullable=True),
        sa.Column("schedule_error_code", sa.String(length=64), nullable=True),
        sa.Column("schedule_error_detail", sa.Text(), nullable=True),
        sa.Column("item_payload", sa.JSON(), nullable=True),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["product_id"], ["products.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["account_id"], ["vinted_accounts.id"], ondelete="SET NULL"),
        sa.UniqueConstraint("dotb_item_id", name="uq_vinted_listings_dotb_item_id"),
        sa.UniqueConstraint("vinted_id", name="uq_vinted_listings_vinted_id"),
        sa.CheckConstraint(
            "price_cents IS NULL OR price_cents >= 0",
            name="ck_vinted_listings_price_cents_non_negative",
        ),
        sa.CheckConstraint(
            "purchase_price_cents IS NULL OR purchase_price_cents >= 0",
            name="ck_vinted_listings_purchase_price_cents_non_negative",
        ),
        sa.CheckConstraint(
            f"status IN ({_in_clause(LISTING_STATUS_VALUES)})",
            name="ck_vinted_listings_status",
        ),
        sa.CheckConstraint(
            f"source IN ({_in_clause(LISTING_SOURCE_VALUES)})",
            name="ck_vinted_listings_source",
        ),
    )
    op.create_index("ix_vinted_listings_product", "vinted_listings", ["product_id"])
    op.create_index("ix_vinted_listings_sku_code", "vinted_listings", ["sku_code"])
    op.create_index("ix_vinted_listings_account", "vinted_listings", ["account_id"])
    op.create_index("ix_vinted_listings_status", "vinted_listings", ["status"])
    op.create_index("ix_vinted_listings_publish_at", "vinted_listings", ["publish_at"])


def upgrade() -> None:
    """Create the listing bridge, the selling-account lock and the pacing settings."""
    _create_listings()
    op.add_column(
        "vinted_accounts",
        sa.Column("is_selling", sa.Boolean(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "vinted_accounts",
        sa.Column(
            "is_default_selling", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column(
        "vinted_sync_runs",
        sa.Column("listings_fetched", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "vinted_sync_runs",
        sa.Column(
            "listings_upserted", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )
    _seed_setting(VINTED_LISTING_KEY, VINTED_LISTING_SEED, VINTED_LISTING_DESCRIPTION)


def downgrade() -> None:
    """Drop the listing bridge, the three columns and the seeded settings row."""
    op.drop_index("ix_vinted_listings_publish_at", table_name="vinted_listings")
    op.drop_index("ix_vinted_listings_status", table_name="vinted_listings")
    op.drop_index("ix_vinted_listings_account", table_name="vinted_listings")
    op.drop_index("ix_vinted_listings_sku_code", table_name="vinted_listings")
    op.drop_index("ix_vinted_listings_product", table_name="vinted_listings")
    op.drop_table("vinted_listings")
    for column in ACCOUNT_LOCK_COLUMNS:
        op.drop_column("vinted_accounts", column)
    for column in SYNC_RUN_COLUMNS:
        op.drop_column("vinted_sync_runs", column)
    op.get_bind().execute(
        sa.text("DELETE FROM app_settings WHERE key = :key"), {"key": VINTED_LISTING_KEY}
    )
