"""Vinted endpoints (via Dotb) — the mirror reads, one sync trigger, the webhook sink and
the local invoicing ledger (Phase 1B).

Call costs are the contract: **only** ``POST /vinted/sync`` reads Dotb. Everything else —
including every Phase 1B invoicing write — makes **0 Dotb calls** and never touches Vinted:

* ``GET /vinted/accounts``, ``GET /vinted/sync/status``, ``GET /vinted/orders``,
  ``GET /vinted/orders/{dotb_order_id}`` and ``GET /vinted/events`` — **0 Dotb calls**; they
  read the local mirror;
* ``POST /vinted/sync`` — the one route that reads Dotb (accounts, orders, one refresh per
  new/changed order, events) and reports ``dotb_calls``; its body is optional
  (``{"lookback_days": N}`` overrides the 60-day window);
* ``POST /vinted/webhooks/dotb`` — the **dormant** Standard Webhooks receiver: it verifies the
  signature, stores the event once (``event_id`` from the body's ``id``, falling back to the
  ``webhook-id`` header, so polled and pushed events dedupe on one key) and answers 2xx. It
  makes no Dotb call; the next sync processes what it stored;
* **Phase 1B (local invoicing, 0 Dotb calls):**
  ``GET /vinted/invoices``, ``GET /vinted/invoices/{invoice_number}``,
  ``GET /vinted/invoices/{invoice_number}/pdf``, ``POST /vinted/invoices/generate`` (due
  invoices plus the credit notes owed for refunded or cancelled invoiced orders),
  ``POST /vinted/invoices/{invoice_number}/credit-note`` and
  ``PATCH /vinted/orders/{dotb_order_id}/items/{dotb_order_item_id}`` (the per-order VAT
  override, 409 once the order has an invoice).

There is deliberately **no** write route back to Vinted: every write method on the provider
raises :class:`~app.services.vinted.errors.VintedWriteDisabledError`.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Query, Request, Response
from sqlalchemy import select

from app.api.deps import DbSession, SettingsDep, VintedClientDep
from app.core.exceptions import ValidationAppError
from app.db.base import utcnow
from app.db.enums import (
    SyncTrigger,
    VintedEventStatus,
    VintedInvoiceDocType,
    VintedOrderLifecycle,
)
from app.models.vinted import VintedEvent
from app.schemas.vinted import (
    VintedAccountListResponse,
    VintedAccountRead,
    VintedEventListResponse,
    VintedEventRead,
    VintedGenerateSkipRead,
    VintedInvoiceGenerateRequest,
    VintedInvoiceGenerateResponse,
    VintedInvoiceListResponse,
    VintedInvoiceRead,
    VintedOrderDetailResponse,
    VintedOrderItemRead,
    VintedOrderItemVatUpdate,
    VintedOrderListResponse,
    VintedOrderRead,
    VintedSyncRequest,
    VintedSyncResponse,
    VintedSyncRunRead,
    VintedSyncStatusResponse,
    VintedWebhookAck,
)
from app.services import vinted_service
from app.services.vinted import invoicing
from app.services.vinted.errors import VintedWebhookNotConfiguredError
from app.services.vinted.invoice_pdf import invoice_filename, render_invoice_pdf
from app.services.vinted.mapper import clean_text, extract_order_id_from_event, parse_datetime
from app.services.vinted.signing import (
    WEBHOOK_ID_HEADER,
    WEBHOOK_SIGNATURE_HEADER,
    WEBHOOK_TIMESTAMP_HEADER,
    verify_webhook,
)
from app.services.vinted.sync import SyncOutcome, sync_vinted

router = APIRouter(tags=["vinted"])


def _sync_response(outcome: SyncOutcome) -> VintedSyncResponse:
    return VintedSyncResponse(
        run_id=outcome.run_id,
        trigger=outcome.trigger,  # type: ignore[arg-type]
        status=outcome.status,  # type: ignore[arg-type]
        window_start=outcome.window_start,
        window_end=outcome.window_end,
        dotb_calls=outcome.dotb_calls,
        accounts_synced=outcome.accounts_synced,
        orders_fetched=outcome.orders_fetched,
        orders_created=outcome.orders_created,
        orders_upserted=outcome.orders_upserted,
        items_upserted=outcome.items_upserted,
        items_removed=outcome.items_removed,
        products_linked=outcome.products_linked,
        events_fetched=outcome.events_fetched,
        events_processed=outcome.events_processed,
        events_ignored=outcome.events_ignored,
        events_failed=outcome.events_failed,
        orders_cleared=outcome.orders_cleared,
        invoices_issued=outcome.invoices_issued,
        credit_notes_issued=outcome.credit_notes_issued,
        errors=list(outcome.errors),
        started_at=outcome.started_at,
        finished_at=outcome.finished_at,
    )


@router.get(
    "/vinted/accounts",
    response_model=VintedAccountListResponse,
    summary="Mirrored Vinted accounts (0 Dotb calls)",
)
def list_vinted_accounts(db: DbSession) -> VintedAccountListResponse:
    return VintedAccountListResponse(
        items=[
            VintedAccountRead.model_validate(account)
            for account in vinted_service.list_accounts(db)
        ]
    )


@router.get(
    "/vinted/sync/status",
    response_model=VintedSyncStatusResponse,
    summary="Vinted configuration, mirror counts and the last sync (0 Dotb calls)",
)
def vinted_sync_status(db: DbSession, settings: SettingsDep) -> VintedSyncStatusResponse:
    view = vinted_service.overview(db, settings)
    return VintedSyncStatusResponse(
        configured=view.configured,
        webhook_configured=view.webhook_configured,
        write_enabled=view.write_enabled,
        direct_publish_enabled=view.direct_publish_enabled,
        base_url=view.base_url,
        scopes=list(view.scopes),
        accounts=view.accounts,
        orders=view.orders,
        by_lifecycle=dict(view.by_lifecycle),
        events=view.events,
        events_pending=view.events_pending,
        last_run=(
            VintedSyncRunRead.model_validate(view.last_run) if view.last_run is not None else None
        ),
        invoices=view.invoices,
        credit_notes=view.credit_notes,
        invoicing_enabled=view.invoicing_enabled,
    )


@router.post(
    "/vinted/sync",
    response_model=VintedSyncResponse,
    summary="Mirror accounts, orders, items and events from Dotb (read-only)",
    responses={
        409: {"description": "The Dotb token lacks a required read scope"},
        422: {"description": "DOTB_API_TOKEN is blank or the lookback is out of range"},
        502: {"description": "Dotb returned an error"},
    },
)
def run_vinted_sync(
    db: DbSession,
    settings: SettingsDep,
    client: VintedClientDep,
    payload: VintedSyncRequest | None = None,
) -> VintedSyncResponse:
    """Run the mirror sync, record its run row and report the Dotb calls it spent."""
    outcome = sync_vinted(
        db,
        client,
        settings=settings,
        triggered_by=SyncTrigger.MANUAL,
        lookback_days=payload.lookback_days if payload is not None else None,
    )
    return _sync_response(outcome)


@router.get(
    "/vinted/orders",
    response_model=VintedOrderListResponse,
    summary="Mirrored Vinted orders, newest first (0 Dotb calls)",
)
def list_vinted_orders(
    db: DbSession,
    lifecycle_state: VintedOrderLifecycle | None = None,
    status: str | None = Query(default=None, description="Dotb normalized_status"),
    account_id: str | None = Query(default=None, description="Dotb Vinted account uuid"),
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    q: str | None = Query(default=None, description="Buyer, title, SKU or order id"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> VintedOrderListResponse:
    page = vinted_service.list_orders(
        db,
        lifecycle_state=lifecycle_state,
        status=status,
        account_id=account_id,
        from_date=from_date,
        to_date=to_date,
        q=q,
        limit=limit,
        offset=offset,
    )
    return VintedOrderListResponse(
        items=[VintedOrderRead.model_validate(order) for order in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/vinted/orders/{dotb_order_id}",
    response_model=VintedOrderDetailResponse,
    summary="One mirrored Vinted order with its items, events and documents (0 Dotb calls)",
    responses={404: {"description": "Unknown order id (run a sync first)"}},
)
def vinted_order_detail(dotb_order_id: str, db: DbSession) -> VintedOrderDetailResponse:
    detail = vinted_service.get_order_detail(db, dotb_order_id)
    config = invoicing.load_invoicing_settings(db)
    items = [
        VintedOrderItemRead.model_validate(item).model_copy(
            update={"resolved_vat_treatment": resolved}
        )
        for item, resolved in invoicing.item_resolutions(db, detail.items)
    ]
    invoice = invoicing.invoice_for_order(db, int(detail.order.id))
    credit_note = (
        invoicing.credit_note_for_invoice(db, int(invoice.id)) if invoice is not None else None
    )
    return VintedOrderDetailResponse(
        order=VintedOrderRead.model_validate(detail.order),
        items=items,
        events=[VintedEventRead.model_validate(event) for event in detail.events],
        invoice=VintedInvoiceRead.model_validate(invoice) if invoice is not None else None,
        credit_note=(
            VintedInvoiceRead.model_validate(credit_note) if credit_note is not None else None
        ),
        vat_review_hold=invoicing.order_held_for_vat_review(detail.items, config),
    )


@router.get(
    "/vinted/events",
    response_model=VintedEventListResponse,
    summary="Mirrored Dotb events, newest first (0 Dotb calls)",
)
def list_vinted_events(
    db: DbSession,
    status: VintedEventStatus | None = None,
    event_type: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> VintedEventListResponse:
    page = vinted_service.list_events(
        db, status=status, event_type=event_type, limit=limit, offset=offset
    )
    return VintedEventListResponse(
        items=[VintedEventRead.model_validate(event) for event in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/vinted/webhooks/dotb",
    response_model=VintedWebhookAck,
    summary="Standard Webhooks receiver for Dotb (verifies, stores once, 0 Dotb calls)",
    responses={
        401: {"description": "The delivery failed signature verification"},
        422: {"description": "DOTB_WEBHOOK_SECRET is blank or the body is not a JSON object"},
    },
)
async def receive_dotb_webhook(
    request: Request, db: DbSession, settings: SettingsDep
) -> VintedWebhookAck:
    """Verify the signature, store the event once and acknowledge it.

    Dormant by design: nothing is fetched from Dotb here. The event lands ``PENDING`` and the
    next :func:`sync_vinted` processes it — deduplicated against ``GET /events`` because both
    sources key on the same Dotb event id.
    """
    if not settings.dotb_webhook_configured:
        raise VintedWebhookNotConfiguredError()
    body = await request.body()
    verify_webhook(
        settings.dotb_webhook_secret,
        webhook_id=request.headers.get(WEBHOOK_ID_HEADER, ""),
        timestamp=request.headers.get(WEBHOOK_TIMESTAMP_HEADER, ""),
        signature=request.headers.get(WEBHOOK_SIGNATURE_HEADER, ""),
        body=body,
    )
    try:
        payload: Any = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationAppError(
            "The webhook body is not valid JSON.", code="VINTED_WEBHOOK_BODY_INVALID"
        ) from exc
    if not isinstance(payload, dict):
        raise ValidationAppError(
            "The webhook body must be a JSON object.", code="VINTED_WEBHOOK_BODY_INVALID"
        )
    # The body's `id` is Dotb's event id; the header is the fallback so polled and pushed
    # events still dedupe on the same key.
    event_id = clean_text(payload.get("id"), 64) or clean_text(
        request.headers.get(WEBHOOK_ID_HEADER), 64
    )
    if not event_id:
        raise ValidationAppError(
            "The webhook delivery carries no event id.", code="VINTED_WEBHOOK_EVENT_ID_MISSING"
        )
    event_type = clean_text(payload.get("type"), 64) or "unknown"
    existing = db.scalar(select(VintedEvent.id).where(VintedEvent.event_id == event_id))
    if existing is not None:
        return VintedWebhookAck(status="duplicate", event_id=event_id, event_type=event_type)
    db.add(
        VintedEvent(
            event_id=event_id,
            source="WEBHOOK",
            event_type=event_type,
            dotb_order_id=extract_order_id_from_event(payload),
            created_at=parse_datetime(payload.get("created_at")),
            received_at=utcnow(),
            status=VintedEventStatus.PENDING,
            payload=payload,
        )
    )
    db.commit()
    return VintedWebhookAck(status="accepted", event_id=event_id, event_type=event_type)


# --------------------------------------------------------------------------- #
# Phase 1B — the local invoicing ledger (every route below makes 0 Dotb calls)
# --------------------------------------------------------------------------- #
@router.get(
    "/vinted/invoices",
    response_model=VintedInvoiceListResponse,
    summary="Issued Vinted invoices and credit notes, newest first (0 Dotb calls)",
)
def list_vinted_invoices(
    db: DbSession,
    doc_type: VintedInvoiceDocType | None = None,
    dotb_order_id: str | None = Query(default=None, description="Dotb order uuid"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> VintedInvoiceListResponse:
    page = invoicing.list_invoices(
        db, doc_type=doc_type, dotb_order_id=dotb_order_id, limit=limit, offset=offset
    )
    return VintedInvoiceListResponse(
        items=[VintedInvoiceRead.model_validate(invoice) for invoice in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/vinted/invoices/{invoice_number}",
    response_model=VintedInvoiceRead,
    summary="One issued Vinted document with its frozen lines (0 Dotb calls)",
    responses={404: {"description": "Unknown invoice number"}},
)
def vinted_invoice_detail(invoice_number: str, db: DbSession) -> VintedInvoiceRead:
    return VintedInvoiceRead.model_validate(invoicing.get_invoice(db, invoice_number))


@router.get(
    "/vinted/invoices/{invoice_number}/pdf",
    response_class=Response,
    summary="Download one issued document as PDF (0 Dotb calls)",
    responses={
        200: {"content": {"application/pdf": {}}},
        404: {"description": "Unknown invoice number"},
    },
)
def vinted_invoice_pdf(invoice_number: str, db: DbSession) -> Response:
    """Render the stored snapshot — never live settings — so a reprint is identical."""
    invoice = invoicing.get_invoice(db, invoice_number)
    content = render_invoice_pdf(
        invoice,
        related_invoice_number=invoicing.related_invoice_number(db, invoice),
    )
    return Response(
        content=content,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{invoice_filename(invoice)}"'
        },
    )


@router.post(
    "/vinted/invoices/generate",
    response_model=VintedInvoiceGenerateResponse,
    summary="Issue the due Vinted invoices and credit notes (local ledger, 0 Dotb calls)",
    responses={
        409: {"description": "The invoicing switch is off"},
        422: {"description": "The request body is invalid"},
    },
)
def generate_vinted_invoices(
    db: DbSession, payload: VintedInvoiceGenerateRequest | None = None
) -> VintedInvoiceGenerateResponse:
    """Issue every due invoice (or just ``dotb_order_ids``) and report the skipped orders.

    Invoiced orders that have since been refunded or cancelled get their one linked credit
    note from the same run and are reported under ``credit_notes``.
    """
    request = payload or VintedInvoiceGenerateRequest()
    outcome = invoicing.generate_invoices(
        db,
        include_unlinked=request.include_unlinked,
        dotb_order_ids=request.dotb_order_ids,
    )
    db.commit()
    for document in (*outcome.invoices, *outcome.credit_notes):
        db.refresh(document)
    return VintedInvoiceGenerateResponse(
        issued=[VintedInvoiceRead.model_validate(invoice) for invoice in outcome.invoices],
        credit_notes=[
            VintedInvoiceRead.model_validate(credit_note)
            for credit_note in outcome.credit_notes
        ],
        skipped=[
            VintedGenerateSkipRead(dotb_order_id=skip.dotb_order_id, reason=skip.reason)
            for skip in outcome.skipped
        ],
    )


@router.post(
    "/vinted/invoices/{invoice_number}/credit-note",
    response_model=VintedInvoiceRead,
    summary="Issue the credit note for an invoice (local ledger only, 0 Dotb calls)",
    responses={
        404: {"description": "Unknown invoice number"},
        409: {"description": "Already credited, or the document is not an invoice"},
    },
)
def credit_vinted_invoice(invoice_number: str, db: DbSession) -> VintedInvoiceRead:
    credit_note = invoicing.issue_credit_note(db, invoice_number)
    db.commit()
    db.refresh(credit_note)
    return VintedInvoiceRead.model_validate(credit_note)


@router.patch(
    "/vinted/orders/{dotb_order_id}/items/{dotb_order_item_id}",
    response_model=VintedOrderItemRead,
    summary="Set (or clear) one Vinted item's VAT treatment override (0 Dotb calls)",
    responses={
        404: {"description": "Unknown order or item (run a sync first)"},
        409: {"description": "The order already has an invoice — its snapshot is immutable"},
    },
)
def update_vinted_order_item(
    dotb_order_id: str,
    dotb_order_item_id: str,
    payload: VintedOrderItemVatUpdate,
    db: DbSession,
) -> VintedOrderItemRead:
    item, resolved = invoicing.set_item_vat_treatment(
        db,
        dotb_order_id=dotb_order_id,
        dotb_order_item_id=dotb_order_item_id,
        treatment=payload.vat_treatment_override,
    )
    db.commit()
    db.refresh(item)
    return VintedOrderItemRead.model_validate(item).model_copy(
        update={"resolved_vat_treatment": resolved}
    )


__all__ = ["router"]
