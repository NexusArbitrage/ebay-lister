"""inventory sync — sold-out quantity + per-listing sync bookkeeping

The Inventory tab is the first writer of two states Step 1 could not store:

1. **``products.quantity`` had to be ≥ 1.** Step 1 assumed every product was a one-off, so
   ``ck_products_quantity_positive`` made a sold-out item unstorable. The publish rule ("never
   publish a zero-quantity listing") is a *mapper* rule (``max(1, …)``), not a storage rule:
   once eBay is polled, an item legitimately sits at 0. The constraint becomes
   ``ck_products_quantity_non_negative`` (``quantity >= 0``).
2. **``product_listings`` had nowhere to record when it was last polled.** Inventory sync
   needs ``last_synced_at`` (the "as of" stamp the UI shows) and ``last_sync_error`` (why a
   particular row could not be refreshed, without failing the whole run).

SQLite cannot alter a ``CHECK`` constraint in place, so ``products`` is rebuilt with the same
``CREATE …__step7 → INSERT … SELECT → DROP → RENAME`` approach as revisions 0002-0004. Alembic
opens its own connection, so the app's ``PRAGMA foreign_keys=ON`` listener is not installed
here and dropping the parent table cannot cascade into the seven tables that reference it.
``product_listings`` is rebuilt for the same reason (two new columns, and its indexes have to
be recreated after a rebuild anyway).

Downgrade clamps a stored ``0`` back to ``1`` before re-imposing ``quantity >= 1``, so a
database that has already synced a sold-out item still downgrades cleanly instead of failing
the old constraint.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-10 20:45:00.000000

"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

#: Every ``products`` status token (``app.db.enums.ProductStatus``, unchanged since Step 1).
PRODUCT_STATUS_VALUES = (
    "'DRAFT', 'APPROVED', 'PUBLISHING', 'PUBLISH_FAILED', 'PUBLISHED', 'SOLD', 'ENDED', 'ARCHIVED'"
)

#: Every ``product_listings.offer_status`` token (``app.db.enums.OfferStatus``, revision 0004).
OFFER_STATUS_VALUES = "'CREATED', 'PUBLISHED', 'ENDED', 'SOLD', 'SUSPENDED', 'ERROR'"

_PRODUCTS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    sku_id INTEGER NOT NULL,
    sku_code VARCHAR(64) NOT NULL,
    status VARCHAR(32) DEFAULT 'DRAFT' NOT NULL,
    title TEXT,
    description TEXT,
    brand VARCHAR(120),
    product_code TEXT,
    category_id VARCHAR(32),
    category_name VARCHAR(255),
    category_path VARCHAR(512),
    item_specifics JSON DEFAULT '{{}}' NOT NULL,
    condition_code VARCHAR(64),
    condition_description TEXT,
    price_cents INTEGER,
    currency VARCHAR(3) DEFAULT 'USD' NOT NULL,
    quantity INTEGER DEFAULT 1 NOT NULL,
    storage_bin VARCHAR(64),
    ebay_offer_id VARCHAR(64),
    ebay_listing_id VARCHAR(64),
    ebay_marketplace_id VARCHAR(32),
    published_at DATETIME,
    sold_at DATETIME,
    ended_at DATETIME,
    last_ebay_sync_at DATETIME,
    ai_generated_at DATETIME,
    archived_at DATETIME,
    notes TEXT,
    created_at DATETIME NOT NULL,
    updated_at DATETIME NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT ck_products_price_cents_non_negative CHECK (
        price_cents IS NULL OR price_cents >= 0
    ),
    CONSTRAINT {quantity_constraint} CHECK ({quantity_check}),
    CONSTRAINT ck_products_status CHECK (status IN ({status_values})),
    FOREIGN KEY(sku_id) REFERENCES skus (id) ON DELETE RESTRICT,
    CONSTRAINT uq_products_sku_code UNIQUE (sku_code),
    CONSTRAINT uq_products_sku_id UNIQUE (sku_id)
)
"""

