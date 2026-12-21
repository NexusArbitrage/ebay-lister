"""Xero service — preview/stage locally, push on one click, never automatically.

The contract mirrors the Finances module: **reading and planning cost 0 Xero calls.**

* ``preview`` / ``stage`` — pure planning (:mod:`app.services.xero.payload`) and a local
  ``xero_documents`` row. No network I/O;
* ``push`` — the only write path. Gates first (``XERO_PUSH_ENABLED``, a connected tenant, a
  verified mapping, a reconciled payout and a pushable plan), then — and only then — spends
  Xero calls: one remote duplicate check (``GET /Invoices?SearchTerm={payout_id}`` — one
  call covers both ``ACCREC`` invoices and ``ACCPAY`` bills, narrowed locally by ``Type``), the
  contact lookup/create, ``POST /Invoices`` with a deterministic ``Idempotency-Key`` and the
  reconciled CSV attachment. Nothing runs on a timer and nothing calls ``GET /Journals``;
* ``attach_csv`` — retries just the attachment for an invoice Xero already holds;
* the opt-in COGS path (``kind="cogs"``) stages/pushes a ``POST /ManualJournals`` body
  (``Dr cogs_expense_account`` / ``Cr inventory_asset_account``). Never automatic.

**Duplicate protection** is two-sided. Locally the unique key ``(payout_id, doc_type, part)``
plus ``status = PUSHED`` refuses a second stage/push (409 ``XERO_DOCUMENT_ALREADY_PUSHED``).
Remotely, every live invoice/bill whose reference or number carries ``eBay-{payout_id}`` —
ours (``(£97.55) eBay-7901262943``) or LinkMyBooks' (``LMB-eBay-7901262943-1``) — blocks the
push with 409 ``XERO_REMOTE_DUPLICATE``; ``VOIDED``/``DELETED`` documents are ignored.

**Split-month retries**: when ``rollover_prev`` is already ``PUSHED`` and the ``payout``
document failed, ``push`` leaves the pushed row untouched and sends only the remaining part.
An invoice that exists but whose attachment failed stays ``FAILED`` with ``xero_document_id``
set, so the retry re-uploads the CSV without posting a second invoice.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.xero import XeroConnection, XeroDocument
from app.services import finances_service, settings_service
from app.services.xero import payload as xero_payload
from app.services.xero.auth import XeroAuthManager, consume_state, issue_state
from app.services.xero.client import CSV_CONTENT_TYPE, XeroClient
from app.services.xero.errors import (
    XeroApiError,
    XeroAuthError,
    XeroError,
    XeroMappingNotVerifiedError,
    XeroNotConfiguredError,
    XeroNotConnectedError,
    XeroPushDisabledError,
)
from app.services.xero.payload import (
    DOC_TYPE_ACCPAY,
    DOC_TYPE_ACCREC,
    XERO_ACCOUNT_SLOTS,
    PayoutPlan,
    PlannedDocument,
    build_cogs_plan,
    build_payout_plan,
    default_xero_mapping,
    normalise_xero_mapping,
)

logger = get_logger("xero")

KIND_PAYOUT: Final = "payout"
KIND_COGS: Final = "cogs"
KINDS: Final[tuple[str, ...]] = (KIND_PAYOUT, KIND_COGS)

DOC_STATUS_STAGED: Final = "STAGED"
DOC_STATUS_PUSHED: Final = "PUSHED"
DOC_STATUS_FAILED: Final = "FAILED"

#: Remote invoice statuses that must never block a re-push.
IGNORED_REMOTE_STATUSES: Final[frozenset[str]] = frozenset({"VOIDED", "DELETED"})

#: The invoice/bill doc types (both get the reconciled CSV attachment).
INVOICE_DOC_TYPES: Final[tuple[str, ...]] = (DOC_TYPE_ACCREC, DOC_TYPE_ACCPAY)


@dataclass(frozen=True, slots=True)
class XeroStatus:
    """Everything the Settings page and the payout drawer need to render the Xero state."""

    configured: bool
    push_enabled: bool
    push_ready: bool
    push_status: str
    connected: bool
    tenant_id: str | None = None
    tenant_name: str | None = None
    connected_at: datetime | None = None
    token_expires_at: datetime | None = None
    last_refreshed_at: datetime | None = None
    last_error: str | None = None
    scopes: tuple[str, ...] = ()
    mapping_verified: bool = False
    mapping: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class DocumentView:
    """One planned or persisted Xero document, as the API reports it."""

    doc_type: str
    part: str
    #: Our lifecycle status: ``PLANNED`` (preview only), ``STAGED``, ``PUSHED`` or ``FAILED``.
    status: str
    date: date | None
    reference: str | None
    total_cents: int
    currency: str
    payload: dict[str, Any]
    lines: tuple[dict[str, Any], ...]
    #: The Xero document status in the payload: ``AUTHORISED`` / ``DRAFT`` / ``POSTED``.
    xero_status: str = ""
    xero_document_id: str | None = None
    xero_number: str | None = None
    idempotency_key: str | None = None
    error: str | None = None
    attempt_count: int = 0
    pushed_at: datetime | None = None
    attachment_name: str | None = None
    attachment_uploaded_at: datetime | None = None
    stored: bool = False


@dataclass(frozen=True, slots=True)
class Preview:
    """The 0-call plan for one payout: documents, warnings and blocking reasons."""

    payout_id: str
    kind: str
    documents: tuple[DocumentView, ...]
    warnings: tuple[str, ...]
    blocked: tuple[str, ...]
    payout_amount_cents: int
    currency: str
    reconciled: bool


@dataclass(frozen=True, slots=True)
class PushResult:
    """What stage/push/attach did, plus the number of Xero API requests it spent."""

    payout_id: str
    kind: str
    documents: tuple[DocumentView, ...]
    warnings: tuple[str, ...] = ()
    xero_calls: int = 0
    pushed: int = 0


@dataclass(frozen=True, slots=True)
class PayoutXeroState:
    """The ``xero`` block embedded in ``GET /finances/payouts/{id}`` (0 calls)."""

    configured: bool
    push_enabled: bool
    push_ready: bool
    push_status: str
    connected: bool
    tenant_name: str | None
    mapping_verified: bool
    cogs_configured: bool
    documents: tuple[DocumentView, ...]


@dataclass(frozen=True, slots=True)
class SlotCheck:
    """One ``LMB40``-``LMB49`` mapping slot checked against the loaded chart of accounts."""

    slot: str
    code: str
    expected_name: str
    tax_type: str
    found: bool
    account_name: str | None = None
    account_type: str | None = None
    account_status: str | None = None


@dataclass(frozen=True, slots=True)
class AccountsCheck:
    """The manual verify/load answer: the COA, the tax rates and the slot checks."""

    accounts: tuple[dict[str, Any], ...]
    tax_rates: tuple[dict[str, Any], ...]
    slots: tuple[SlotCheck, ...]
    missing: tuple[str, ...]
    xero_calls: int = 0


# --------------------------------------------------------------------------- #
# Mapping + views
# --------------------------------------------------------------------------- #
def xero_mapping(db: Session) -> dict[str, Any]:
    """The effective ``accounting.xero_mapping`` document (0 Xero calls)."""
    raw = settings_service.get_value(db, xero_payload.XERO_MAPPING_KEY, None)
    if raw is None:
        return default_xero_mapping()
    return normalise_xero_mapping(raw)


def _lines_from_payload(payload: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Flatten ``LineItems`` (invoices/bills) or ``JournalLines`` (journals) for the API."""
    rows: list[dict[str, Any]] = []
    for item in payload.get("LineItems") or []:
        if not isinstance(item, Mapping):
            continue
        try:
            quantity = float(item.get("Quantity") or 1)
            unit = float(item.get("UnitAmount") or 0)
            cents = int(round(unit * quantity * 100))
        except (TypeError, ValueError):
            cents = 0
        rows.append(
            {
                "description": str(item.get("Description") or ""),
                "account_code": str(item.get("AccountCode") or ""),
                "tax_type": str(item.get("TaxType") or ""),
                "amount_cents": cents,
            }
        )
    for item in payload.get("JournalLines") or []:
        if not isinstance(item, Mapping):
            continue
        try:
            cents = int(round(float(item.get("LineAmount") or 0) * 100))
        except (TypeError, ValueError):
            cents = 0
        rows.append(
            {
                "description": str(item.get("Description") or ""),
                "account_code": str(item.get("AccountCode") or ""),
                "tax_type": "NONE",
                "amount_cents": cents,
            }
        )
    return tuple(rows)


