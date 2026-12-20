"""Xero endpoints — manual-only, dormant by default.

Call costs are the contract:

* ``GET /xero/status``, ``GET /xero/authorize``, ``DELETE /xero/connection`` and
  ``POST /finances/payouts/{id}/xero/{preview,stage}`` — **0 Xero calls**;
* ``GET /xero/accounts`` — **2 calls** (``GET /Accounts`` + ``GET /TaxRates``), only ever
  from the explicit verify/load button on the Settings page;
* ``POST /finances/payouts/{id}/xero/push`` — the only write path. Refused with a typed
  409/422 while ``XERO_PUSH_ENABLED=false``, no organisation is connected, the mapping is not
  verified, the payout does not reconcile, the plan is blocked, or Xero already has a live
  document for the payout. Reports ``xero_calls``;
* ``POST /finances/payouts/{id}/xero/attach-csv`` — retries just the CSV attachment (1 call).

No route here (and no service it calls) ever issues ``GET /Journals``.
"""

from __future__ import annotations

import html
from dataclasses import asdict

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

from app.api.deps import DbSession, SettingsDep, XeroClientDep
from app.core.config import Settings
from app.core.exceptions import ValidationAppError
from app.schemas.xero import (
    XeroAccountRead,
    XeroAccountsResponse,
    XeroAuthorizeResponse,
    XeroDocumentRead,
    XeroKindRequest,
    XeroLineRead,
    XeroMapping,
    XeroPreviewResponse,
    XeroPushResponse,
    XeroSlotCheckRead,
    XeroStatusResponse,
    XeroTaxRateRead,
    XeroUnlinkResponse,
)
from app.services import xero_service

router = APIRouter(tags=["xero"])


def _document(view: xero_service.DocumentView) -> XeroDocumentRead:
    return XeroDocumentRead(
        doc_type=view.doc_type,  # type: ignore[arg-type]
        part=view.part,
        status=view.status,  # type: ignore[arg-type]
        date=view.date,
        reference=view.reference,
        total_cents=view.total_cents,
        currency=view.currency,
        payload=dict(view.payload),
        lines=[XeroLineRead(**line) for line in view.lines],
        xero_status=view.xero_status,
        xero_document_id=view.xero_document_id,
        xero_number=view.xero_number,
        idempotency_key=view.idempotency_key,
        error=view.error,
        attempt_count=view.attempt_count,
        pushed_at=view.pushed_at,
        attachment_name=view.attachment_name,
        attachment_uploaded_at=view.attachment_uploaded_at,
        stored=view.stored,
    )


def _push(result: xero_service.PushResult) -> XeroPushResponse:
    return XeroPushResponse(
        payout_id=result.payout_id,
        kind=result.kind,  # type: ignore[arg-type]
        documents=[_document(doc) for doc in result.documents],
        warnings=list(result.warnings),
        xero_calls=result.xero_calls,
        pushed=result.pushed,
    )


def _callback_page(tenant_name: str | None, settings: Settings) -> str:
    name = html.escape(tenant_name or "Your organisation")
    target = settings.cors_origin_list[0].rstrip("/") if settings.cors_origin_list else ""
    link = (
        f'<p><a href="{html.escape(target)}/settings">Back to Settings</a></p>' if target else ""
    )
    return (
        '<!doctype html><html><head><meta charset="utf-8"><title>Xero connected</title>'
        '</head><body style="font-family: system-ui, sans-serif; padding: 2rem;">'
        "<h1>Xero connected</h1>"
        f"<p>{name} is now linked. You can close this tab and return to ebay-lister.</p>"
        f"{link}</body></html>"
    )


@router.get(
    "/xero/status",
    response_model=XeroStatusResponse,
    summary="Xero configuration, connection and LMB40-LMB49 mapping (0 Xero calls)",
)
def xero_status(db: DbSession, settings: SettingsDep) -> XeroStatusResponse:
    """Everything the Settings card and the payout drawer show — never a network call."""
    view = xero_service.status(db, settings)
    return XeroStatusResponse(
        configured=view.configured,
        push_enabled=view.push_enabled,
        push_ready=view.push_ready,
        push_status=view.push_status,
        connected=view.connected,
        tenant_id=view.tenant_id,
        tenant_name=view.tenant_name,
        connected_at=view.connected_at,
        token_expires_at=view.token_expires_at,
        last_refreshed_at=view.last_refreshed_at,
        last_error=view.last_error,
        scopes=list(view.scopes),
        mapping_verified=view.mapping_verified,
        mapping=XeroMapping.model_validate(view.mapping),
    )


@router.get(
    "/xero/authorize",
    response_model=XeroAuthorizeResponse,
    summary="Build the Xero login URL for the Connect button (0 Xero calls)",
    responses={422: {"description": "XERO_CLIENT_ID / XERO_CLIENT_SECRET are blank"}},
)
def xero_authorize(settings: SettingsDep) -> XeroAuthorizeResponse:
    url, state = xero_service.authorize(settings)
    return XeroAuthorizeResponse(authorize_url=url, state=state)


