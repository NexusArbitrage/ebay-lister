"""Vinted Phase 1B: multi-rate VAT treatments and the invoice snapshot columns

Phase 1A (``0018``) created the mirror and the invoicing ledger shell. This revision makes
the ledger able to carry a real HMRC document — including **mixed-rate bundles** — without
touching a single ``0018`` statement:

1. ``products.vat_treatment`` — ``STANDARD`` / ``ZERO`` / ``NULL`` (inherit). The middle tier
   of the three-tier VAT resolution: order-item override → product → catalog rule → standard.
2. ``vinted_order_items.vat_treatment_override`` — ``STANDARD`` / ``ZERO`` / ``NULL`` for the
   one-off correction on a single Vinted line (the order mirror is not ours to edit), locked
   once the order has an invoice.
3. ``vinted_invoices`` — ``tax_point_date`` (the HMRC tax point), ``related_invoice_id`` (the
   invoice a credit note cancels), ``lines`` and ``vat_breakdown`` (immutable snapshots of the
   apportioned integer-cent line amounts and the per-rate totals), ``notes`` (the footer note
   frozen at issue time so a reprint never picks up a later settings edit), plus the unique
   index ``uq_vinted_invoices_order_doc`` so an order is invoiced once and credited at most
   once.
4. ``vinted_sync_runs.invoices_issued`` — how many documents an auto-issue sync produced
   (0 Dotb calls; the auto-issue is local) — and ``credit_notes_issued``, how many of those
   were credit notes for invoiced orders that had since been refunded or cancelled.
5. The two seeded settings documents are backfilled **merge-when-missing** with the Phase 1B
   keys (``place_of_registration`` on the seller identity; ``zero_rated_catalog_ids``,
   ``auto_issue_on_sync`` and ``hold_unlinked_for_vat_review`` on the invoicing settings), so
   an owner's edits survive and the stored document again equals the service default
   (``vinted_service.default_seller_identity`` / ``default_vinted_invoicing``).

A note on money signs: ``0018`` placed **no** non-negative CHECK on ``vinted_invoices``
``net_cents`` / ``vat_cents`` / ``gross_cents`` (only ``gross_cents = net_cents + vat_cents``
and the ``doc_type`` whitelist), so a negated ``CREDIT_NOTE`` inserts cleanly and there is no
constraint to relax here. The two new VAT columns only accept the two documented values or
``NULL``; every unknown string is refused by the CHECK, which is what keeps "fail safe to
standard" a resolution rule rather than an accident of storage.

Downgrade is deliberately guarded: it refuses while any ``vinted_invoices`` row exists (the
line and breakdown snapshots cannot be reconstructed from the 0018 header alone), then drops
the 0019 columns and indexes and removes the backfilled setting keys (other owner edits stay).

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-21 12:00:00.000000

"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

VAT_TREATMENT_VALUES = ("STANDARD", "ZERO")

#: The self-referencing FK a credit note uses to point at the invoice it cancels.
RELATED_INVOICE_FK = "fk_vinted_invoices_related_invoice_id"

SELLER_IDENTITY_KEY = "accounting.seller_identity"
SELLER_IDENTITY_DESCRIPTION = (
    "Seller identity printed on Vinted invoices: legal/trading name, address, VAT and "
    "company numbers."
)
#: Every key the seller-identity document must hold (0018's twelve + Phase 1B's one).
SELLER_IDENTITY_DEFAULTS: dict[str, object] = {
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
    "place_of_registration": "",
}
#: The keys 0019 introduced on that document (removed again by ``downgrade``).
SELLER_IDENTITY_ADDED_KEYS = ("place_of_registration",)

VINTED_INVOICING_KEY = "accounting.vinted_invoicing"
VINTED_INVOICING_DESCRIPTION = (
    "Vinted invoicing settings: switch, invoice/credit-note prefixes and counters, VAT rate "
    "and when a document is issued."
)
VINTED_INVOICING_DEFAULTS: dict[str, object] = {
    "enabled": False,
    "invoice_prefix": "VIN",
    "next_invoice_number": 1,
    "credit_note_prefix": "VCN",
    "next_credit_note_number": 1,
    "vat_rate_pct": 0.0,
    "issue_on": "CLEARED_AVAILABLE",
    "notes": "",
    "zero_rated_catalog_ids": [],
    "auto_issue_on_sync": False,
    "hold_unlinked_for_vat_review": True,
}
VINTED_INVOICING_ADDED_KEYS = (
    "zero_rated_catalog_ids",
    "auto_issue_on_sync",
    "hold_unlinked_for_vat_review",
)


def _in_clause(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def _stored_document(raw: object) -> dict[str, object] | None:
    """The JSON document stored in one ``app_settings`` row, or ``None`` when unusable."""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _merge_setting(key: str, defaults: dict[str, object], description: str) -> None:
    """Fill any missing key on one settings document; insert the full default when absent."""
    connection = op.get_bind()
    row = connection.execute(
        sa.text("SELECT value FROM app_settings WHERE key = :key"), {"key": key}
    ).first()
    if row is None:
        connection.execute(
            sa.text(
                "INSERT INTO app_settings (key, value, description, updated_at) "
                "VALUES (:key, :value, :description, :updated_at)"
            ),
            {
                "key": key,
                "value": json.dumps(defaults),
                "description": description,
                "updated_at": datetime.now(UTC).replace(tzinfo=None).isoformat(sep=" "),
            },
        )
        return
    stored = _stored_document(row[0])
    document = dict(stored) if stored is not None else {}
    missing = [name for name in defaults if name not in document]
    if not missing:
        return
    for name in missing:
        document[name] = defaults[name]
    connection.execute(
        sa.text("UPDATE app_settings SET value = :value WHERE key = :key"),
        {"key": key, "value": json.dumps(document)},
    )


def _strip_setting_keys(key: str, names: Sequence[str]) -> None:
    """Remove backfilled keys from one settings document, keeping every other owner edit."""
    connection = op.get_bind()
    row = connection.execute(
        sa.text("SELECT value FROM app_settings WHERE key = :key"), {"key": key}
    ).first()
    if row is None:
        return
    stored = _stored_document(row[0])
    if stored is None:
        return
    dropped = set(names)
    if not any(name in stored for name in dropped):
        return
    document = {name: value for name, value in stored.items() if name not in dropped}
    connection.execute(
        sa.text("UPDATE app_settings SET value = :value WHERE key = :key"),
        {"key": key, "value": json.dumps(document)},
    )


def _vat_check(column: str) -> str:
    """The CHECK body for a VAT-treatment column: the two values or ``NULL`` (inherit)."""
    return f"{column} IS NULL OR {column} IN ({_in_clause(VAT_TREATMENT_VALUES)})"


def _add_vat_column(table: str, column: str, constraint: str) -> None:
    """Add a nullable VAT-treatment column with its CHECK through a table rebuild."""
    with op.batch_alter_table(table) as batch_op:
        batch_op.add_column(sa.Column(column, sa.String(length=32), nullable=True))
        batch_op.create_check_constraint(constraint, _vat_check(column))


def _drop_vat_column(table: str, column: str, constraint: str) -> None:
    with op.batch_alter_table(table) as batch_op:
        batch_op.drop_constraint(constraint, type_="check")
        batch_op.drop_column(column)


def upgrade() -> None:
    """Add the VAT treatment columns, the invoice snapshots and backfill the settings keys."""
    _add_vat_column("products", "vat_treatment", "ck_products_vat_treatment")
    _add_vat_column(
        "vinted_order_items", "vat_treatment_override", "ck_vinted_order_items_vat_treatment"
    )

    # SQLite cannot alter a FK in place, so the invoice columns go through a table rebuild;
    # the index creation stays outside the batch.
    with op.batch_alter_table("vinted_invoices") as batch_op:
        batch_op.add_column(sa.Column("tax_point_date", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("related_invoice_id", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("lines", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("vat_breakdown", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("notes", sa.Text(), nullable=True))
        batch_op.create_foreign_key(
            RELATED_INVOICE_FK,
            "vinted_invoices",
            ["related_invoice_id"],
            ["id"],
            ondelete="SET NULL",
        )
    op.create_index(
        "uq_vinted_invoices_order_doc",
        "vinted_invoices",
        ["order_id", "doc_type"],
        unique=True,
    )
    op.create_index("ix_vinted_invoices_related", "vinted_invoices", ["related_invoice_id"])

    op.add_column(
        "vinted_sync_runs",
        sa.Column("invoices_issued", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column(
        "vinted_sync_runs",
        sa.Column("credit_notes_issued", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )

    _merge_setting(SELLER_IDENTITY_KEY, SELLER_IDENTITY_DEFAULTS, SELLER_IDENTITY_DESCRIPTION)
    _merge_setting(VINTED_INVOICING_KEY, VINTED_INVOICING_DEFAULTS, VINTED_INVOICING_DESCRIPTION)


def downgrade() -> None:
    """Drop the 0019 columns, indexes and backfilled setting keys (guarded)."""
    connection = op.get_bind()
    documents = int(
        connection.execute(sa.text("SELECT COUNT(*) FROM vinted_invoices")).scalar_one()
    )
    if documents:
        raise RuntimeError(
            "Cannot downgrade 0019: vinted_invoices still holds "
            f"{documents} document(s); delete them first — the 0019 line and VAT breakdown "
            "snapshots cannot be reconstructed from the 0018 header columns."
        )

    _strip_setting_keys(SELLER_IDENTITY_KEY, SELLER_IDENTITY_ADDED_KEYS)
    _strip_setting_keys(VINTED_INVOICING_KEY, VINTED_INVOICING_ADDED_KEYS)

    with op.batch_alter_table("vinted_sync_runs") as batch_op:
        batch_op.drop_column("credit_notes_issued")
        batch_op.drop_column("invoices_issued")

    op.drop_index("ix_vinted_invoices_related", table_name="vinted_invoices")
    op.drop_index("uq_vinted_invoices_order_doc", table_name="vinted_invoices")
    with op.batch_alter_table("vinted_invoices") as batch_op:
        batch_op.drop_column("notes")
        batch_op.drop_column("vat_breakdown")
        batch_op.drop_column("lines")
        batch_op.drop_constraint(RELATED_INVOICE_FK, type_="foreignkey")
        batch_op.drop_column("related_invoice_id")
        batch_op.drop_column("tax_point_date")

    _drop_vat_column(
        "vinted_order_items", "vat_treatment_override", "ck_vinted_order_items_vat_treatment"
    )
    _drop_vat_column("products", "vat_treatment", "ck_products_vat_treatment")

