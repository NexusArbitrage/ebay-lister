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
* **Phase 2A (cash-basis payout ledger, 0 Dotb calls):** ``GET /vinted/payouts``,
  ``GET /vinted/payouts/{payout_id}``, ``GET /vinted/payouts/{payout_id}/export.csv``,
  ``POST /vinted/payouts/import/preview`` (0 writes), ``POST /vinted/payouts/import``
  (the confirmed bank CSV), ``POST /vinted/payouts/match-preview`` (0 writes) and
  ``POST /vinted/payouts`` (the manual Record-withdrawal confirm), plus
  ``GET /vinted/vat-summary`` (tax-point VAT by rate) and ``GET /vinted/balance`` (the
  per-currency in-transit / delivered-hold / unbatched-cleared buckets).

There is deliberately **no** publish route in Stage 2A — and in Stage 2B the publish is a
**schedule**, never an immediate one. The Stage 2A listing bridge writes one thing to Dotb: a
**pending item** (``POST /items``, ``PATCH /items/{id}``, then one ``POST /items/{id}/photos``
per photo) behind the ``VINTED_WRITE_ENABLED`` gate and the ``items_write`` scope:

* ``GET /vinted/listings``, ``GET /vinted/listings/{id}``, ``GET /vinted/listings/{id}/payload``,
  ``GET /vinted/listing-settings``, ``GET /vinted/selling-account`` — **0 Dotb calls**;
* ``POST /vinted/listings``, ``PATCH /vinted/listings/{id}`` — local drafts only, **0 Dotb calls**;
* ``POST /vinted/listings/{id}/push`` ("Prepare Dotb draft") — ``POST /items`` (or ``PATCH``)
  plus the photos Dotb does not have yet; the row lands on ``PENDING`` with ``vinted_id`` still
  ``null``;
* ``POST /vinted/listings/{id}/photos`` — append the missing photos only (Dotb has no delete
  route for photos);
* ``DELETE /vinted/listings/{id}`` — delete the Dotb pending item first, then the row;
* ``GET /vinted/taxonomy/{catalogs,catalogs/{id}/options,brands,colors}`` — the one-hour
  in-process cache, so a form costs at most one call per taxonomy route per hour.

**Stage 2B — the paced publish schedule (the only routes that act on Vinted):**

* ``POST /vinted/listings/{id}/schedule`` — ``POST /items/{id}/schedule`` for one item, at a
  moment the pacer chose (or the ``publish_at`` the owner sent); ``publish: false`` creates the
  Vinted draft instead;
* ``DELETE /vinted/listings/{id}/schedule`` — ``DELETE /items/{id}/schedule``: off the queue,
  the row stays at ``VINTED_DRAFT``;
* ``POST /vinted/listings/schedule`` — one moment per listing from the pacer, then **one**
  ``POST /items/schedule`` for the whole batch.

All three need ``VINTED_WRITE_ENABLED`` **and** ``VINTED_DIRECT_PUBLISH_ENABLED`` — a shut gate
refuses before a socket opens — and each reports ``dotb_calls``. No route publishes instantly
without a schedule.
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
    VintedListingStatus,
    VintedOrderLifecycle,
    VintedVatTreatment,
)
from app.models.vinted import VintedEvent
from app.schemas.vinted import (
    VintedAccountListResponse,
    VintedAccountRead,
    VintedBalanceResponse,
    VintedBalanceRowRead,
    VintedBankCsvImportRequest,
    VintedBankCsvImportResponse,
    VintedBankCsvPreviewRequest,
    VintedBankCsvPreviewResponse,
    VintedBankCsvPreviewRowRead,
    VintedBrandListResponse,
    VintedBrandRead,
    VintedBulkScheduleRequest,
    VintedBulkScheduleResponse,
    VintedCatalogListResponse,
    VintedCatalogOptionsResponse,
    VintedCatalogRead,
    VintedColorListResponse,
    VintedColorRead,
    VintedEventListResponse,
    VintedEventRead,
    VintedGenerateSkipRead,
    VintedInvoiceGenerateRequest,
    VintedInvoiceGenerateResponse,
    VintedInvoiceListResponse,
    VintedInvoiceRead,
    VintedListingCreateRequest,
    VintedListingDeleteResponse,
    VintedListingListResponse,
    VintedListingPhotoRead,
    VintedListingPreviewResponse,
    VintedListingPushResponse,
    VintedListingRead,
    VintedListingScheduleRequest,
    VintedListingScheduleResponse,
    VintedListingSettingsRead,
    VintedListingSettingsUpdate,
    VintedListingUpdateRequest,
    VintedMatchOrderRead,
    VintedOrderDetailResponse,
    VintedOrderItemRead,
    VintedOrderItemVatUpdate,
    VintedOrderListResponse,
    VintedOrderRead,
    VintedPayoutAdjustmentInput,
    VintedPayoutAdjustmentRead,
    VintedPayoutCreateRequest,
    VintedPayoutListResponse,
    VintedPayoutMatchPreviewRequest,
    VintedPayoutMatchPreviewResponse,
    VintedPayoutOrderRead,
    VintedPayoutProposalRead,
    VintedPayoutRead,
    VintedSellingAccountListResponse,
    VintedSellingAccountRead,
    VintedSellingAccountUpdate,
    VintedSyncRequest,
    VintedSyncResponse,
    VintedSyncRunRead,
    VintedSyncStatusResponse,
    VintedVatRateRowRead,
    VintedVatSummaryResponse,
    VintedWebhookAck,
)
from app.services import vinted_service
from app.services.vinted import invoicing, listings, payouts, scheduling, taxonomy, vat_summary
from app.services.vinted.errors import VintedWebhookNotConfiguredError
from app.services.vinted.invoice_pdf import invoice_filename, render_invoice_pdf
from app.services.vinted.listing_mapper import (
    currency_for_country,
    default_package_size_id,
    normalise_country,
)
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
        dispatch_units_recorded=outcome.dispatch_units_recorded,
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