def _document_view(row: XeroDocument) -> DocumentView:
    payload = row.payload if isinstance(row.payload, dict) else {}
    return DocumentView(
        doc_type=row.doc_type,
        part=row.part,
        status=row.status,
        date=row.document_date,
        reference=row.reference,
        total_cents=int(row.amount_cents or 0),
        currency=row.currency or "GBP",
        payload=payload,
        lines=_lines_from_payload(payload),
        xero_status=str(payload.get("Status") or ""),
        xero_document_id=row.xero_document_id,
        xero_number=row.xero_number,
        idempotency_key=row.idempotency_key,
        error=row.error,
        attempt_count=int(row.attempt_count or 0),
        pushed_at=row.pushed_at,
        attachment_name=row.attachment_name,
        attachment_uploaded_at=row.attachment_uploaded_at,
        stored=True,
    )


def _planned_view(document: PlannedDocument, *, stored: bool = False) -> DocumentView:
    return DocumentView(
        doc_type=document.doc_type,
        part=document.part,
        status="PLANNED",
        date=document.date,
        reference=document.reference,
        total_cents=document.total_cents,
        currency=document.currency,
        payload=document.payload,
        lines=_lines_from_payload(document.payload),
        xero_status=document.status,
        idempotency_key=document.idempotency_key,
        stored=stored,
    )