#: Recreated after the rebuild: dropping a SQLite table drops its indexes with it.
PRODUCT_INDEXES = (
    "CREATE INDEX ix_products_created_at ON products (created_at)",
    "CREATE INDEX ix_products_ebay_listing_id ON products (ebay_listing_id)",
    "CREATE INDEX ix_products_ebay_offer_id ON products (ebay_offer_id)",
    "CREATE INDEX ix_products_status ON products (status)",
    "CREATE INDEX ix_products_storage_bin ON products (storage_bin)",
)

PRODUCT_COLUMNS = (
    "id, sku_id, sku_code, status, title, description, brand, product_code, category_id, "
    "category_name, category_path, item_specifics, condition_code, condition_description, "
    "price_cents, currency, quantity, storage_bin, ebay_offer_id, ebay_listing_id, "
    "ebay_marketplace_id, published_at, sold_at, ended_at, last_ebay_sync_at, "
    "ai_generated_at, archived_at, notes, created_at, updated_at"
)

_LISTINGS_TEMPLATE = """
CREATE TABLE {table} (
    id INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    marketplace_id VARCHAR(32) NOT NULL,
    ebay_offer_id VARCHAR(64) NOT NULL,
    ebay_listing_id VARCHAR(64),
    offer_status VARCHAR(32) DEFAULT 'CREATED' NOT NULL,
    listing_format VARCHAR(32) DEFAULT 'FIXED_PRICE' NOT NULL,
    quantity INTEGER DEFAULT 1 NOT NULL,
    quantity_sold INTEGER DEFAULT 0 NOT NULL,
    price_cents INTEGER,
    currency VARCHAR(3) DEFAULT 'USD' NOT NULL,
    listed_at DATETIME,
    sold_at DATETIME,
    ended_at DATETIME,
    last_notification_at DATETIME,
    {sync_columns}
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

SYNC_COLUMNS_STEP7 = "last_synced_at DATETIME,\n    last_sync_error TEXT,"
SYNC_COLUMNS_STEP6 = ""

LISTING_INDEXES_STEP7 = (
    "CREATE INDEX ix_product_listings_ebay_listing_id ON product_listings (ebay_listing_id)",
    "CREATE INDEX ix_product_listings_offer_status ON product_listings (offer_status)",
    "CREATE INDEX ix_product_listings_product ON product_listings (product_id)",
)

LISTING_INDEXES_STEP6 = (
    "CREATE INDEX ix_product_listings_ebay_listing_id ON product_listings (ebay_listing_id)",
    "CREATE INDEX ix_product_listings_product ON product_listings (product_id)",
)

LISTING_COLUMNS_STEP6 = (
    "id, product_id, marketplace_id, ebay_offer_id, ebay_listing_id, offer_status, "
    "listing_format, quantity, quantity_sold, price_cents, currency, listed_at, sold_at, "
    "ended_at, last_notification_at, raw, created_at, updated_at"
)

LISTING_COLUMNS_STEP7 = (
    "id, product_id, marketplace_id, ebay_offer_id, ebay_listing_id, offer_status, "
    "listing_format, quantity, quantity_sold, price_cents, currency, listed_at, sold_at, "
    "ended_at, last_notification_at, last_synced_at, last_sync_error, raw, created_at, "
    "updated_at"
)

#: The two new stamps start empty: nothing has been polled yet when the revision runs.
LISTING_SOURCE_UPGRADE = (
    "SELECT id, product_id, marketplace_id, ebay_offer_id, ebay_listing_id, offer_status, "
    "listing_format, quantity, quantity_sold, price_cents, currency, listed_at, sold_at, "
    "ended_at, last_notification_at, NULL, NULL, raw, created_at, updated_at "
    "FROM product_listings"
)

LISTING_SOURCE_DOWNGRADE = (
    "SELECT id, product_id, marketplace_id, ebay_offer_id, ebay_listing_id, offer_status, "
    "listing_format, quantity, quantity_sold, price_cents, currency, listed_at, sold_at, "
    "ended_at, last_notification_at, raw, created_at, updated_at FROM product_listings"
)


def _products_ddl(*, quantity_constraint: str, quantity_check: str) -> str:
    """The ``products`` DDL with whichever ``quantity`` constraint is asked for."""
    return _PRODUCTS_TEMPLATE.format(
        table="products__step7",
        quantity_constraint=quantity_constraint,
        quantity_check=quantity_check,
        status_values=PRODUCT_STATUS_VALUES,
    )


def _listings_ddl(*, sync_columns: str) -> str:
    """The ``product_listings`` DDL, with or without the two sync stamps."""
    return _LISTINGS_TEMPLATE.format(
        table="product_listings__step7",
        sync_columns=sync_columns,
        offer_status_values=OFFER_STATUS_VALUES,
    )


def _rebuild_products(
    *, quantity_constraint: str, quantity_check: str, quantity_expr: str
) -> None:
    """Swap ``products`` for a copy carrying the ``quantity`` constraint asked for."""
    connection = op.get_bind()
    # Seven tables carry a ``REFERENCES products`` clause. SQLite's modern RENAME rewrites
    # cross-table references — and refuses to when the referenced table is momentarily gone —
    # so the legacy behaviour (a pure rename) is switched on for the duration of the rebuild.
    connection.exec_driver_sql("PRAGMA legacy_alter_table=ON")
    try:
        op.execute("DROP TABLE IF EXISTS products__step7")
        op.execute(
            _products_ddl(quantity_constraint=quantity_constraint, quantity_check=quantity_check)
        )
        select_columns = PRODUCT_COLUMNS.replace("quantity,", f"{quantity_expr} AS quantity,", 1)
        op.execute(
            f"INSERT INTO products__step7 ({PRODUCT_COLUMNS}) SELECT {select_columns} FROM products"
        )
        op.execute("DROP TABLE products")
        op.execute("ALTER TABLE products__step7 RENAME TO products")
        for statement in PRODUCT_INDEXES:
            op.execute(statement)
    finally:
        connection.exec_driver_sql("PRAGMA legacy_alter_table=OFF")


def _rebuild_listings(*, sync_columns: str, indexes: Sequence[str], source: str) -> None:
    """Swap ``product_listings`` for the shape of the revision being applied."""
    column_list = LISTING_COLUMNS_STEP7 if sync_columns else LISTING_COLUMNS_STEP6
    op.execute("DROP TABLE IF EXISTS product_listings__step7")
    op.execute(_listings_ddl(sync_columns=sync_columns))
    op.execute(f"INSERT INTO product_listings__step7 ({column_list}) {source}")
    op.execute("DROP TABLE product_listings")
    op.execute("ALTER TABLE product_listings__step7 RENAME TO product_listings")
    for statement in indexes:
        op.execute(statement)


def upgrade() -> None:
    """Allow a sold-out quantity and add the per-listing sync stamps."""
    _rebuild_products(
        quantity_constraint="ck_products_quantity_non_negative",
        quantity_check="quantity >= 0",
        quantity_expr="quantity",
    )
    _rebuild_listings(
        sync_columns=SYNC_COLUMNS_STEP7,
        indexes=LISTING_INDEXES_STEP7,
        source=LISTING_SOURCE_UPGRADE,
    )


def downgrade() -> None:
    """Restore ``quantity >= 1`` (clamping stored zeros) and drop the sync stamps."""
    _rebuild_products(
        quantity_constraint="ck_products_quantity_positive",
        quantity_check="quantity >= 1",
        # A sold-out row cannot satisfy the old constraint, so 0 becomes 1 rather than
        # making the downgrade fail halfway through.
        quantity_expr="CASE WHEN quantity < 1 THEN 1 ELSE quantity END",
    )
    _rebuild_listings(
        sync_columns=SYNC_COLUMNS_STEP6,
        indexes=LISTING_INDEXES_STEP6,
        source=LISTING_SOURCE_DOWNGRADE,
    )