# --------------------------------------------------------------------------- #
# Phase 2A — cash-basis payout reconciliation, VAT summary and the balance bar
# (every route below makes 0 Dotb calls and writes only the local ledger)
# --------------------------------------------------------------------------- #
def _match_order(order: payouts.EligibleOrder) -> VintedMatchOrderRead:
    return VintedMatchOrderRead(
        dotb_order_id=order.dotb_order_id,
        order_date=order.order_date,
        cleared_at=order.cleared_at,
        payout_cents=order.payout_cents,
        currency=order.currency,
        lifecycle_state=VintedOrderLifecycle(order.lifecycle_state),
    )


def _proposal_read(proposal: payouts.Proposal) -> VintedPayoutProposalRead:
    return VintedPayoutProposalRead(
        strategy=proposal.strategy,  # type: ignore[arg-type]
        matched=[_match_order(order) for order in proposal.matched],
        amount_cents=proposal.amount_cents,
        currency=proposal.currency,
        allocated_orders_cents=proposal.allocated_orders_cents,
        adjustments_cents=proposal.adjustments_cents,
        difference_cents=proposal.difference_cents,
        reconciled=proposal.reconciled,
        eligible_count=proposal.eligible_count,
        eligible_total_cents=proposal.eligible_total_cents,
    )


def _payout_order(view: payouts.PayoutOrderView) -> VintedPayoutOrderRead:
    order = view.order
    invoice = view.invoice
    return VintedPayoutOrderRead(
        dotb_order_id=order.dotb_order_id,
        order_date=order.order_date,
        cleared_at=order.cleared_at,
        withdrawn_at=order.withdrawn_at,
        payout_cents=int(order.payout_cents or 0),
        currency=order.currency,
        lifecycle_state=order.lifecycle_state,
        invoice_number=invoice.invoice_number if invoice is not None else None,
        tax_point_date=invoice.tax_point_date if invoice is not None else None,
        tax_point_source=invoice.tax_point_source if invoice is not None else None,
    )


def _payout_read(view: payouts.PayoutDetailView) -> VintedPayoutRead:
    payout = view.payout
    return VintedPayoutRead(
        id=int(payout.id),
        payout_date=payout.payout_date,
        amount_cents=int(payout.amount_cents),
        currency=payout.currency,
        source=payout.source,
        bank_reference=payout.bank_reference,
        description=payout.description,
        dotb_account_id=payout.dotb_account_id,
        row_hash=payout.row_hash,
        allocated_orders_cents=int(payout.allocated_orders_cents),
        adjustments_cents=int(payout.adjustments_cents),
        difference_cents=int(payout.difference_cents),
        reconciled=payout.reconciled,
        created_at=payout.created_at,
        adjustments=[
            VintedPayoutAdjustmentRead.model_validate(adjustment)
            for adjustment in view.adjustments
        ],
        orders=[_payout_order(order) for order in view.orders],
    )


def _adjustment_spec(payload: VintedPayoutAdjustmentInput) -> payouts.AdjustmentSpec:
    return payouts.AdjustmentSpec(
        adjustment_type=payload.adjustment_type,
        description=payload.description,
        amount_cents=payload.amount_cents,
    )