# --------------------------------------------------------------------------- #
# Status / OAuth
# --------------------------------------------------------------------------- #
def status(db: Session, settings: Settings) -> XeroStatus:
    """The Xero configuration + connection snapshot (0 Xero calls)."""
    mapping = xero_mapping(db)
    connection = XeroAuthManager.connection(db)
    if connection is not None:
        scopes = tuple((connection.scopes or "").split())
    else:
        scopes = tuple(settings.xero_scope_list)
    return XeroStatus(
        configured=settings.xero_configured,
        push_enabled=bool(settings.xero_push_enabled),
        push_ready=settings.xero_push_ready,
        push_status=settings.xero_push_status,
        connected=connection is not None,
        tenant_id=connection.tenant_id if connection is not None else None,
        tenant_name=connection.tenant_name if connection is not None else None,
        connected_at=connection.connected_at if connection is not None else None,
        token_expires_at=connection.token_expires_at if connection is not None else None,
        last_refreshed_at=connection.last_refreshed_at if connection is not None else None,
        last_error=connection.last_error if connection is not None else None,
        scopes=scopes,
        mapping_verified=bool(mapping["verified"]),
        mapping=mapping,
    )


def authorize(settings: Settings) -> tuple[str, str]:
    """``(authorize_url, state)`` for the Connect button (0 Xero calls)."""
    manager = XeroAuthManager(settings)
    state = issue_state()
    return manager.authorize_url(state), state


def handle_callback(
    db: Session, settings: Settings, client: XeroClient, *, code: str, state: str | None
) -> XeroConnection:
    """Finish the OAuth redirect: check ``state``, exchange the code, store the tenant."""
    if not consume_state(state):
        raise ValidationAppError(
            "The Xero OAuth state is missing, expired or does not match. Press Connect again.",
            code="XERO_STATE_INVALID",
        )
    if not (code or "").strip():
        raise ValidationAppError(
            "Xero did not return an authorization code.", code="XERO_CODE_MISSING"
        )
    token = client.auth.exchange_code(code.strip())
    tenants = client.auth.fetch_tenants(token.access_token)
    if not tenants:
        raise XeroAuthError(
            "Xero returned no organisations for this login. Connect an organisation in Xero "
            "first, then press Connect again."
        )
    connection = client.auth.save_connection(db, token, tenants[0])
    db.flush()
    return connection


