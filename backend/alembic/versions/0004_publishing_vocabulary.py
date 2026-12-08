"""publishing vocabulary for Step 6 (stages, run mode, offer status)

Step 1 shipped a narrower vocabulary than PLAN.md §3.3, because nothing wrote these tables
until Step 6:

* ``publish_runs.mode`` was ``DRAFT/LIVE`` — the plan's dry run is a first-class mode, so it
  becomes ``DRY_RUN/LIVE``;
* ``publish_items.stage`` only had ``OFFER/PUBLISH`` — a run also uploads images and writes
  inventory items, so the plan's ``IMAGE_UPLOAD/INVENTORY_ITEM/OFFER/PUBLISH/DONE`` is used;
* ``publish_items.status`` said ``SUCCEEDED``; the plan says ``SUCCESS``;
* ``product_listings.offer_status`` was ``DRAFT/PUBLISHED/ENDED/OUT_OF_STOCK``; the plan's
  eBay-facing lifecycle is ``CREATED/PUBLISHED/ENDED/SOLD/SUSPENDED/ERROR``.

SQLite cannot alter a ``CHECK`` constraint in place, so all three tables are rebuilt with the
same ``CREATE …__step6 → INSERT … SELECT → DROP → RENAME`` approach as revisions 0002/0003.
Alembic opens its own connection (the app's ``PRAGMA foreign_keys=ON`` listener is not
installed there), so dropping the parent table cannot cascade into the child mid-rebuild.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08 22:10:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


_RUNS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    mode VARCHAR(32) DEFAULT '{mode_default}' NOT NULL,
    status VARCHAR(32) DEFAULT 'PENDING' NOT NULL,
    "filter" JSON,
    requested_product_count INTEGER DEFAULT 0 NOT NULL,
    chunk_size INTEGER DEFAULT (25) NOT NULL,
    estimated_ebay_calls INTEGER DEFAULT 0 NOT NULL,
    actual_ebay_calls INTEGER DEFAULT 0 NOT NULL,
    started_at DATETIME,
    finished_at DATETIME,
    error_summary TEXT,
    created_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_publish_runs_chunk_size_positive CHECK (chunk_size > 0),
    CONSTRAINT ck_publish_runs_requested_count_non_negative CHECK (
        requested_product_count >= 0
    ),
    CONSTRAINT ck_publish_runs_mode CHECK (mode IN ({mode_values})),
    CONSTRAINT ck_publish_runs_status CHECK (
        status IN ('PENDING', 'RUNNING', 'COMPLETED', 'COMPLETED_WITH_ERRORS', 'FAILED',
                   'CANCELLED')
    )
)
"""

RUNS_INDEXES = (
    "CREATE INDEX ix_publish_runs_created_at ON publish_runs (created_at)",
    "CREATE INDEX ix_publish_runs_status ON publish_runs (status)",
)

_ITEMS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    run_id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    stage VARCHAR(32) DEFAULT '{stage_default}' NOT NULL,
    status VARCHAR(32) DEFAULT 'PENDING' NOT NULL,
    ebay_http_status INTEGER,
    ebay_errors JSON,
    offer_id VARCHAR(64),
    listing_id VARCHAR(64),
    attempts INTEGER DEFAULT 1 NOT NULL,
    started_at DATETIME,
    finished_at DATETIME,
    PRIMARY KEY (id),
    CONSTRAINT ck_publish_items_attempts_positive CHECK (attempts >= 1),
    CONSTRAINT ck_publish_items_stage CHECK (stage IN ({stage_values})),
    CONSTRAINT ck_publish_items_status CHECK (status IN ({status_values})),
    FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE CASCADE,
    FOREIGN KEY(run_id) REFERENCES publish_runs (id) ON DELETE CASCADE,
    CONSTRAINT uq_publish_items_run_product UNIQUE (run_id, product_id)
)
"""

ITEM_INDEXES = ("CREATE INDEX ix_publish_items_status ON publish_items (status)",)

_LISTINGS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    marketplace_id VARCHAR(32) NOT NULL,
    ebay_offer_id VARCHAR(64) NOT NULL,
    ebay_listing_id VARCHAR(64),
    offer_status VARCHAR(32) DEFAULT '{offer_status_default}' NOT NULL,
    listing_format VARCHAR(32) DEFAULT 'FIXED_PRICE' NOT NULL,
    quantity INTEGER DEFAULT 1 NOT NULL,
    quantity_sold INTEGER DEFAULT 0 NOT NULL,
    price_cents INTEGER,
    currency VARCHAR(3) DEFAULT 'USD' NOT NULL,
    listed_at DATETIME,
    sold_at DATETIME,
    ended_at DATETIME,
    last_notification_at DATETIME,
    raw JSON,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_product_listings_price_cents_non_negative CHECK (
        price_cents IS NULL OR price_cents >= 0
    ),
    CONSTRAINT ck_product_listings_quantity_non_negative CHECK (quantity >= 0),
    CONSTRAINT ck_product_listings_quantity_sold_non_negative CHECK (quantity_sold >= 0),
    CONSTRAINT ck_product_listings_offer_status CHECK (offer_status IN ({offer_status_values})),
    CONSTRAINT ck_product_listings_listing_format CHECK (
        listing_format IN ('FIXED_PRICE', 'AUCTION')
    ),
    FOREIGN KEY(product_id) REFERENCES products (id) ON DELETE CASCADE,
    CONSTRAINT uq_product_listings_marketplace_offer UNIQUE (marketplace_id, ebay_offer_id)
)
"""

