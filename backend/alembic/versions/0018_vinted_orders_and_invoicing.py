"""Vinted via Dotb (Phase 1A): the account/order/event mirror, sync audit and invoicing ledger

Roadmap P2-12 adds Vinted as a second sales channel, read through the Dotb Public REST API
v1 behind a swappable provider. This revision creates the six tables Phase 1A (read-only)
writes and the two settings documents Phase 1B (invoicing / PDFs) will read:

1. ``vinted_accounts`` — one row per Vinted account Dotb reports (unique
   ``dotb_account_id``): login, channel (``desktop`` / ``bridge``), both connection blocks
   and the token scopes.
2. ``vinted_orders`` — one row per Dotb order (unique ``dotb_order_id``): raw and
   normalized status, our derived ``lifecycle_state`` (CHECK over
   ``IN_TRANSIT``/``DELIVERED_HOLD``/``CLEARED_AVAILABLE``/``WITHDRAWN``/``RETURNED_REFUNDED``/
   ``CANCELLED``), the transition timestamps (``delivered_at``, ``estimated_clear_at``,
   ``cleared_at``, ``refunded_at``, ``cancelled_at``; ``withdrawn_at`` reserved for Phase 2),
   integer-cent money (``payout_cents`` may be negative — no non-negative CHECK), identifiers,
   shipping address fields and the last raw payload.
3. ``vinted_order_items`` — the order's line items, unique on ``dotb_order_item_id``, with a
   nullable ``product_id`` FK to ``products.id`` (``SET NULL``) re-derived from the SKU.
4. ``vinted_events`` — mirrored Dotb events, unique on ``event_id`` (the Dotb event id; a
   webhook delivery uses the body's ``id`` falling back to ``webhook-id`` so both sources
   dedupe on the same key). ``source`` is plain ``VARCHAR(16)`` (``POLL`` / ``WEBHOOK``);
   ``status`` is a CHECK over ``PENDING``/``PROCESSED``/``IGNORED``/``FAILED``.
5. ``vinted_sync_runs`` — one audit row per sync: trigger (``MANUAL``/``WORKER``), status
   (``RUNNING``/``COMPLETED``/``COMPLETED_WITH_ERRORS``/``FAILED``), the window, the counts,
   the Dotb calls spent, errors and start/finish timestamps.
6. ``vinted_invoices`` — the Phase 1B invoicing ledger: unique ``invoice_number``, unique
   ``(doc_type, sequence_number)``, ``doc_type`` CHECK (``INVOICE``/``CREDIT_NOTE``) and a
   CHECK that ``gross_cents = net_cents + vat_cents``.

The two seeded settings documents are inserted only when missing, so an owner's edits
survive a re-run:

* ``accounting.seller_identity`` — legal/trading name, address, VAT and company numbers,
  used on the invoices;
* ``accounting.vinted_invoicing`` — the switch, the invoice / credit-note prefixes and
  counters, the VAT rate and when a document is issued.

Downgrade drops the six tables and the two seeded rows, so ``upgrade head`` →
``downgrade -1`` → ``upgrade head`` round-trips cleanly.

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-21 10:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ORDER_LIFECYCLE_VALUES = (
    "IN_TRANSIT",
    "DELIVERED_HOLD",
    "CLEARED_AVAILABLE",
    "WITHDRAWN",
    "RETURNED_REFUNDED",
    "CANCELLED",
)
EVENT_STATUS_VALUES = ("PENDING", "PROCESSED", "IGNORED", "FAILED")
SYNC_STATUS_VALUES = ("RUNNING", "COMPLETED", "COMPLETED_WITH_ERRORS", "FAILED")
SYNC_TRIGGER_VALUES = ("MANUAL", "WORKER")
INVOICE_DOC_TYPE_VALUES = ("INVOICE", "CREDIT_NOTE")

SELLER_IDENTITY_KEY = "accounting.seller_identity"
SELLER_IDENTITY_DESCRIPTION = (
    "Seller identity printed on Vinted invoices: legal/trading name, address, VAT and "
    "company numbers."
)
SELLER_IDENTITY_SEED: dict[str, object] = {
    "legal_name": "",
    "trading_name": "",
    "address_line1": "",
    "address_line2": "",
    "city": "",
    "postal_code": "",
    "country_code": "",
    "email": "",
    "phone": "",
    "vat_registered": False,
    "vat_number": "",
    "company_number": "",
}

VINTED_INVOICING_KEY = "accounting.vinted_invoicing"
VINTED_INVOICING_DESCRIPTION = (
    "Vinted invoicing settings: switch, invoice/credit-note prefixes and counters, VAT rate "
    "and when a document is issued."
)
VINTED_INVOICING_SEED: dict[str, object] = {
    "enabled": False,
    "invoice_prefix": "VIN",
    "next_invoice_number": 1,
    "credit_note_prefix": "VCN",
    "next_credit_note_number": 1,
    "vat_rate_pct": 0.0,
    "issue_on": "CLEARED_AVAILABLE",
    "notes": "",
}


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


def _create_accounts() -> None:
    op.create_table(
        "vinted_accounts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dotb_account_id", sa.String(length=64), nullable=False),
        sa.Column("login", sa.String(length=128), nullable=True),
        sa.Column("vinted_id", sa.BigInteger(), nullable=True),
        sa.Column("country", sa.String(length=8), nullable=True),
        sa.Column("channel", sa.String(length=16), nullable=True),
        sa.Column("desktop_connected", sa.Boolean(), nullable=True),
        sa.Column("desktop_last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("bridge_connected", sa.Boolean(), nullable=True),
        sa.Column("bridge_last_seen_at", sa.DateTime(), nullable=True),
        sa.Column("token_scopes", sa.Text(), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(), nullable=False),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.UniqueConstraint("dotb_account_id", name="uq_vinted_accounts_dotb_account_id"),
    )
    op.create_index("ix_vinted_accounts_login", "vinted_accounts", ["login"])


def _create_orders() -> None:
    op.create_table(
        "vinted_orders",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dotb_order_id", sa.String(length=64), nullable=False),
        sa.Column(
            "account_id",
            sa.Integer(),
            sa.ForeignKey("vinted_accounts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("account_login", sa.String(length=128), nullable=True),
        sa.Column("buyer_login", sa.String(length=128), nullable=True),
        sa.Column("buyer_name", sa.String(length=255), nullable=True),
        sa.Column("buyer_country_code", sa.String(length=8), nullable=True),
        sa.Column("customer_id", sa.String(length=64), nullable=True),
        sa.Column("title", sa.String(length=512), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=True),
        sa.Column("normalized_status", sa.String(length=32), nullable=True),
        sa.Column("transaction_user_status", sa.String(length=64), nullable=True),
        sa.Column("lifecycle_state", sa.String(length=32), nullable=False, server_default="IN_TRANSIT"),
        sa.Column("order_date", sa.DateTime(), nullable=True),
        sa.Column("status_updated_at", sa.DateTime(), nullable=True),
        sa.Column("shipping_deadline_date", sa.DateTime(), nullable=True),
        sa.Column("ready_for_pickup_at", sa.DateTime(), nullable=True),
        sa.Column("delivered_at", sa.DateTime(), nullable=True),
        sa.Column("estimated_clear_at", sa.DateTime(), nullable=True),
        sa.Column("cleared_at", sa.DateTime(), nullable=True),
        sa.Column("refunded_at", sa.DateTime(), nullable=True),
        sa.Column("cancelled_at", sa.DateTime(), nullable=True),
        sa.Column("withdrawn_at", sa.DateTime(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=True),
        sa.Column("original_price_cents", sa.Integer(), nullable=True),
        sa.Column("subtotal_cents", sa.Integer(), nullable=True),
        sa.Column("subtotal_vat_cents", sa.Integer(), nullable=True),
        sa.Column("shipping_cents", sa.Integer(), nullable=True),
        sa.Column("shipping_vat_cents", sa.Integer(), nullable=True),
        sa.Column("service_fee_cents", sa.Integer(), nullable=True),
        sa.Column("vat_rate", sa.String(length=16), nullable=True),
        sa.Column("payout_cents", sa.Integer(), nullable=True),
        sa.Column("gross_profit_cents", sa.Integer(), nullable=True),
        sa.Column("total_cost_cents", sa.Integer(), nullable=True),
        sa.Column("item_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("dotb_invoice_id", sa.String(length=64), nullable=True),
        sa.Column("vinted_order_uuid", sa.String(length=64), nullable=True),
        sa.Column("vinted_transaction_id", sa.BigInteger(), nullable=True),
        sa.Column("vinted_conversation_uuid", sa.String(length=64), nullable=True),
        sa.Column("vinted_conversation_id", sa.BigInteger(), nullable=True),
        sa.Column("carrier_name", sa.String(length=64), nullable=True),
        sa.Column("tracking_code", sa.String(length=128), nullable=True),
        sa.Column("tracking_url", sa.String(length=512), nullable=True),
        sa.Column("shipping_label_url", sa.String(length=1024), nullable=True),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.Column("ship_name", sa.String(length=128), nullable=True),
        sa.Column("ship_line1", sa.String(length=255), nullable=True),
        sa.Column("ship_line2", sa.String(length=255), nullable=True),
        sa.Column("ship_city", sa.String(length=128), nullable=True),
        sa.Column("ship_postal_code", sa.String(length=32), nullable=True),
        sa.Column("ship_country_code", sa.String(length=8), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(), nullable=False),
        sa.Column("raw", sa.JSON(), nullable=True),
        sa.UniqueConstraint("dotb_order_id", name="uq_vinted_orders_dotb_order_id"),
        sa.CheckConstraint(
            f"lifecycle_state IN ({_in_clause(ORDER_LIFECYCLE_VALUES)})",
            name="ck_vinted_orders_lifecycle_state",
        ),
    )
    op.create_index("ix_vinted_orders_account", "vinted_orders", ["account_id"])
    op.create_index("ix_vinted_orders_normalized_status", "vinted_orders", ["normalized_status"])
    op.create_index("ix_vinted_orders_lifecycle_state", "vinted_orders", ["lifecycle_state"])
    op.create_index("ix_vinted_orders_order_date", "vinted_orders", ["order_date"])
    op.create_index("ix_vinted_orders_estimated_clear_at", "vinted_orders", ["estimated_clear_at"])


def _create_order_items() -> None:
    op.create_table(
        "vinted_order_items",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "order_id",
            sa.Integer(),
            sa.ForeignKey("vinted_orders.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("dotb_order_item_id", sa.String(length=64), nullable=False),
        sa.Column("vinted_item_id", sa.String(length=64), nullable=True),
        sa.Column("vinted_id", sa.BigInteger(), nullable=True),
        sa.Column("title", sa.String(length=512), nullable=True),
        sa.Column("catalog_id", sa.BigInteger(), nullable=True),
        sa.Column("sku", sa.String(length=64), nullable=True),
        sa.Column(
            "product_id",
            sa.Integer(),
            sa.ForeignKey("products.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("location", sa.String(length=64), nullable=True),
        sa.Column("thumbnail_url", sa.String(length=1024), nullable=True),
        sa.Column("supplier_link", sa.String(length=1024), nullable=True),
        sa.Column("original_price_cents", sa.Integer(), nullable=True),
        sa.Column("selling_price_cents", sa.Integer(), nullable=True),
        sa.Column("purchase_price_cents", sa.Integer(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=True),
        sa.Column("first_seen_at", sa.DateTime(), nullable=False),
        sa.Column("last_synced_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "dotb_order_item_id", name="uq_vinted_order_items_dotb_order_item_id"
        ),
    )
    op.create_index("ix_vinted_order_items_order", "vinted_order_items", ["order_id"])
    op.create_index("ix_vinted_order_items_sku", "vinted_order_items", ["sku"])
    op.create_index("ix_vinted_order_items_product", "vinted_order_items", ["product_id"])


def _create_events() -> None:
    op.create_table(
        "vinted_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("event_id", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False, server_default="POLL"),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("dotb_order_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("received_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="PENDING"),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("processed_at", sa.DateTime(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.UniqueConstraint("event_id", name="uq_vinted_events_event_id"),
        sa.CheckConstraint(
            f"status IN ({_in_clause(EVENT_STATUS_VALUES)})", name="ck_vinted_events_status"
        ),
    )
    op.create_index("ix_vinted_events_type", "vinted_events", ["event_type"])
    op.create_index("ix_vinted_events_status", "vinted_events", ["status"])
    op.create_index("ix_vinted_events_order", "vinted_events", ["dotb_order_id"])
    op.create_index("ix_vinted_events_created_at", "vinted_events", ["created_at"])


def _create_sync_runs() -> None:
    op.create_table(
        "vinted_sync_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("trigger", sa.String(length=32), nullable=False, server_default="MANUAL"),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="RUNNING"),
        sa.Column("window_start", sa.DateTime(), nullable=True),
        sa.Column("window_end", sa.DateTime(), nullable=True),
        sa.Column("accounts_synced", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("orders_fetched", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("orders_created", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("orders_upserted", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("items_upserted", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("items_removed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("products_linked", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("events_fetched", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("events_processed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("events_ignored", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("events_failed", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("orders_cleared", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("dotb_calls", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("errors", sa.JSON(), nullable=True),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint(
            f"trigger IN ({_in_clause(SYNC_TRIGGER_VALUES)})", name="ck_vinted_sync_runs_trigger"
        ),
        sa.CheckConstraint(
            f"status IN ({_in_clause(SYNC_STATUS_VALUES)})", name="ck_vinted_sync_runs_status"
        ),
    )
    op.create_index("ix_vinted_sync_runs_started_at", "vinted_sync_runs", ["started_at"])
    op.create_index("ix_vinted_sync_runs_status", "vinted_sync_runs", ["status"])


def _create_invoices() -> None:
    op.create_table(
        "vinted_invoices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "order_id",
            sa.Integer(),
            sa.ForeignKey("vinted_orders.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("invoice_number", sa.String(length=32), nullable=False),
        sa.Column("doc_type", sa.String(length=32), nullable=False, server_default="INVOICE"),
        sa.Column("sequence_number", sa.Integer(), nullable=True),
        sa.Column("issued_at", sa.DateTime(), nullable=True),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="GBP"),
        sa.Column("net_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("vat_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("gross_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("vat_rate", sa.String(length=16), nullable=True),
        sa.Column("seller_snapshot", sa.JSON(), nullable=True),
        sa.Column("buyer_snapshot", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("invoice_number", name="uq_vinted_invoices_invoice_number"),
        sa.UniqueConstraint(
            "doc_type", "sequence_number", name="uq_vinted_invoices_doc_sequence"
        ),
        sa.CheckConstraint(
            "gross_cents = net_cents + vat_cents", name="ck_vinted_invoices_gross_cents"
        ),
        sa.CheckConstraint(
            f"doc_type IN ({_in_clause(INVOICE_DOC_TYPE_VALUES)})",
            name="ck_vinted_invoices_doc_type",
        ),
    )
    op.create_index("ix_vinted_invoices_order", "vinted_invoices", ["order_id"])
    op.create_index("ix_vinted_invoices_issued_at", "vinted_invoices", ["issued_at"])


def upgrade() -> None:
    """Create the six Vinted tables and seed the two settings documents."""
    _create_accounts()
    _create_orders()
    _create_order_items()
    _create_events()
    _create_sync_runs()
    _create_invoices()
    _seed_setting(SELLER_IDENTITY_KEY, SELLER_IDENTITY_SEED, SELLER_IDENTITY_DESCRIPTION)
    _seed_setting(VINTED_INVOICING_KEY, VINTED_INVOICING_SEED, VINTED_INVOICING_DESCRIPTION)


def downgrade() -> None:
    """Drop the six Vinted tables and the two seeded settings rows."""
    op.drop_index("ix_vinted_invoices_issued_at", table_name="vinted_invoices")
    op.drop_index("ix_vinted_invoices_order", table_name="vinted_invoices")
    op.drop_table("vinted_invoices")
    op.drop_index("ix_vinted_sync_runs_status", table_name="vinted_sync_runs")
    op.drop_index("ix_vinted_sync_runs_started_at", table_name="vinted_sync_runs")
    op.drop_table("vinted_sync_runs")
    op.drop_index("ix_vinted_events_created_at", table_name="vinted_events")
    op.drop_index("ix_vinted_events_order", table_name="vinted_events")
    op.drop_index("ix_vinted_events_status", table_name="vinted_events")
    op.drop_index("ix_vinted_events_type", table_name="vinted_events")
    op.drop_table("vinted_events")
    op.drop_index("ix_vinted_order_items_product", table_name="vinted_order_items")
    op.drop_index("ix_vinted_order_items_sku", table_name="vinted_order_items")
    op.drop_index("ix_vinted_order_items_order", table_name="vinted_order_items")
    op.drop_table("vinted_order_items")
    op.drop_index("ix_vinted_orders_estimated_clear_at", table_name="vinted_orders")
    op.drop_index("ix_vinted_orders_order_date", table_name="vinted_orders")
    op.drop_index("ix_vinted_orders_lifecycle_state", table_name="vinted_orders")
    op.drop_index("ix_vinted_orders_normalized_status", table_name="vinted_orders")
    op.drop_index("ix_vinted_orders_account", table_name="vinted_orders")
    op.drop_table("vinted_orders")
    op.drop_index("ix_vinted_accounts_login", table_name="vinted_accounts")
    op.drop_table("vinted_accounts")
    connection = op.get_bind()
    connection.execute(
        sa.text("DELETE FROM app_settings WHERE key IN (:seller, :invoicing)"),
        {"seller": SELLER_IDENTITY_KEY, "invoicing": VINTED_INVOICING_KEY},
    )