def unlink(db: Session) -> int:
    """Forget the linked organisation (local only; 0 Xero calls)."""
    count = XeroAuthManager.unlink(db)
    db.flush()
    return count


def payout_xero_state(db: Session, payout_id: str, settings: Settings) -> PayoutXeroState:
    """The per-payout Xero block for ``GET /finances/payouts/{id}`` (0 Xero calls)."""
    mapping = xero_mapping(db)
    connection = XeroAuthManager.connection(db)
    rows = list(
        db.scalars(
            select(XeroDocument)
            .where(XeroDocument.payout_id == payout_id)
            .order_by(XeroDocument.doc_type.asc(), XeroDocument.id.asc())
        )
    )
    return PayoutXeroState(
        configured=settings.xero_configured,
        push_enabled=bool(settings.xero_push_enabled),
        push_ready=settings.xero_push_ready,
        push_status=settings.xero_push_status,
        connected=connection is not None,
        tenant_name=connection.tenant_name if connection is not None else None,
        mapping_verified=bool(mapping["verified"]),
        cogs_configured=bool(
            mapping["cogs_expense_account"] and mapping["inventory_asset_account"]
        ),
        documents=tuple(_document_view(row) for row in rows),
    )


# --------------------------------------------------------------------------- #
# Planning (0 Xero calls)
# --------------------------------------------------------------------------- #
def _require_kind(kind: str | None) -> str:
    token = (kind or KIND_PAYOUT).strip().lower()
    if token not in KINDS:
        raise ValidationAppError(
            f"Unknown Xero document kind {kind!r}.",
            code="XERO_KIND_INVALID",
            details={"kind": kind, "allowed": list(KINDS)},
        )
    return token


def _require_configured(settings: Settings) -> None:
    if not settings.xero_configured:
        raise XeroNotConfiguredError()


def _require_push_ready(db: Session, settings: Settings) -> None:
    """Every gate a write to Xero needs: config, master switch, connection, verified mapping."""
    _require_configured(settings)
    if not settings.xero_push_enabled:
        raise XeroPushDisabledError()
    if XeroAuthManager.connection(db) is None:
        raise XeroNotConnectedError()
    if not xero_mapping(db)["verified"]:
        raise XeroMappingNotVerifiedError()


def _plan_for(
    db: Session, payout_id: str, settings: Settings, kind: str
) -> tuple[finances_service.PayoutDetail, PayoutPlan]:
    """Load the local payout (404 when unknown) and build its Xero plan — 0 Xero calls."""
    detail = finances_service.payout_detail(db, payout_id)
    payout = detail.view.payout
    breakdown = detail.view.breakdown
    mapping = xero_mapping(db)
    if kind == KIND_COGS:
        plan = build_cogs_plan(
            payout_id=payout.payout_id,
            payout_date=payout.payout_date,
            currency=payout.currency,
            matched_cogs_cents=breakdown.matched_cogs_cents,
            profit_cogs_complete=breakdown.profit_cogs_complete,
            missing_cogs_orders=breakdown.missing_cogs_orders,
            mapping=mapping,
            push_status=settings.xero_push_status,
        )
    else:
        plan = build_payout_plan(
            payout_id=payout.payout_id,
            payout_date=payout.payout_date,
            amount_cents=payout.amount_cents,
            currency=payout.currency,
            transactions=detail.transactions,
            mapping=mapping,
            push_status=settings.xero_push_status,
            reconciled=breakdown.reconciled,
            difference_cents=breakdown.difference_cents,
        )
    return detail, plan


def _blocked_error(payout_id: str, plan: PayoutPlan) -> ConflictError:
    code = plan.blocked[0] if plan.blocked else "XERO_BLOCKED"
    message = (
        plan.warnings[0]
        if plan.warnings
        else f"Payout {payout_id} cannot be staged or pushed to Xero."
    )
    return ConflictError(
        message,
        code=code,
        details={
            "payout_id": payout_id,
            "blocked": list(plan.blocked),
            "warnings": list(plan.warnings),
        },
    )


