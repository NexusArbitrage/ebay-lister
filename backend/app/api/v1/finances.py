"""eBay Finances endpoints — sync payouts/fees, then report with zero further calls.

Call costs are the contract:

* ``POST /finances/sync/estimate`` — **0 calls**: prices the sync (3 calls minimum) and counts
  what is already cached;
* ``POST /finances/sync`` — **3+ calls** (1 payouts page, 1 transactions page, 1 funds
  summary, +1 per extra page), always reporting ``ebay_calls``; a repeat within
  :data:`app.services.finances_service.MIN_SYNC_INTERVAL_SECONDS` is skipped unless
  ``force=true``;
* ``GET /finances/summary``, ``GET /finances/payouts``, ``GET /finances/payouts/{id}`` and
  ``GET /finances/payouts/{id}/export.csv`` — **0 calls**, served from the local mirror;
* ``GET /finances/payouts/{id}?refresh=true`` — **exactly 1 call** (``getPayout``).

Failures are typed: a refresh token without ``sell.finances`` is 409
``FINANCES_SCOPE_MISSING`` (refused before any call when the exchange already proved it), a
missing/invalid UK/EU RFC 9421 digital signature is 409 ``EBAY_DIGITAL_SIGNATURE_REQUIRED``,
and a marketplace Finances does not serve is 422 ``FINANCES_MARKETPLACE_UNSUPPORTED``.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Response

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.schemas.finances import (
    BreakdownRead,
    FundsSummaryRead,
    PayoutDetailResponse,
    PayoutListResponse,
    PayoutRead,
    PayoutRowRead,
    SummaryResponse,
    SyncEstimateRead,
    SyncEstimateRequest,
    SyncRequest,
    SyncResponse,
    TransactionRead,
)
from app.schemas.xero import XeroDocumentRead, XeroLineRead, XeroPayoutStateRead
from app.services import finances_service, xero_service

router = APIRouter(tags=["finances"])


def _row(view: finances_service.PayoutRowView) -> PayoutRowRead:
    return PayoutRowRead(
        payout=PayoutRead.model_validate(view.payout),
        breakdown=BreakdownRead.model_validate(view.breakdown),
    )


def _estimate(estimate: finances_service.SyncEstimate) -> SyncEstimateRead:
    return SyncEstimateRead(
        marketplace_id=estimate.marketplace_id,
        window_start=estimate.window_start,
        window_end=estimate.window_end,
        window_days=estimate.window_days,
        estimated_calls=estimate.estimated_calls,
        local_payouts=estimate.local_payouts,
        local_transactions=estimate.local_transactions,
        last_synced_at=estimate.last_synced_at,
        status=estimate.status,
        funds_summary_fetched_at=estimate.funds_summary_fetched_at,
        finances_scope=estimate.finances_scope,
    )


def _xero_state(view: xero_service.PayoutXeroState) -> XeroPayoutStateRead:
    return XeroPayoutStateRead(
        configured=view.configured,
        push_enabled=view.push_enabled,
        push_ready=view.push_ready,
        push_status=view.push_status,
        connected=view.connected,
        tenant_name=view.tenant_name,
        mapping_verified=view.mapping_verified,
        cogs_configured=view.cogs_configured,
        documents=[
            XeroDocumentRead(
                doc_type=doc.doc_type,  # type: ignore[arg-type]
                part=doc.part,
                status=doc.status,  # type: ignore[arg-type]
                date=doc.date,
                reference=doc.reference,
                total_cents=doc.total_cents,
                currency=doc.currency,
                payload=dict(doc.payload),
                lines=[XeroLineRead(**line) for line in doc.lines],
                xero_status=doc.xero_status,
                xero_document_id=doc.xero_document_id,
                xero_number=doc.xero_number,
                idempotency_key=doc.idempotency_key,
                error=doc.error,
                attempt_count=doc.attempt_count,
                pushed_at=doc.pushed_at,
                attachment_name=doc.attachment_name,
                attachment_uploaded_at=doc.attachment_uploaded_at,
                stored=doc.stored,
            )
            for doc in view.documents
        ],
    )


def _funds(view: finances_service.FundsSummary) -> FundsSummaryRead:
    return FundsSummaryRead(
        available_cents=view.available_cents,
        processing_cents=view.processing_cents,
        on_hold_cents=view.on_hold_cents,
        currency=view.currency,
        fetched_at=view.fetched_at,
        raw_present=view.raw_present,
    )


@router.post(
    "/finances/sync/estimate",
    response_model=SyncEstimateRead,
    summary="Price a finances sync before spending it (0 eBay calls)",
)
def estimate_sync(
    payload: SyncEstimateRequest, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> SyncEstimateRead:
    """Local counts plus the minimum call cost — never exchanges a token."""
    return _estimate(
        finances_service.estimate_sync(db, days=payload.days, settings=settings, client=client)
    )


@router.post(
    "/finances/sync",
    response_model=SyncResponse,
    summary="Fetch payouts, transactions and fees into the mirror (3+ eBay calls)",
    responses={
        409: {"description": "Missing sell.finances scope or RFC 9421 digital signature"},
        422: {"description": "Unsupported marketplace or invalid window"},
    },
)
def sync_finances(
    payload: SyncRequest, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> SyncResponse:
    """Run the sync, commit it and report the calls it spent."""
    result = finances_service.run_sync(
        db, client, settings=settings, days=payload.days, force=payload.force
    )
    db.commit()
    return SyncResponse(
        marketplace_id=result.marketplace_id,
        window_start=result.window_start,
        window_end=result.window_end,
        status=result.status,  # type: ignore[arg-type]
        skipped=result.skipped,
        run_id=result.run_id,
        payouts_fetched=result.payouts_fetched,
        payouts_upserted=result.payouts_upserted,
        transactions_fetched=result.transactions_fetched,
        transactions_upserted=result.transactions_upserted,
        fees_recorded=result.fees_recorded,
        reconciled_payouts=result.reconciled_payouts,
        unreconciled_payouts=result.unreconciled_payouts,
        unmatched_transactions=result.unmatched_transactions,
        ebay_calls=result.ebay_calls,
        funds_summary_fetched=result.funds_summary_fetched,
        errors=result.errors,
        started_at=result.started_at,
        finished_at=result.finished_at,
    )


@router.get(
    "/finances/summary",
    response_model=SummaryResponse,
    summary="Portfolio totals, VAT, COGS and cached funds (0 eBay calls)",
)
def finance_summary(
    db: DbSession,
    settings: SettingsDep,
    days: int | None = Query(default=None, ge=1),
) -> SummaryResponse:
    view = finances_service.summary(db, days=days, settings=settings)
    return SummaryResponse(
        marketplace_id=view.marketplace_id,
        window_start=view.window_start,
        window_end=view.window_end,
        window_days=view.window_days,
        currency=view.currency,
        payouts_count=view.payouts_count,
        payout_total_cents=view.payout_total_cents,
        gross_sales_cents=view.gross_sales_cents,
        refunds_cents=view.refunds_cents,
        shipping_labels_cents=view.shipping_labels_cents,
        other_charges_cents=view.other_charges_cents,
        selling_fees_cents=view.selling_fees_cents,
        ad_fees_cents=view.ad_fees_cents,
        other_fees_cents=view.other_fees_cents,
        total_fees_cents=view.total_fees_cents,
        ebay_collected_tax_cents=view.ebay_collected_tax_cents,
        reconciled_payouts=view.reconciled_payouts,
        unreconciled_payouts=view.unreconciled_payouts,
        matched_cogs_cents=view.matched_cogs_cents,
        missing_cogs_orders=view.missing_cogs_orders,
        profit_cogs_complete=view.profit_cogs_complete,
        vat_scheme=view.vat_scheme,  # type: ignore[arg-type]
        seller_output_vat_cents=view.seller_output_vat_cents,
        fee_input_vat_cents=view.fee_input_vat_cents,
        net_payout_after_shipping_cents=view.net_payout_after_shipping_cents,
        realized_net_profit_cents=view.realized_net_profit_cents,
        mixed_currencies=list(view.mixed_currencies),
        funds=_funds(view.funds),
        last_synced_at=view.last_synced_at,
        warnings=list(view.warnings),
    )


@router.get(
    "/finances/payouts",
    response_model=PayoutListResponse,
    summary="Synced payouts with their fee breakdowns (0 eBay calls)",
)
def list_payouts(
    db: DbSession,
    days: int | None = Query(default=None, ge=1),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> PayoutListResponse:
    page = finances_service.list_payouts(db, days=days, limit=limit, offset=offset)
    return PayoutListResponse(
        items=[_row(item) for item in page.items],
        total=page.total,
        limit=page.limit,
        offset=page.offset,
    )


@router.get(
    "/finances/payouts/{payout_id}",
    response_model=PayoutDetailResponse,
    summary="One payout's breakdown and transactions (0 calls; refresh=true spends 1)",
    responses={
        404: {"description": "Unknown payout id (run a sync first)"},
        409: {
            "description": (
                "Missing sell.finances scope or RFC 9421 digital signature (refresh only)"
            )
        },
    },
)
def payout_detail(
    payout_id: str,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    refresh: bool = Query(default=False),
) -> PayoutDetailResponse:
    detail = finances_service.payout_detail(
        db, payout_id, refresh=refresh, client=client, settings=settings
    )
    if detail.refreshed:
        db.commit()
    return PayoutDetailResponse(
        payout=PayoutRead.model_validate(detail.view.payout),
        breakdown=BreakdownRead.model_validate(detail.view.breakdown),
        transactions=[TransactionRead.model_validate(tx) for tx in detail.transactions],
        ebay_calls=detail.ebay_calls,
        refreshed=detail.refreshed,
        xero=_xero_state(
            xero_service.payout_xero_state(db, detail.view.payout.payout_id, settings)
        ),
    )


@router.get(
    "/finances/payouts/{payout_id}/export.csv",
    summary="Download one payout's transactions as CSV (0 eBay calls)",
    responses={200: {"content": {"text/csv": {}}}},
)
def export_payout_csv(payout_id: str, db: DbSession) -> Response:
    content = finances_service.export_csv(db, payout_id)
    return Response(
        content=content,
        media_type="text/csv",
        headers={
            "Content-Disposition": f'attachment; filename="ebay-payout-{payout_id}.csv"'
        },
    )


__all__ = ["router"]