LISTING_INDEXES = (
    "CREATE INDEX ix_product_listings_ebay_listing_id ON product_listings (ebay_listing_id)",
    "CREATE INDEX ix_product_listings_product ON product_listings (product_id)",
)

MODE_VALUES_STEP6 = "'DRY_RUN', 'LIVE'"
MODE_VALUES_STEP1 = "'DRAFT', 'LIVE'"

STAGE_VALUES_STEP6 = "'IMAGE_UPLOAD', 'INVENTORY_ITEM', 'OFFER', 'PUBLISH', 'DONE'"
STAGE_VALUES_STEP1 = "'OFFER', 'PUBLISH'"

ITEM_STATUS_VALUES_STEP6 = "'PENDING', 'RUNNING', 'SUCCESS', 'FAILED', 'SKIPPED'"
ITEM_STATUS_VALUES_STEP1 = "'PENDING', 'RUNNING', 'SUCCEEDED', 'FAILED', 'SKIPPED'"

OFFER_STATUS_VALUES_STEP6 = "'CREATED', 'PUBLISHED', 'ENDED', 'SOLD', 'SUSPENDED', 'ERROR'"
OFFER_STATUS_VALUES_STEP1 = "'DRAFT', 'PUBLISHED', 'ENDED', 'OUT_OF_STOCK'"

#: Explicit column lists keep the ``INSERT … SELECT`` in the same order on the way down.
RUN_COLUMNS = (
    'id, mode, status, "filter", requested_product_count, chunk_size, estimated_ebay_calls, '
    "actual_ebay_calls, started_at, finished_at, error_summary, created_at"
)
ITEM_COLUMNS = (
    "id, run_id, product_id, stage, status, ebay_http_status, ebay_errors, offer_id, "
    "listing_id, attempts, started_at, finished_at"
)
LISTING_COLUMNS = (
    "id, product_id, marketplace_id, ebay_offer_id, ebay_listing_id, offer_status, "
    "listing_format, quantity, quantity_sold, price_cents, currency, listed_at, sold_at, "
    "ended_at, last_notification_at, raw, created_at, updated_at"
)

RUN_SOURCE_UPGRADE = (
    'SELECT id, CASE mode WHEN \'DRAFT\' THEN \'DRY_RUN\' ELSE mode END, status, "filter", '
    "requested_product_count, chunk_size, estimated_ebay_calls, actual_ebay_calls, "
    "started_at, finished_at, error_summary, created_at FROM publish_runs"
)
RUN_SOURCE_DOWNGRADE = (
    'SELECT id, CASE mode WHEN \'DRY_RUN\' THEN \'DRAFT\' ELSE mode END, status, "filter", '
    "requested_product_count, chunk_size, estimated_ebay_calls, actual_ebay_calls, "
    "started_at, finished_at, error_summary, created_at FROM publish_runs"
)

ITEM_SOURCE_UPGRADE = (
    "SELECT id, run_id, product_id, stage, "
    "CASE status WHEN 'SUCCEEDED' THEN 'SUCCESS' ELSE status END, ebay_http_status, "
    "ebay_errors, offer_id, listing_id, attempts, started_at, finished_at FROM publish_items"
)
ITEM_SOURCE_DOWNGRADE = (
    "SELECT id, run_id, product_id, "
    "CASE stage WHEN 'IMAGE_UPLOAD' THEN 'OFFER' WHEN 'INVENTORY_ITEM' THEN 'OFFER' "
    "WHEN 'DONE' THEN 'PUBLISH' ELSE stage END, "
    "CASE status WHEN 'SUCCESS' THEN 'SUCCEEDED' ELSE status END, ebay_http_status, "
    "ebay_errors, offer_id, listing_id, attempts, started_at, finished_at FROM publish_items"
)

LISTING_SOURCE_UPGRADE = (
    "SELECT id, product_id, marketplace_id, ebay_offer_id, ebay_listing_id, "
    "CASE offer_status WHEN 'DRAFT' THEN 'CREATED' WHEN 'OUT_OF_STOCK' THEN 'ENDED' "
    "ELSE offer_status END, listing_format, quantity, quantity_sold, price_cents, currency, "
    "listed_at, sold_at, ended_at, last_notification_at, raw, created_at, updated_at "
    "FROM product_listings"
)
LISTING_SOURCE_DOWNGRADE = (
    "SELECT id, product_id, marketplace_id, ebay_offer_id, ebay_listing_id, "
    "CASE offer_status WHEN 'CREATED' THEN 'DRAFT' WHEN 'SOLD' THEN 'ENDED' "
    "WHEN 'SUSPENDED' THEN 'ENDED' WHEN 'ERROR' THEN 'ENDED' ELSE offer_status END, "
    "listing_format, quantity, quantity_sold, price_cents, currency, listed_at, sold_at, "
    "ended_at, last_notification_at, raw, created_at, updated_at FROM product_listings"
)