def preview(
    db: Session, payout_id: str, settings: Settings, *, kind: str = KIND_PAYOUT
) -> Preview:
    """The exact documents a push would send — pure planning, 0 Xero calls."""
    token = _require_kind(kind)
    detail, plan = _plan_for(db, payout_id, settings, token)
    breakdown = detail.view.breakdown
    return Preview(
        payout_id=detail.view.payout.payout_id,
        kind=token,
        documents=tuple(_planned_view(doc) for doc in plan.documents),
        warnings=plan.warnings,
        blocked=plan.blocked,
        payout_amount_cents=breakdown.payout_amount_cents,
        currency=breakdown.currency,
        reconciled=breakdown.reconciled,
    )


def _sync_documents(
    db: Session, payout_id: str, plan: PayoutPlan, *, allow_pushed: bool
) -> list[tuple[PlannedDocument, XeroDocument]]:
    """Upsert the planned documents into ``xero_documents`` (local only)."""
    existing = {
        (row.doc_type, row.part): row
        for row in db.scalars(select(XeroDocument).where(XeroDocument.payout_id == payout_id))
    }
    planned_keys = {(doc.doc_type, doc.part) for doc in plan.documents}
    for key, existing_row in existing.items():
        # A stale STAGED row (e.g. a single invoice replaced by the split-month pair) is dropped.
        if key not in planned_keys and existing_row.status == DOC_STATUS_STAGED:
            db.delete(existing_row)
    pairs: list[tuple[PlannedDocument, XeroDocument]] = []
    for doc in plan.documents:
        found = existing.get((doc.doc_type, doc.part))
        if found is not None and found.status == DOC_STATUS_PUSHED:
            if not allow_pushed:
                raise ConflictError(
                    f"Payout {payout_id} was already pushed to Xero ({found.doc_type} "
                    f"{found.part}, {found.xero_number or found.xero_document_id or 'no id'}).",
                    code="XERO_DOCUMENT_ALREADY_PUSHED",
                    details={
                        "payout_id": payout_id,
                        "doc_type": found.doc_type,
                        "part": found.part,
                        "xero_document_id": found.xero_document_id,
                        "xero_number": found.xero_number,
                        "pushed_at": found.pushed_at.isoformat() if found.pushed_at else None,
                    },
                )
            pairs.append((doc, found))
            continue
        row = found
        if row is None:
            row = XeroDocument(payout_id=payout_id, doc_type=doc.doc_type, part=doc.part)
            db.add(row)
        row.reference = doc.reference
        row.amount_cents = doc.total_cents
        row.currency = doc.currency
        row.document_date = doc.date
        row.payload = doc.payload
        row.payload_hash = doc.content_hash
        row.idempotency_key = doc.idempotency_key
        row.updated_at = utcnow()
        if not row.xero_document_id:
            # A fresh stage: back to STAGED with any previous error cleared.
            row.status = DOC_STATUS_STAGED
            row.error = None
            row.pushed_at = None
        pairs.append((doc, row))
    db.flush()
    return pairs


def stage(
    db: Session, payout_id: str, settings: Settings, *, kind: str = KIND_PAYOUT
) -> PushResult:
    """Persist the planned payload(s) locally — 0 Xero calls."""
    token = _require_kind(kind)
    _require_configured(settings)
    _detail, plan = _plan_for(db, payout_id, settings, token)
    if plan.blocked:
        raise _blocked_error(payout_id, plan)
    pairs = _sync_documents(db, payout_id, plan, allow_pushed=False)
    db.flush()
    return PushResult(
        payout_id=payout_id,
        kind=token,
        documents=tuple(_document_view(row) for _doc, row in pairs),
        warnings=plan.warnings,
        xero_calls=0,
        pushed=0,
    )