@router.get(
    "/xero/callback",
    response_class=HTMLResponse,
    summary="OAuth redirect target: check state, exchange the code and store the tenant",
    responses={422: {"description": "Missing/expired state or a declined consent"}},
)
def xero_callback(
    db: DbSession,
    settings: SettingsDep,
    client: XeroClientDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> HTMLResponse:
    """The browser lands here from Xero; on success it sees a small 'connected' page."""
    if error:
        raise ValidationAppError(
            f"Xero declined the connection: {error}",
            code="XERO_CONSENT_DENIED",
            details={"error": error},
        )
    connection = xero_service.handle_callback(
        db, settings, client, code=code or "", state=state
    )
    db.commit()
    return HTMLResponse(content=_callback_page(connection.tenant_name, settings))


@router.delete(
    "/xero/connection",
    response_model=XeroUnlinkResponse,
    summary="Forget the linked Xero organisation (local only, 0 Xero calls)",
)
def xero_unlink(db: DbSession) -> XeroUnlinkResponse:
    removed = xero_service.unlink(db)
    db.commit()
    return XeroUnlinkResponse(removed=removed)


@router.get(
    "/xero/accounts",
    response_model=XeroAccountsResponse,
    summary="Load the chart of accounts + tax rates and check every mapping slot (2 Xero calls)",
    responses={
        409: {"description": "Not connected to Xero"},
        422: {"description": "Xero credentials are not configured"},
    },
)
def xero_accounts(
    db: DbSession, settings: SettingsDep, client: XeroClientDep
) -> XeroAccountsResponse:
    check = xero_service.accounts_check(db, settings, client)
    return XeroAccountsResponse(
        accounts=[XeroAccountRead(**account) for account in check.accounts],
        tax_rates=[XeroTaxRateRead(**rate) for rate in check.tax_rates],
        slots=[XeroSlotCheckRead(**asdict(slot)) for slot in check.slots],
        missing=list(check.missing),
        xero_calls=check.xero_calls,
    )


@router.post(
    "/finances/payouts/{payout_id}/xero/preview",
    response_model=XeroPreviewResponse,
    summary="The exact Xero documents a push would send (0 Xero calls)",
    responses={404: {"description": "Unknown payout id (run a finances sync first)"}},
)
def xero_preview(
    payout_id: str,
    db: DbSession,
    settings: SettingsDep,
    payload: XeroKindRequest | None = None,
) -> XeroPreviewResponse:
    """Pure planning: dates, references, line items, warnings and blocking reasons."""
    kind = payload.kind if payload is not None else "payout"
    view = xero_service.preview(db, payout_id, settings, kind=kind)
    return XeroPreviewResponse(
        payout_id=view.payout_id,
        kind=view.kind,  # type: ignore[arg-type]
        documents=[_document(doc) for doc in view.documents],
        warnings=list(view.warnings),
        blocked=list(view.blocked),
        payout_amount_cents=view.payout_amount_cents,
        currency=view.currency,
        reconciled=view.reconciled,
    )


@router.post(
    "/finances/payouts/{payout_id}/xero/stage",
    response_model=XeroPushResponse,
    summary="Save the planned payload(s) locally (0 Xero calls)",
    responses={
        404: {"description": "Unknown payout id"},
        409: {"description": "The plan is blocked or the payout was already pushed"},
        422: {"description": "Xero credentials are not configured"},
    },
)
def xero_stage(
    payout_id: str,
    db: DbSession,
    settings: SettingsDep,
    payload: XeroKindRequest | None = None,
) -> XeroPushResponse:
    kind = payload.kind if payload is not None else "payout"
    result = xero_service.stage(db, payout_id, settings, kind=kind)
    db.commit()
    return _push(result)


@router.post(
    "/finances/payouts/{payout_id}/xero/push",
    response_model=XeroPushResponse,
    summary="Push the payout's invoice/bill (and CSV) to Xero — the only write path",
    responses={
        404: {"description": "Unknown payout id"},
        409: {
            "description": (
                "Push disabled, not connected, mapping not verified, payout not reconciled, "
                "plan blocked, a local document already pushed, or a live duplicate in Xero"
            )
        },
        422: {"description": "Xero credentials are not configured"},
        502: {"description": "Xero returned an error response"},
    },
)
def xero_push(
    payout_id: str,
    db: DbSession,
    settings: SettingsDep,
    client: XeroClientDep,
    payload: XeroKindRequest | None = None,
) -> XeroPushResponse:
    kind = payload.kind if payload is not None else "payout"
    result = xero_service.push(db, payout_id, settings, client, kind=kind)
    db.commit()
    return _push(result)


@router.post(
    "/finances/payouts/{payout_id}/xero/attach-csv",
    response_model=XeroPushResponse,
    summary="Retry the reconciled CSV attachment for an invoice Xero already holds (1 call)",
    responses={
        404: {"description": "No Xero invoice/bill exists for that payout yet"},
        409: {"description": "Push disabled, not connected or mapping not verified"},
    },
)
def xero_attach_csv(
    payout_id: str,
    db: DbSession,
    settings: SettingsDep,
    client: XeroClientDep,
) -> XeroPushResponse:
    result = xero_service.attach_csv(db, payout_id, settings, client)
    db.commit()
    return _push(result)


__all__ = ["router"]
