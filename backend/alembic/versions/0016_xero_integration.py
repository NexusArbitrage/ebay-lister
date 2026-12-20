"""Direct Xero integration: the connection, the document ledger and the LMB40-LMB49 mapping seed

Roadmap P2-9 replaces LinkMyBooks with a dormant-by-default, manual-only direct Xero link.
This revision adds the two tables that hold its state plus the chart-of-accounts mapping:

1. ``xero_connections`` — the linked Xero organisation: ``tenant_id`` (the
   ``Xero-tenant-id`` header), tenant name/type, the rotating OAuth ``access_token`` /
   ``refresh_token``, when the access token expires and the granted scopes.
2. ``xero_documents`` — one row per Xero document planned or pushed for a payout, unique on
   ``(payout_id, doc_type, part)``. ``part`` is ``single``, ``rollover_prev`` (last day of
   Month 1) or ``payout`` (dated ``payout_date``) — the LinkMyBooks split-month pair — and
   a COGS manual journal is ``doc_type = MANUAL_JOURNAL`` / ``part = single``. The payload,
   its hash, the deterministic ``idempotency_key``, Xero's document id/number, the CSV
   attachment state and the error make every push auditable and retry-safe.
3. ``app_settings['accounting.xero_mapping']`` — the ``LMB40``-``LMB49`` account codes and
   tax types taken from a real LinkMyBooks Xero chart of accounts, plus the blank COGS
   ``cogs_expense_account`` / ``inventory_asset_account`` fields. Seeded only when missing so
   an owner's edits survive.

Downgrade drops the two tables and the seeded row, so ``upgrade head`` → ``downgrade -1`` →
``upgrade head`` round-trips cleanly.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-20 10:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

XERO_MAPPING_KEY = "accounting.xero_mapping"
XERO_MAPPING_DESCRIPTION = (
    "Xero chart-of-accounts mapping (LMB40-LMB49) and tax types for the payout invoice/bill, "
    "the split-month rollover and the opt-in COGS manual journal."
)
XERO_MAPPING_SEED: dict[str, object] = {
    "accounts": {
        "sales": {"code": "LMB40", "name": "eBay Sales", "tax_type": "OUTPUT2"},
        "refunds": {"code": "LMB41", "name": "eBay Refunds", "tax_type": "OUTPUT2"},
        "shipping": {"code": "LMB42", "name": "eBay Shipping", "tax_type": "OUTPUT2"},
        "shipping_refunds": {
            "code": "LMB43",
            "name": "eBay Shipping Refunds",
            "tax_type": "OUTPUT2",
        },
        "fees": {"code": "LMB44", "name": "eBay Fees", "tax_type": "INPUT2"},
        "clearing": {
            "code": "LMB45",
            "name": "eBay Dispute Reserved Balances",
            "tax_type": "NONE",
        },
        "rollover": {
            "code": "LMB46",
            "name": "eBay Split Month Rollovers",
            "tax_type": "NONE",
        },
        "sales_tax": {"code": "LMB47", "name": "eBay Sales Tax", "tax_type": "NONE"},
        "loans": {"code": "LMB48", "name": "eBay Loans", "tax_type": "NONE"},
        "purchases": {"code": "LMB49", "name": "eBay Purchases", "tax_type": "NONE"},
    },
    "export_tax_type": "ZERORATEDOUTPUT",
    "zero_rated_orders": [],
    "verified": False,
    "cogs_expense_account": "",
    "inventory_asset_account": "",
}


def _seed_xero_mapping() -> None:
    """Insert the mapping document when missing; never overwrite an edited one."""
    connection = op.get_bind()
    exists = connection.execute(
        sa.text("SELECT COUNT(*) FROM app_settings WHERE key = :key"),
        {"key": XERO_MAPPING_KEY},
    ).scalar_one()
    if exists:
        return
    connection.execute(
        sa.text(
            "INSERT INTO app_settings (key, value, description, updated_at) "
            "VALUES (:key, :value, :description, :updated_at)"
        ),
        {
            "key": XERO_MAPPING_KEY,
            "value": json.dumps(XERO_MAPPING_SEED),
            "description": XERO_MAPPING_DESCRIPTION,
            "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
        },
    )


def upgrade() -> None:
    """Create the two Xero tables and seed ``accounting.xero_mapping``."""
    op.create_table(
        "xero_connections",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("tenant_id", sa.String(length=64), nullable=False),
        sa.Column("tenant_name", sa.String(length=255), nullable=True),
        sa.Column("tenant_type", sa.String(length=32), nullable=True),
        sa.Column("access_token", sa.Text(), nullable=False),
        sa.Column("refresh_token", sa.Text(), nullable=False),
        sa.Column("token_expires_at", sa.DateTime(), nullable=False),
        sa.Column("scopes", sa.Text(), nullable=True),
        sa.Column("last_refreshed_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("connected_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_xero_connections_connected_at", "xero_connections", ["connected_at"])
    op.create_table(
        "xero_documents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("payout_id", sa.String(length=64), nullable=False),
        sa.Column("doc_type", sa.String(length=16), nullable=False),
        sa.Column("part", sa.String(length=16), nullable=False, server_default="single"),
        sa.Column("status", sa.String(length=16), nullable=False, server_default="STAGED"),
        sa.Column("xero_document_id", sa.String(length=64), nullable=True),
        sa.Column("xero_number", sa.String(length=64), nullable=True),
        sa.Column("reference", sa.String(length=255), nullable=True),
        sa.Column("amount_cents", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("currency", sa.String(length=8), nullable=False, server_default="GBP"),
        sa.Column("document_date", sa.Date(), nullable=True),
        sa.Column("payload", sa.JSON(), nullable=True),
        sa.Column("payload_hash", sa.String(length=64), nullable=True),
        sa.Column("idempotency_key", sa.String(length=64), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("pushed_at", sa.DateTime(), nullable=True),
        sa.Column("attachment_name", sa.String(length=255), nullable=True),
        sa.Column("attachment_uploaded_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "payout_id", "doc_type", "part", name="uq_xero_documents_payout_doc_part"
        ),
    )
    op.create_index("ix_xero_documents_payout", "xero_documents", ["payout_id"])
    op.create_index("ix_xero_documents_status", "xero_documents", ["status"])
    op.create_index("ix_xero_documents_doc_type", "xero_documents", ["doc_type"])
    _seed_xero_mapping()


def downgrade() -> None:
    """Drop the Xero tables and the seeded mapping row."""
    op.drop_index("ix_xero_documents_doc_type", table_name="xero_documents")
    op.drop_index("ix_xero_documents_status", table_name="xero_documents")
    op.drop_index("ix_xero_documents_payout", table_name="xero_documents")
    op.drop_table("xero_documents")
    op.drop_index("ix_xero_connections_connected_at", table_name="xero_connections")
    op.drop_table("xero_connections")
    connection = op.get_bind()
    connection.execute(
        sa.text("DELETE FROM app_settings WHERE key = :key"), {"key": XERO_MAPPING_KEY}
    )