@router.get(
    "/vinted/balance",
    response_model=VintedBalanceResponse,
    summary="Vinted cash-basis balance buckets per currency (0 Dotb calls)",
)
def vinted_balance(db: DbSession) -> VintedBalanceResponse:
    """The VintedKpiBar's sanity check: in transit / delivered hold / unbatched cleared."""
    return VintedBalanceResponse(
        currencies=[
            VintedBalanceRowRead(
                currency=row.currency,
                pending_in_transit_cents=row.pending_in_transit_cents,
                pending_delivered_hold_cents=row.pending_delivered_hold_cents,
                unbatched_cleared_cents=row.unbatched_cleared_cents,
                withdrawn_cents=row.withdrawn_cents,
                in_transit_orders=row.in_transit_orders,
                delivered_hold_orders=row.delivered_hold_orders,
                unbatched_cleared_orders=row.unbatched_cleared_orders,
            )
            for row in payouts.balance_rows(db)
        ]
    )


@router.get(
    "/vinted/vat-summary",
    response_model=VintedVatSummaryResponse,
    summary="Cash-basis Vinted VAT summary by rate (0 Dotb calls)",
    responses={409: {"description": "The window spans several currencies — pick one"}},
)
def vinted_vat_summary(
    db: DbSession,
    from_date: Annotated[date | None, Query(alias="from")] = None,
    to_date: Annotated[date | None, Query(alias="to")] = None,
    currency: str | None = Query(default=None, description="GBP, EUR …"),
) -> VintedVatSummaryResponse:
    summary = vat_summary.summarise_vat(
        db, from_date=from_date, to_date=to_date, currency=currency
    )
    return VintedVatSummaryResponse(
        from_date=summary.from_date,
        to_date=summary.to_date,
        currency=summary.currency,
        rows=[
            VintedVatRateRowRead(
                vat_rate=row.vat_rate,
                vat_rate_pct=row.vat_rate_pct,
                vat_treatment=VintedVatTreatment(row.vat_treatment),
                document_count=row.document_count,
                net_cents=row.net_cents,
                vat_cents=row.vat_cents,
                gross_cents=row.gross_cents,
            )
            for row in summary.rows
        ],
        document_count=summary.document_count,
        invoice_count=summary.invoice_count,
        credit_note_count=summary.credit_note_count,
        net_cents=summary.net_cents,
        vat_cents=summary.vat_cents,
        gross_cents=summary.gross_cents,
        pending_tax_point=summary.pending_tax_point,
        estimated_tax_points=summary.estimated_tax_points,
        uninvoiced_cleared=summary.uninvoiced_cleared,
        currencies_available=list(summary.currencies_available),
    )