def _runs_ddl(table: str, *, mode_values: str, mode_default: str) -> str:
    return _RUNS_TEMPLATE.format(table=table, mode_values=mode_values, mode_default=mode_default)


def _items_ddl(
    table: str, *, stage_values: str, stage_default: str, status_values: str
) -> str:
    return _ITEMS_TEMPLATE.format(
        table=table,
        stage_values=stage_values,
        stage_default=stage_default,
        status_values=status_values,
    )


def _listings_ddl(table: str, *, offer_status_values: str, offer_status_default: str) -> str:
    return _LISTINGS_TEMPLATE.format(
        table=table,
        offer_status_values=offer_status_values,
        offer_status_default=offer_status_default,
    )


def upgrade() -> None:
    """Rebuild the three publishing tables with the Step 6 vocabulary."""
    # --- publish_items (child) ------------------------------------------ #
    op.execute("DROP TABLE IF EXISTS publish_items__step6")
    op.execute(
        _items_ddl(
            "publish_items__step6",
            stage_values=STAGE_VALUES_STEP6,
            stage_default="INVENTORY_ITEM",
            status_values=ITEM_STATUS_VALUES_STEP6,
        )
    )
    op.execute(f"INSERT INTO publish_items__step6 ({ITEM_COLUMNS}) {ITEM_SOURCE_UPGRADE}")
    op.execute("DROP TABLE publish_items")
    op.execute("ALTER TABLE publish_items__step6 RENAME TO publish_items")
    for statement in ITEM_INDEXES:
        op.execute(statement)

    # --- publish_runs (parent) ------------------------------------------ #
    op.execute("DROP TABLE IF EXISTS publish_runs__step6")
    op.execute(
        _runs_ddl("publish_runs__step6", mode_values=MODE_VALUES_STEP6, mode_default="DRY_RUN")
    )
    op.execute(f"INSERT INTO publish_runs__step6 ({RUN_COLUMNS}) {RUN_SOURCE_UPGRADE}")
    op.execute("DROP TABLE publish_runs")
    op.execute("ALTER TABLE publish_runs__step6 RENAME TO publish_runs")
    for statement in RUNS_INDEXES:
        op.execute(statement)

    # --- product_listings ----------------------------------------------- #
    op.execute("DROP TABLE IF EXISTS product_listings__step6")
    op.execute(
        _listings_ddl(
            "product_listings__step6",
            offer_status_values=OFFER_STATUS_VALUES_STEP6,
            offer_status_default="CREATED",
        )
    )
    op.execute(
        f"INSERT INTO product_listings__step6 ({LISTING_COLUMNS}) {LISTING_SOURCE_UPGRADE}"
    )
    op.execute("DROP TABLE product_listings")
    op.execute("ALTER TABLE product_listings__step6 RENAME TO product_listings")
    for statement in LISTING_INDEXES:
        op.execute(statement)


def downgrade() -> None:
    """Restore the Step 1 vocabulary (rows survive via value translation)."""
    op.execute("DROP TABLE IF EXISTS product_listings__legacy")
    op.execute(
        _listings_ddl(
            "product_listings__legacy",
            offer_status_values=OFFER_STATUS_VALUES_STEP1,
            offer_status_default="DRAFT",
        )
    )
    op.execute(
        f"INSERT INTO product_listings__legacy ({LISTING_COLUMNS}) {LISTING_SOURCE_DOWNGRADE}"
    )
    op.execute("DROP TABLE product_listings")
    op.execute("ALTER TABLE product_listings__legacy RENAME TO product_listings")
    for statement in LISTING_INDEXES:
        op.execute(statement)

    op.execute("DROP TABLE IF EXISTS publish_runs__legacy")
    op.execute(
        _runs_ddl("publish_runs__legacy", mode_values=MODE_VALUES_STEP1, mode_default="DRAFT")
    )
    op.execute(f"INSERT INTO publish_runs__legacy ({RUN_COLUMNS}) {RUN_SOURCE_DOWNGRADE}")
    op.execute("DROP TABLE publish_runs")
    op.execute("ALTER TABLE publish_runs__legacy RENAME TO publish_runs")
    for statement in RUNS_INDEXES:
        op.execute(statement)

    op.execute("DROP TABLE IF EXISTS publish_items__legacy")
    op.execute(
        _items_ddl(
            "publish_items__legacy",
            stage_values=STAGE_VALUES_STEP1,
            stage_default="OFFER",
            status_values=ITEM_STATUS_VALUES_STEP1,
        )
    )
    op.execute(f"INSERT INTO publish_items__legacy ({ITEM_COLUMNS}) {ITEM_SOURCE_DOWNGRADE}")
    op.execute("DROP TABLE publish_items")
    op.execute("ALTER TABLE publish_items__legacy RENAME TO publish_items")
    for statement in ITEM_INDEXES:
        op.execute(statement)
