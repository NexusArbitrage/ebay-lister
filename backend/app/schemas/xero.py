"""Xero schemas — status, the LMB40-LMB49 mapping, preview/stage/push and the COA check.

Money is integer pence (``total_cents`` / ``amount_cents``), signed: a negative line is a
refund or a fee charge on an invoice, a positive one a sale or a fee credit. ``payload`` is the
exact JSON body sent to (or staged for) Xero, so the UI can show precisely what will be posted.
"""

from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import UtcDatetime

XeroKind = Literal["payout", "cogs"]
XeroDocType = Literal["ACCREC", "ACCPAY", "MANUAL_JOURNAL"]
XeroDocStatus = Literal["PLANNED", "STAGED", "PUSHED", "FAILED"]


class XeroMappingAccount(BaseModel):
    """One mapped account: its code, human name and the line tax type to send."""

    model_config = ConfigDict(extra="allow")

    code: str
    name: str
    tax_type: str


class XeroMapping(BaseModel):
    """``accounting.xero_mapping`` — the seeded LMB40-LMB49 document plus the opt-in fields."""

    model_config = ConfigDict(extra="allow")

    accounts: dict[str, XeroMappingAccount]
    export_tax_type: str = "ZERORATEDOUTPUT"
    zero_rated_orders: list[str] = Field(default_factory=list)
    verified: bool = False
    cogs_expense_account: str = ""
    inventory_asset_account: str = ""


class XeroStatusResponse(BaseModel):
    """``GET /xero/status`` — configuration, connection and mapping (0 Xero calls)."""

    configured: bool
    push_enabled: bool
    push_ready: bool
    push_status: str
    connected: bool
    tenant_id: str | None = None
    tenant_name: str | None = None
    connected_at: UtcDatetime | None = None
    token_expires_at: UtcDatetime | None = None
    last_refreshed_at: UtcDatetime | None = None
    last_error: str | None = None
    scopes: list[str] = Field(default_factory=list)
    mapping_verified: bool = False
    mapping: XeroMapping


class XeroAuthorizeResponse(BaseModel):
    """``GET /xero/authorize`` — the login URL to open in a browser tab."""

    authorize_url: str
    state: str


class XeroUnlinkResponse(BaseModel):
    """``DELETE /xero/connection`` — how many connection rows were forgotten."""

    removed: int


class XeroLineRead(BaseModel):
    """One invoice/bill/journal line, flattened from the payload for display."""

    description: str
    account_code: str
    tax_type: str
    amount_cents: int


class XeroDocumentRead(BaseModel):
    """One planned or persisted Xero document (invoice, bill or manual journal)."""

    doc_type: XeroDocType
    part: str
    status: XeroDocStatus
    date: dt.date | None = None
    reference: str | None = None
    total_cents: int
    currency: str
    payload: dict[str, Any] = Field(default_factory=dict)
    lines: list[XeroLineRead] = Field(default_factory=list)
    #: What the payload tells Xero: ``AUTHORISED`` / ``DRAFT`` (invoices) or ``POSTED``.
    xero_status: str = ""
    xero_document_id: str | None = None
    xero_number: str | None = None
    idempotency_key: str | None = None
    error: str | None = None
    attempt_count: int = 0
    pushed_at: UtcDatetime | None = None
    attachment_name: str | None = None
    attachment_uploaded_at: UtcDatetime | None = None
    stored: bool = False


class XeroKindRequest(BaseModel):
    """Body for preview/stage/push — ``payout`` (default) or the opt-in ``cogs`` journal."""

    model_config = ConfigDict(extra="forbid")

    kind: XeroKind = "payout"


class XeroPreviewResponse(BaseModel):
    """``POST /finances/payouts/{id}/xero/preview`` — the 0-call plan."""

    payout_id: str
    kind: XeroKind
    documents: list[XeroDocumentRead] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    blocked: list[str] = Field(default_factory=list)
    payout_amount_cents: int
    currency: str
    reconciled: bool


class XeroPushResponse(BaseModel):
    """``stage`` / ``push`` / ``attach-csv`` — what happened and what it cost."""

    payout_id: str
    kind: XeroKind
    documents: list[XeroDocumentRead] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    xero_calls: int = 0
    pushed: int = 0


class XeroPayoutStateRead(BaseModel):
    """The ``xero`` block on ``GET /finances/payouts/{id}`` (0 Xero calls)."""

    configured: bool
    push_enabled: bool
    push_ready: bool
    push_status: str
    connected: bool
    tenant_name: str | None = None
    mapping_verified: bool
    cogs_configured: bool
    documents: list[XeroDocumentRead] = Field(default_factory=list)


class XeroSlotCheckRead(BaseModel):
    """One mapping slot checked against the chart of accounts Xero returned."""

    slot: str
    code: str
    expected_name: str
    tax_type: str
    found: bool
    account_name: str | None = None
    account_type: str | None = None
    account_status: str | None = None


class XeroAccountRead(BaseModel):
    """One chart-of-accounts row (``GET /Accounts``)."""

    code: str
    name: str
    type: str
    status: str
    tax_type: str


class XeroTaxRateRead(BaseModel):
    """One ``GET /TaxRates`` row with its components."""

    name: str
    tax_type: str
    status: str
    components: list[dict[str, Any]] = Field(default_factory=list)


class XeroAccountsResponse(BaseModel):
    """``GET /xero/accounts`` — the manual verify/load button (2 Xero calls)."""

    accounts: list[XeroAccountRead] = Field(default_factory=list)
    tax_rates: list[XeroTaxRateRead] = Field(default_factory=list)
    slots: list[XeroSlotCheckRead] = Field(default_factory=list)
    missing: list[str] = Field(default_factory=list)
    xero_calls: int = 0


__all__ = [
    "XeroAccountRead",
    "XeroAccountsResponse",
    "XeroAuthorizeResponse",
    "XeroDocStatus",
    "XeroDocType",
    "XeroDocumentRead",
    "XeroKind",
    "XeroKindRequest",
    "XeroLineRead",
    "XeroMapping",
    "XeroMappingAccount",
    "XeroPayoutStateRead",
    "XeroPreviewResponse",
    "XeroPushResponse",
    "XeroSlotCheckRead",
    "XeroStatusResponse",
    "XeroTaxRateRead",
    "XeroUnlinkResponse",
]
