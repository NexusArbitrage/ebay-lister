"""Direct Xero integration state: the OAuth connection and the pushed document ledger.

Two tables, both local-only until the owner presses a button:

* :class:`XeroConnection` — the one Xero organisation this install is linked to: tenant id
  and name, the rotating OAuth access/refresh tokens and when the access token expires.
  Tokens are only ever written by the OAuth callback and the lock-guarded refresh in
  :mod:`app.services.xero.auth`.
* :class:`XeroDocument` — one row per Xero document planned/pushed for a payout. The unique
  key ``(payout_id, doc_type, part)`` is the local duplicate guard: ``part`` is ``single``
  (one invoice/bill for the payout), ``rollover_prev`` / ``payout`` (the LinkMyBooks-style
  split-month pair, dated last day of Month 1 and ``payout_date``) or ``single`` again for
  a COGS manual journal (``doc_type = MANUAL_JOURNAL``). ``payload`` keeps the exact request
  body that was sent (or will be), ``payload_hash`` + ``idempotency_key`` make a retry safe,
  and ``xero_document_id``/``xero_number`` record what Xero assigned.

Enum-like columns are plain ``String`` on purpose (the same rule the finance mirror follows):
Xero adds statuses and document types over time and an unknown value must not abort an
insert with a CHECK violation.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, utcnow


class XeroConnection(Base):
    """The linked Xero organisation and its OAuth tokens (one row per tenant)."""

    __tablename__ = "xero_connections"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: Xero's ``tenantId`` from ``GET /connections`` — the ``Xero-tenant-id`` header value.
    tenant_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    tenant_name: Mapped[str | None] = mapped_column(sa.String(255))
    tenant_type: Mapped[str | None] = mapped_column(sa.String(32))
    #: Rotating OAuth tokens. The refresh token is replaced on every refresh.
    access_token: Mapped[str] = mapped_column(sa.Text, nullable=False)
    refresh_token: Mapped[str] = mapped_column(sa.Text, nullable=False)
    token_expires_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False)
    #: Space-separated scopes Xero granted at the last token exchange.
    scopes: Mapped[str | None] = mapped_column(sa.Text)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    connected_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        sa.UniqueConstraint("tenant_id", name="uq_xero_connections_tenant_id"),
        sa.Index("ix_xero_connections_connected_at", "connected_at"),
    )


class XeroDocument(Base):
    """One Xero invoice / bill / manual journal planned or pushed for a payout."""

    __tablename__ = "xero_documents"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    #: The eBay payout id (``ebay_payouts.payout_id``) this document explains.
    payout_id: Mapped[str] = mapped_column(sa.String(64), nullable=False)
    #: ``ACCREC`` (positive payout invoice), ``ACCPAY`` (negative payout bill) or
    #: ``MANUAL_JOURNAL`` (the opt-in COGS journal).
    doc_type: Mapped[str] = mapped_column(sa.String(16), nullable=False)
    #: ``single`` | ``rollover_prev`` (last day of Month 1) | ``payout`` (the bank deposit).
    part: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="single", server_default="single"
    )
    #: ``STAGED`` (payload saved locally) | ``PUSHED`` (Xero accepted it) | ``FAILED``.
    status: Mapped[str] = mapped_column(
        sa.String(16), nullable=False, default="STAGED", server_default="STAGED"
    )
    #: Xero's ``InvoiceID`` (or ``ManualJournalID``) once pushed.
    xero_document_id: Mapped[str | None] = mapped_column(sa.String(64))
    #: Xero's ``InvoiceNumber`` (``INV-xxxx``) / manual journal ``Number``.
    xero_number: Mapped[str | None] = mapped_column(sa.String(64))
    #: The ``Reference`` sent to Xero: ``(£97.55) eBay-7901262943``.
    reference: Mapped[str | None] = mapped_column(sa.String(255))
    #: The document total in signed pence: the payout amount, ``0`` for a rollover carrier,
    #: or the COGS amount for a manual journal.
    amount_cents: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    currency: Mapped[str] = mapped_column(
        sa.String(8), nullable=False, default="GBP", server_default="GBP"
    )
    document_date: Mapped[date | None] = mapped_column(sa.Date)
    #: The exact JSON body sent to (or staged for) Xero.
    payload: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    #: SHA-256 of the canonical payload — the document's content fingerprint.
    payload_hash: Mapped[str | None] = mapped_column(sa.String(64))
    #: Deterministic UUID sent as ``Idempotency-Key`` so a retry cannot double-post.
    idempotency_key: Mapped[str | None] = mapped_column(sa.String(64))
    attempt_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    error: Mapped[str | None] = mapped_column(sa.Text)
    pushed_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    #: The reconciled CSV attachment (invoice/bill only): file name and upload time.
    attachment_name: Mapped[str | None] = mapped_column(sa.String(255))
    attachment_uploaded_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )

    __table_args__ = (
        sa.UniqueConstraint(
            "payout_id", "doc_type", "part", name="uq_xero_documents_payout_doc_part"
        ),
        sa.Index("ix_xero_documents_payout", "payout_id"),
        sa.Index("ix_xero_documents_status", "status"),
        sa.Index("ix_xero_documents_doc_type", "doc_type"),
    )


__all__ = ["XeroConnection", "XeroDocument"]