# --------------------------------------------------------------------------- #
# Push (the only write path)
# --------------------------------------------------------------------------- #
def _remote_duplicates(
    invoices: Sequence[Mapping[str, Any]], payout_id: str
) -> list[dict[str, Any]]:
    """Live Xero invoices/bills already carrying ``eBay-{payout_id}`` in ref or number.

    Matches our own identifier (``(£97.55) eBay-7901262943`` / ``(-£10.00) eBay-NEG-1``) and
    LinkMyBooks' (``LMB-eBay-7901262943-1``) on **either** field, because ``Reference`` only
    applies to an ``ACCREC`` invoice while an ``ACCPAY`` bill carries the identifier in
    ``InvoiceNumber`` (Xero's bill Reference field *is* ``InvoiceNumber``).
    ``VOIDED``/``DELETED`` documents are ignored so a voided invoice never blocks a re-push.
    """
    pattern = re.compile(rf"eBay-{re.escape(payout_id)}(?!\d)")
    found: list[dict[str, Any]] = []
    for invoice in invoices:
        status = str(invoice.get("Status") or "").strip().upper()
        if status in IGNORED_REMOTE_STATUSES:
            continue
        reference = str(invoice.get("Reference") or "")
        number = str(invoice.get("InvoiceNumber") or "")
        if not pattern.search(reference) and not pattern.search(number):
            continue
        found.append(
            {
                "invoice_id": invoice.get("InvoiceID"),
                "invoice_number": invoice.get("InvoiceNumber"),
                "reference": invoice.get("Reference"),
                "status": invoice.get("Status"),
                "type": invoice.get("Type"),
            }
        )
    return found


def _commit_for_xero(db: Session) -> None:
    """Commit pending writes before an outbound ``client.*`` call.

    SQLite has a single writer: a ``client.*`` call may refresh the Xero token in its own
    ``session_scope()`` (an UPDATE of ``xero_connections``), which fails with
    "database is locked" while this session still holds an uncommitted write transaction.
    A commit with nothing pending is a no-op.
    """
    db.commit()


def _upload_csv(db: Session, payout_id: str, row: XeroDocument, client: XeroClient) -> None:
    """Attach the reconciled CSV to an invoice/bill Xero already holds (1 Xero call)."""
    if row.attachment_uploaded_at is not None or not row.xero_document_id:
        return
    csv_text = finances_service.export_csv(db, payout_id)
    filename = xero_payload.attachment_filename(payout_id)
    _commit_for_xero(db)
    client.upload_attachment(
        row.xero_document_id,
        filename,
        csv_text.encode("utf-8"),
        content_type=CSV_CONTENT_TYPE,
    )
    row.attachment_name = filename
    row.attachment_uploaded_at = utcnow()
    row.updated_at = utcnow()
    db.flush()


def _record_failure(
    db: Session, row: XeroDocument, exc: XeroError, *, attachment: bool
) -> None:
    row.status = DOC_STATUS_FAILED
    if attachment and row.xero_document_id:
        row.error = (
            f"{row.doc_type} {row.xero_number or row.xero_document_id} was created in Xero but "
            f"the CSV attachment failed: {exc.message}"
        )
    else:
        row.error = exc.message
    row.updated_at = utcnow()
    # The route's session never commits on an exception, so persist the attempt here.
    db.commit()