@router.get(
    "/vinted/payouts",
    response_model=VintedPayoutListResponse,
    summary="Recorded Vinted withdrawals, newest first (0 Dotb calls)",
)
def list_vinted_payouts(
    db: DbSession,
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> VintedPayoutListResponse:
    page = payouts.list_payouts(db, limit=limit, offset=offset)
    return VintedPayoutListResponse(
        items=[_payout_read(payouts.get_payout(db, int(payout.id))) for payout in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )

@router.post(
    "/vinted/payouts/import/preview",
    response_model=VintedBankCsvPreviewResponse,
    summary="Preview a bank CSV against the cleared orders (0 writes, 0 Dotb calls)",
    responses={422: {"description": "The CSV could not be parsed"}},
)
def preview_vinted_payout_csv(
    payload: VintedBankCsvPreviewRequest, db: DbSession
) -> VintedBankCsvPreviewResponse:
    view = payouts.preview_bank_csv(db, payload.csv)
    return VintedBankCsvPreviewResponse(
        rows=[
            VintedBankCsvPreviewRowRead(
                row_index=item.row.row_index,
                payout_date=item.row.payout_date,
                amount_cents=item.row.amount_cents,
                currency=item.row.currency,
                reference=item.row.reference,
                description=item.row.description,
                is_vinted_candidate=item.row.is_vinted_candidate,
                already_recorded=item.already_recorded,
                selected_by_default=item.selected_by_default,
                proposal=_proposal_read(item.proposal),
            )
            for item in view.rows
        ],
        total_rows=view.total_rows,
        vinted_candidates=view.vinted_candidates,
        selected_count=view.selected_count,
    )


@router.post(
    "/vinted/payouts/import",
    response_model=VintedBankCsvImportResponse,
    summary="Record the confirmed bank CSV lines (local ledger, 0 Dotb calls)",
    responses={
        404: {"description": "A named order is not in the mirror"},
        409: {"description": "An order cannot join the withdrawal, or the line is a duplicate"},
        422: {"description": "The CSV or the confirmation body is invalid"},
    },
)
def import_vinted_payout_csv(
    payload: VintedBankCsvImportRequest, db: DbSession
) -> VintedBankCsvImportResponse:
    selections = None
    if payload.rows is not None:
        selections = [
            payouts.CsvImportSelection(
                row_index=row.row_index,
                dotb_order_ids=(
                    tuple(row.dotb_order_ids) if row.dotb_order_ids is not None else None
                ),
                adjustments=tuple(_adjustment_spec(item) for item in row.adjustments),
            )
            for row in payload.rows
        ]
    outcome = payouts.import_bank_csv(db, payload.csv, selections)
    db.commit()
    return VintedBankCsvImportResponse(
        imported=[
            _payout_read(payouts.get_payout(db, int(payout.id))) for payout in outcome.imported
        ],
        skipped_existing=outcome.skipped_existing,
        skipped_unmatched=list(outcome.skipped_unmatched),
        skipped_rows=list(outcome.skipped_rows),
    )


@router.post(
    "/vinted/payouts/match-preview",
    response_model=VintedPayoutMatchPreviewResponse,
    summary="Propose the orders a withdrawal would batch (0 writes, 0 Dotb calls)",
)
def preview_vinted_payout_match(
    payload: VintedPayoutMatchPreviewRequest, db: DbSession
) -> VintedPayoutMatchPreviewResponse:
    view = payouts.match_preview(
        db,
        payout_date=payload.payout_date,
        amount_cents=payload.amount_cents,
        currency=payload.currency,
        account_id=payload.account_id,
    )
    return VintedPayoutMatchPreviewResponse(
        payout_date=view.payout_date,
        currency=view.currency,
        proposal=_proposal_read(view.proposal),
        eligible=[_match_order(order) for order in view.eligible],
    )


@router.post(
    "/vinted/payouts",
    response_model=VintedPayoutRead,
    summary="Record a manual Vinted withdrawal (local ledger, 0 Dotb calls)",
    responses={
        404: {"description": "A named order is not in the mirror"},
        409: {"description": "Unreconciled, already batched or already recorded"},
    },
)
def create_vinted_payout(payload: VintedPayoutCreateRequest, db: DbSession) -> VintedPayoutRead:
    """Batch the chosen cleared orders, stamp the cash-basis tax point and record the payout."""
    payout = payouts.record_payout(
        db,
        payout_date=payload.payout_date,
        amount_cents=payload.amount_cents,
        currency=payload.currency,
        dotb_order_ids=payload.dotb_order_ids,
        adjustments=[_adjustment_spec(item) for item in payload.adjustments],
        source=payouts.PAYOUT_SOURCE_MANUAL,
        bank_reference=payload.bank_reference,
        description=payload.description,
        dotb_account_id=payload.account_id,
        require_reconciled=True,
    )
    db.commit()
    return _payout_read(payouts.get_payout(db, int(payout.id)))


@router.get(
    "/vinted/payouts/{payout_id}",
    response_model=VintedPayoutRead,
    summary="One recorded withdrawal with its orders and adjustments (0 Dotb calls)",
    responses={404: {"description": "Unknown payout id"}},
)
def vinted_payout_detail(payout_id: int, db: DbSession) -> VintedPayoutRead:
    return _payout_read(payouts.get_payout(db, payout_id))


@router.get(
    "/vinted/payouts/{payout_id}/export.csv",
    response_class=Response,
    summary="Download one withdrawal as CSV with its RECONCILIATION trailer (0 Dotb calls)",
    responses={
        200: {"content": {"text/csv": {}}},
        404: {"description": "Unknown payout id"},
    },
)
def export_vinted_payout_csv(payout_id: int, db: DbSession) -> Response:
    content = payouts.export_payout_csv(db, payout_id)
    return Response(
        content=content,
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="vinted-payout-{payout_id}.csv"'
        },
    )


# --------------------------------------------------------------------------- #
# Stage 2A — the listing bridge: local drafts and Dotb pending items
# --------------------------------------------------------------------------- #
def _listing_read(db: DbSession, listing: Any) -> VintedListingRead:
    """One row as the API shows it, with the photo state the editor needs."""
    document = listings.listing_settings(db)
    read = VintedListingRead.model_validate(listing)
    photos = [
        VintedListingPhotoRead(**row) for row in listings.photo_sources(db, listing, document)
    ]
    return read.model_copy(update={"editable": listings.editable(listing), "photos": photos})


@router.get(
    "/vinted/listings",
    response_model=VintedListingListResponse,
    summary="Vinted listing drafts and their Dotb status (0 Dotb calls)",
)
def list_vinted_listings(
    db: DbSession,
    status: str | None = Query(default=None, description="LOCAL, PENDING, VINTED_DRAFT …"),
    product_id: int | None = Query(default=None),
    q: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> VintedListingListResponse:
    """Every row is local: this route never asks Dotb anything."""
    wanted: VintedListingStatus | None = None
    if status:
        try:
            wanted = VintedListingStatus(status.strip().upper())
        except ValueError as exc:
            raise ValidationAppError(f"Unknown Vinted listing status {status!r}.") from exc
    page = listings.list_listings(
        db, status=wanted, product_id=product_id, q=q, limit=limit, offset=offset
    )
    return VintedListingListResponse(
        items=[_listing_read(db, row) for row in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post(
    "/vinted/listings",
    response_model=VintedListingRead,
    status_code=201,
    summary="Create a local Vinted draft for a product (0 Dotb calls)",
    responses={
        409: {"description": "The product already has a Vinted listing row"},
        422: {"description": "A field is invalid (title, price, parcel …)"},
    },
)
def create_vinted_listing(
    payload: VintedListingCreateRequest, db: DbSession, settings: SettingsDep
) -> VintedListingRead:
    """A **LOCAL** row — nothing leaves the machine until "Prepare Dotb draft"."""
    listing = listings.create_listing(
        db, payload.model_dump(exclude_unset=True), settings=settings
    )
    db.commit()
    db.refresh(listing)
    return _listing_read(db, listing)


@router.get(
    "/vinted/listings/{listing_id}",
    response_model=VintedListingRead,
    summary="One Vinted listing row with its photo state (0 Dotb calls)",
    responses={404: {"description": "Unknown listing id"}},
)
def vinted_listing_detail(listing_id: int, db: DbSession) -> VintedListingRead:
    return _listing_read(db, listings.get_listing(db, listing_id))


@router.patch(
    "/vinted/listings/{listing_id}",
    response_model=VintedListingRead,
    summary="Edit the local draft (0 Dotb calls — the push sends it to Dotb)",
    responses={
        404: {"description": "Unknown listing id"},
        409: {"description": "Already on Vinted, or queued in a publish schedule"},
        422: {"description": "A field is invalid (title, price, parcel …)"},
    },
)
def update_vinted_listing(
    listing_id: int,
    payload: VintedListingUpdateRequest,
    db: DbSession,
    settings: SettingsDep,
) -> VintedListingRead:
    listing = listings.get_listing(db, listing_id)
    listings.update_listing(
        db, listing, payload.model_dump(exclude_unset=True), settings=settings
    )
    db.commit()
    db.refresh(listing)
    return _listing_read(db, listing)


@router.delete(
    "/vinted/listings/{listing_id}",
    response_model=VintedListingDeleteResponse,
    summary="Delete the draft — and the Dotb pending item with it (1 Dotb call at most)",
    responses={
        404: {"description": "Unknown listing id"},
        409: {"description": "Already on Vinted, or queued in a publish schedule"},
        502: {"description": "Dotb refused the delete"},
    },
)
def delete_vinted_listing(
    listing_id: int,
    db: DbSession,
    settings: SettingsDep,
    client: VintedClientDep,
) -> VintedListingDeleteResponse:
    listing = listings.get_listing(db, listing_id)
    outcome = listings.delete_listing(db, listing, client=client, settings=settings)
    return VintedListingDeleteResponse(**outcome)


@router.get(
    "/vinted/listings/{listing_id}/payload",
    response_model=VintedListingPreviewResponse,
    summary="Preview the exact POST /items body (0 Dotb calls)",
    responses={
        404: {"description": "Unknown listing id"},
        409: {"description": "No selling account is configured"},
        422: {"description": "The draft is still missing a required field"},
    },
)
def preview_vinted_listing_payload(
    listing_id: int, db: DbSession, settings: SettingsDep
) -> VintedListingPreviewResponse:
    listing = listings.get_listing(db, listing_id)
    return VintedListingPreviewResponse(
        listing_id=listing.id,
        payload=listings.preview_payload(db, listing, settings=settings),
    )


@router.post(
    "/vinted/listings/{listing_id}/push",
    response_model=VintedListingPushResponse,
    summary="Prepare the Dotb draft: POST /items then the photos (never publishes)",
    responses={
        404: {"description": "Unknown listing id"},
        409: {"description": "No selling account, the write gate is shut, or it is on Vinted"},
        422: {"description": "A required field is missing or invalid"},
        502: {"description": "Dotb returned an error"},
    },
)
def push_vinted_listing(
    listing_id: int,
    db: DbSession,
    settings: SettingsDep,
    client: VintedClientDep,
) -> VintedListingPushResponse:
    """"Prepare Dotb draft" — one PENDING item plus its photos, still a draft on Vinted.

    There is deliberately no publish button in Stage 2A: no ``POST /items/{id}/schedule`` is
    ever sent, so the item comes back with ``vinted_id: null``.
    """
    listing = listings.get_listing(db, listing_id)
    outcome = listings.push_draft(db, listing, client=client, settings=settings)
    return VintedListingPushResponse(
        listing=_listing_read(db, outcome.listing),
        dotb_item_id=outcome.dotb_item_id,
        created=outcome.created,
        photos_uploaded=outcome.photos_uploaded,
        photos_total=outcome.photos_total,
        dotb_calls=outcome.dotb_calls,
    )


@router.post(
    "/vinted/listings/{listing_id}/photos",
    response_model=VintedListingPushResponse,
    summary="Upload the photos Dotb does not have yet (append-only, 1 call each)",
    responses={
        404: {"description": "Unknown listing id, or a photo file is missing from disk"},
        409: {"description": "No Dotb item yet — prepare the draft first"},
        422: {"description": "A photo is too large or not a JPEG/PNG/WebP"},
        502: {"description": "Dotb refused the upload"},
    },
)
def upload_vinted_listing_photos(
    listing_id: int,
    db: DbSession,
    settings: SettingsDep,
    client: VintedClientDep,
) -> VintedListingPushResponse:
    """Top the photo set up — Dotb has no delete route for photos, so this only appends."""
    listing = listings.get_listing(db, listing_id)
    uploaded, total = listings.upload_missing_photos(
        db, listing, client=client, settings=settings
    )
    db.commit()
    db.refresh(listing)
    return VintedListingPushResponse(
        listing=_listing_read(db, listing),
        dotb_item_id=listing.dotb_item_id,
        created=False,
        photos_uploaded=uploaded,
        photos_total=total,
        dotb_calls=uploaded,
    )


# --------------------------------------------------------------------------- #
# Stage 2B — the paced publish schedule (the first writes that act on Vinted)
# --------------------------------------------------------------------------- #
def _schedule_read(
    db: DbSession, outcome: scheduling.ScheduleOutcome
) -> VintedListingScheduleResponse:
    """One schedule outcome as the API shows it: the refreshed row plus the moment."""
    return VintedListingScheduleResponse(
        listing=_listing_read(db, outcome.listing),
        schedule_id=outcome.schedule_id,
        publish=outcome.publish,
        publish_at=outcome.publish_at,
        dotb_calls=outcome.dotb_calls,
        warnings=list(outcome.warnings),
    )


@router.post(
    "/vinted/listings/{listing_id}/schedule",
    response_model=VintedListingScheduleResponse,
    summary="Queue the publish (or only the Vinted draft): POST /items/{id}/schedule",
    responses={
        404: {"description": "Unknown listing id"},
        409: {"description": "Already live or queued, or the publish gate is shut"},
        422: {"description": "No Dotb item yet, or the moment is in the past"},
        502: {"description": "Dotb refused the schedule"},
    },
)
def schedule_vinted_listing(
    listing_id: int,
    payload: VintedListingScheduleRequest,
    db: DbSession,
    settings: SettingsDep,
    client: VintedClientDep,
) -> VintedListingScheduleResponse:
    """One item, one moment — planned by the pacer unless ``publish_at`` is given.

    ``publish: false`` creates the Vinted **draft** instead of queueing the publish. Either
    way this needs ``VINTED_WRITE_ENABLED`` **and** ``VINTED_DIRECT_PUBLISH_ENABLED``.
    """
    listing = listings.get_listing(db, listing_id)
    outcome = scheduling.schedule_publish(
        db,
        listing,
        client=client,
        settings=settings,
        publish=payload.publish,
        publish_at=payload.publish_at,
    )
    return _schedule_read(db, outcome)


@router.delete(
    "/vinted/listings/{listing_id}/schedule",
    response_model=VintedListingScheduleResponse,
    summary="Take a queued listing back off the queue: DELETE /items/{id}/schedule",
    responses={
        404: {"description": "Unknown listing id"},
        409: {"description": "Nothing is queued, or the publish gate is shut"},
        502: {"description": "Dotb refused the cancel"},
    },
)
def cancel_vinted_listing_schedule(
    listing_id: int,
    db: DbSession,
    settings: SettingsDep,
    client: VintedClientDep,
) -> VintedListingScheduleResponse:
    """The row lands at ``VINTED_DRAFT``: the item still exists on Vinted, so it is not
    editable again — only a fresh schedule is possible."""
    listing = listings.get_listing(db, listing_id)
    outcome = scheduling.cancel_scheduled_publish(
        db, listing, client=client, settings=settings
    )
    return _schedule_read(db, outcome)


@router.post(
    "/vinted/listings/schedule",
    response_model=VintedBulkScheduleResponse,
    summary="Queue a paced batch: POST /items/schedule (one Dotb call for N listings)",
    responses={
        404: {"description": "Unknown listing id"},
        409: {"description": "A listing is live or already queued, or the gate is shut"},
        422: {"description": "A listing has no Dotb item yet, or the batch is invalid"},
        502: {"description": "Dotb refused the batch (nothing was queued)"},
    },
)
def schedule_vinted_listings_bulk(
    payload: VintedBulkScheduleRequest,
    db: DbSession,
    settings: SettingsDep,
    client: VintedClientDep,
) -> VintedBulkScheduleResponse:
    """One moment per listing from the pacer, then **one** ``POST /items/schedule``.

    Every row is checked first, so one refused listing means no listing is queued.
    """
    rows = [listings.get_listing(db, listing_id) for listing_id in payload.listing_ids]
    outcome = scheduling.schedule_bulk_publish(
        db, rows, client=client, settings=settings, publish=payload.publish
    )
    return VintedBulkScheduleResponse(
        items=[_schedule_read(db, item) for item in outcome.items],
        scheduled=outcome.scheduled,
        publish=outcome.publish,
        dotb_calls=outcome.dotb_calls,
    )


@router.get(
    "/vinted/listing-settings",
    response_model=VintedListingSettingsRead,
    summary="The Vinted listing settings document (0 Dotb calls)",
)
def get_vinted_listing_settings(db: DbSession) -> VintedListingSettingsRead:
    document = listings.listing_settings(db)
    country = normalise_country(document.get("country")) or "GB"
    return VintedListingSettingsRead(
        document=document,
        max_photos=int(document.get("max_photos") or 20),
        title_max_chars=int(document.get("title_max_chars") or 100),
        description_max_chars=int(document.get("description_max_chars") or 2000),
        country=country,
        currency=document.get("currency") or currency_for_country(country),
    )


@router.put(
    "/vinted/listing-settings",
    response_model=VintedListingSettingsRead,
    summary="Update the Vinted listing settings (local only, 0 Dotb calls)",
    responses={422: {"description": "A value is out of range or the timezone is unknown"}},
)
def update_vinted_listing_settings(
    payload: VintedListingSettingsUpdate, db: DbSession
) -> VintedListingSettingsRead:
    changes = payload.model_dump(exclude_unset=True)
    listings.save_listing_settings(db, changes)
    db.commit()
    return get_vinted_listing_settings(db)


@router.get(
    "/vinted/selling-account",
    response_model=VintedSellingAccountListResponse,
    summary="The selling-account lock: which account drafts are created on (0 Dotb calls)",
)
def get_vinted_selling_account(db: DbSession) -> VintedSellingAccountListResponse:
    document = listings.listing_settings(db)
    accounts = listings.selling_accounts(db)
    configured = bool(document.get("selling_account_id")) or any(
        account.is_default_selling for account in accounts
    )
    country = normalise_country(document.get("country")) or "GB"
    return VintedSellingAccountListResponse(
        items=[VintedSellingAccountRead.model_validate(account) for account in accounts],
        configured=configured,
        selling_account_id=document.get("selling_account_id"),
        country=country,
        currency=document.get("currency") or currency_for_country(country),
    )


@router.put(
    "/vinted/selling-account",
    response_model=VintedSellingAccountListResponse,
    summary="Opt an account in (or out) as the selling account (0 Dotb calls)",
    responses={404: {"description": "Unknown Vinted account"}},
)
def update_vinted_selling_account(
    payload: VintedSellingAccountUpdate, db: DbSession
) -> VintedSellingAccountListResponse:
    """The only route that flips ``is_selling`` / ``is_default_selling`` — a sync never does."""
    listings.set_selling_account(
        db,
        payload.dotb_account_id,
        is_selling=payload.is_selling,
        is_default=payload.is_default,
    )
    db.commit()
    return get_vinted_selling_account(db)


# --------------------------------------------------------------------------- #
# Stage 2A — the taxonomy reads (cached one hour, so a form costs 1 call a day)
# --------------------------------------------------------------------------- #
def _taxonomy_country(db: DbSession, country: str | None) -> str:
    """The country a taxonomy read uses: the query's, normalised, else the listing document."""
    explicit = normalise_country(country)
    if explicit:
        return explicit
    document = listings.listing_settings(db)
    return normalise_country(document.get("country")) or "GB"


def _cached(hits_before: int) -> bool:
    """``True`` when the cache answered — the hit counter moved since ``hits_before``."""
    return taxonomy.TAXONOMY.hits > hits_before


@router.get(
    "/vinted/taxonomy/catalogs",
    response_model=VintedCatalogListResponse,
    summary="The Vinted catalog tree for a country (cached one hour)",
    responses={409: {"description": "The Dotb token lacks the catalogs scope"}},
)
def vinted_taxonomy_catalogs(
    db: DbSession,
    client: VintedClientDep,
    country: str | None = Query(default=None, description="ISO code; UK becomes GB"),
    depth: int = Query(default=taxonomy.DEFAULT_CATALOG_DEPTH, ge=1, le=6),
) -> VintedCatalogListResponse:
    resolved = _taxonomy_country(db, country)
    before = taxonomy.TAXONOMY.hits
    rows = taxonomy.TAXONOMY.catalogs(client, country=resolved, depth=depth)
    return VintedCatalogListResponse(
        country=resolved,
        cached=_cached(before),
        items=[VintedCatalogRead.model_validate(row) for row in rows],
    )


@router.get(
    "/vinted/taxonomy/catalogs/{catalog_id}/options",
    response_model=VintedCatalogOptionsResponse,
    summary="Conditions, sizes, attributes and parcel limits for a catalog (cached one hour)",
    responses={409: {"description": "The Dotb token lacks the catalogs scope"}},
)
def vinted_taxonomy_catalog_options(
    catalog_id: int,
    db: DbSession,
    client: VintedClientDep,
    country: str | None = Query(default=None, description="ISO code; UK becomes GB"),
) -> VintedCatalogOptionsResponse:
    resolved = _taxonomy_country(db, country)
    options = taxonomy.TAXONOMY.catalog_options(client, catalog_id, country=resolved)
    defaults: dict[str, Any] = {}
    default_package = default_package_size_id(options)
    if default_package is not None:
        defaults["package_size_id"] = default_package
    return VintedCatalogOptionsResponse(
        catalog_id=int(catalog_id),
        country=resolved,
        conditions=list(options.get("conditions") or []),
        sizes=list(options.get("sizes") or []),
        package_sizes=list(options.get("package_sizes") or []),
        item_attributes=list(options.get("item_attributes") or []),
        parcel_measurements=options.get("parcel_measurements"),
        defaults=defaults,
    )


@router.get(
    "/vinted/taxonomy/brands",
    response_model=VintedBrandListResponse,
    summary="Search Vinted brands (cached one hour; a blank query costs nothing)",
    responses={409: {"description": "The Dotb token lacks the catalogs scope"}},
)
def vinted_taxonomy_brands(
    client: VintedClientDep,
    q: str = Query(default="", description="Brand name fragment"),
    limit: int = Query(default=25, ge=1, le=50),
) -> VintedBrandListResponse:
    before = taxonomy.TAXONOMY.hits
    rows = taxonomy.TAXONOMY.brands(client, q, limit=limit)
    return VintedBrandListResponse(
        q=" ".join((q or "").split()),
        cached=_cached(before),
        items=[VintedBrandRead.model_validate(row) for row in rows],
    )


@router.get(
    "/vinted/taxonomy/colors",
    response_model=VintedColorListResponse,
    summary="Every Vinted color for a country (cached one hour)",
    responses={409: {"description": "The Dotb token lacks the catalogs scope"}},
)
def vinted_taxonomy_colors(
    db: DbSession,
    client: VintedClientDep,
    country: str | None = Query(default=None, description="ISO code; UK becomes GB"),
) -> VintedColorListResponse:
    resolved = _taxonomy_country(db, country)
    before = taxonomy.TAXONOMY.hits
    rows = taxonomy.TAXONOMY.colors(client, country=resolved)
    return VintedColorListResponse(
        country=resolved,
        cached=_cached(before),
        items=[VintedColorRead.model_validate(row) for row in rows],
    )


__all__ = ["router"]