def push(
    db: Session,
    payout_id: str,
    settings: Settings,
    client: XeroClient,
    *,
    kind: str = KIND_PAYOUT,
) -> PushResult:
    """Push the payout's staged documents to Xero (the only write path)."""
    token = _require_kind(kind)
    _require_push_ready(db, settings)
    _detail, plan = _plan_for(db, payout_id, settings, token)
    if plan.blocked:
        raise _blocked_error(payout_id, plan)
    pairs = _sync_documents(db, payout_id, plan, allow_pushed=True)
    # Persist the staged rows and release SQLite's write lock before the remote duplicate check.
    _commit_for_xero(db)
    pending = [(doc, row) for doc, row in pairs if row.status != DOC_STATUS_PUSHED]
    calls_before = len(client.requests)
    warnings = list(plan.warnings)
    if not pending:
        db.flush()
        warnings.append("Every Xero document for this payout is already pushed.")
        return PushResult(
            payout_id=payout_id,
            kind=token,
            documents=tuple(_document_view(row) for _doc, row in pairs),
            warnings=tuple(warnings),
            xero_calls=0,
            pushed=0,
        )

    # Remote duplicate check: once per invoice doc type, before the first POST.
    checked: set[str] = set()
    for doc, row in pending:
        if doc.doc_type not in INVOICE_DOC_TYPES or row.xero_document_id:
            continue
        if doc.doc_type in checked:
            continue
        checked.add(doc.doc_type)
        remote = client.search_invoices(payout_id, invoice_type=doc.doc_type)
        duplicates = _remote_duplicates(remote, payout_id)
        if duplicates:
            first = duplicates[0]
            label = first["invoice_number"] or first["reference"] or first["invoice_id"]
            raise ConflictError(
                f"Xero already has a document for payout {payout_id}: {label} "
                f"({first['status']}). Void or delete it in Xero before pushing again.",
                code="XERO_REMOTE_DUPLICATE",
                details={
                    "payout_id": payout_id,
                    "doc_type": doc.doc_type,
                    "documents": duplicates,
                },
            )

    contact_id: str | None = None
    pushed = 0
    for doc, row in pending:
        row.attempt_count = int(row.attempt_count or 0) + 1
        row.updated_at = utcnow()
        attachment_attempt = False
        try:
            if doc.doc_type in INVOICE_DOC_TYPES:
                if not row.xero_document_id:
                    if contact_id is None:
                        _commit_for_xero(db)
                        contact_id = client.ensure_contact(xero_payload.CONTACT_NAME)
                    body = dict(doc.payload)
                    body["Contact"] = {"ContactID": contact_id}
                    _commit_for_xero(db)
                    created = client.create_invoice(
                        body, idempotency_key=row.idempotency_key or doc.idempotency_key
                    )
                    row.xero_document_id = str(created.get("InvoiceID") or "").strip() or None
                    row.xero_number = str(created.get("InvoiceNumber") or "").strip() or None
                    if not row.xero_document_id:
                        raise XeroApiError(
                            "Xero created the invoice but returned no InvoiceID.",
                            endpoint="/Invoices",
                        )
                    row.error = None
                    db.flush()
                attachment_attempt = True
                _upload_csv(db, payout_id, row, client)
            elif not row.xero_document_id:
                _commit_for_xero(db)
                journal = client.create_manual_journal(
                    doc.payload, idempotency_key=row.idempotency_key or doc.idempotency_key
                )
                row.xero_document_id = (
                    str(journal.get("ManualJournalID") or "").strip() or None
                )
                row.xero_number = str(journal.get("Number") or "").strip() or None
                if not row.xero_document_id:
                    raise XeroApiError(
                        "Xero created the manual journal but returned no ManualJournalID.",
                        endpoint="/ManualJournals",
                    )
            row.pushed_at = row.pushed_at or utcnow()
            row.status = DOC_STATUS_PUSHED
            row.error = None
            row.updated_at = utcnow()
            pushed += 1
            _commit_for_xero(db)
        except XeroError as exc:
            failed_attachment = (
                attachment_attempt
                and bool(row.xero_document_id)
                and row.attachment_uploaded_at is None
            )
            _record_failure(db, row, exc, attachment=failed_attachment)
            raise
    return PushResult(
        payout_id=payout_id,
        kind=token,
        documents=tuple(_document_view(row) for _doc, row in pairs),
        warnings=tuple(warnings),
        xero_calls=len(client.requests) - calls_before,
        pushed=pushed,
    )


def attach_csv(
    db: Session, payout_id: str, settings: Settings, client: XeroClient
) -> PushResult:
    """Retry the reconciled CSV attachment for invoice(s) Xero already holds."""
    _require_push_ready(db, settings)
    rows = list(
        db.scalars(
            select(XeroDocument)
            .where(
                XeroDocument.payout_id == payout_id,
                XeroDocument.doc_type.in_(INVOICE_DOC_TYPES),
            )
            .order_by(XeroDocument.id.asc())
        )
    )
    if not rows:
        raise NotFoundError(
            f"No Xero invoice or bill exists for payout {payout_id!r}. Push it first.",
            details={"payout_id": payout_id},
        )
    calls_before = len(client.requests)
    uploaded = 0
    for row in rows:
        if not row.xero_document_id or row.attachment_uploaded_at is not None:
            continue
        row.attempt_count = int(row.attempt_count or 0) + 1
        row.updated_at = utcnow()
        try:
            _upload_csv(db, payout_id, row, client)
        except XeroError as exc:
            _record_failure(db, row, exc, attachment=True)
            raise
        row.status = DOC_STATUS_PUSHED
        row.error = None
        row.pushed_at = row.pushed_at or utcnow()
        row.updated_at = utcnow()
        uploaded += 1
        _commit_for_xero(db)
    warnings = () if uploaded else ("Every invoice already carries its CSV attachment.",)
    return PushResult(
        payout_id=payout_id,
        kind=KIND_PAYOUT,
        documents=tuple(_document_view(row) for row in rows),
        warnings=warnings,
        xero_calls=len(client.requests) - calls_before,
        pushed=uploaded,
    )


# --------------------------------------------------------------------------- #
# Manual chart-of-accounts verification (2 Xero calls, explicit button only)
# --------------------------------------------------------------------------- #
def accounts_check(db: Session, settings: Settings, client: XeroClient) -> AccountsCheck:
    """Load the COA + tax rates and check every mapping slot against them (2 calls)."""
    _require_configured(settings)
    if XeroAuthManager.connection(db) is None:
        raise XeroNotConnectedError()
    calls_before = len(client.requests)
    raw_accounts = client.get_accounts()
    raw_tax_rates = client.get_tax_rates()
    mapping = xero_mapping(db)

    accounts: list[dict[str, Any]] = []
    by_code: dict[str, Mapping[str, Any]] = {}
    for account in raw_accounts:
        code = str(account.get("Code") or "").strip()
        account_row = {
            "code": code,
            "name": str(account.get("Name") or ""),
            "type": str(account.get("Type") or ""),
            "status": str(account.get("Status") or ""),
            "tax_type": str(account.get("TaxType") or ""),
        }
        accounts.append(account_row)
        if code:
            by_code[code] = account_row
    accounts.sort(key=lambda item: str(item["code"]))

    tax_rates: list[dict[str, Any]] = []
    for rate in raw_tax_rates:
        components = []
        for component in rate.get("TaxComponents") or []:
            if not isinstance(component, Mapping):
                continue
            components.append(
                {
                    "name": str(component.get("Name") or ""),
                    "rate": component.get("EffectiveRate"),
                }
            )
        tax_rates.append(
            {
                "name": str(rate.get("Name") or ""),
                "tax_type": str(rate.get("TaxType") or ""),
                "status": str(rate.get("Status") or ""),
                "components": components,
            }
        )

    slots: list[SlotCheck] = []
    missing: list[str] = []
    for slot, expected_name, _code, _tax in XERO_ACCOUNT_SLOTS:
        slot_entry = mapping["accounts"][slot]
        matched = by_code.get(slot_entry["code"])
        found = matched is not None and (
            not matched["status"] or matched["status"].upper() == "ACTIVE"
        )
        slots.append(
            SlotCheck(
                slot=slot,
                code=slot_entry["code"],
                expected_name=slot_entry["name"] or expected_name,
                tax_type=slot_entry["tax_type"],
                found=found,
                account_name=matched["name"] if matched else None,
                account_type=matched["type"] if matched else None,
                account_status=matched["status"] if matched else None,
            )
        )
        if not found:
            missing.append(slot_entry["code"])

    return AccountsCheck(
        accounts=tuple(accounts),
        tax_rates=tuple(tax_rates),
        slots=tuple(slots),
        missing=tuple(missing),
        xero_calls=len(client.requests) - calls_before,
    )


__all__ = [
    "DOC_STATUS_FAILED",
    "DOC_STATUS_PUSHED",
    "DOC_STATUS_STAGED",
    "IGNORED_REMOTE_STATUSES",
    "INVOICE_DOC_TYPES",
    "KINDS",
    "KIND_COGS",
    "KIND_PAYOUT",
    "AccountsCheck",
    "DocumentView",
    "PayoutXeroState",
    "Preview",
    "PushResult",
    "SlotCheck",
    "XeroStatus",
    "accounts_check",
    "attach_csv",
    "authorize",
    "handle_callback",
    "payout_xero_state",
    "preview",
    "push",
    "stage",
    "status",
    "unlink",
    "xero_mapping",
]
