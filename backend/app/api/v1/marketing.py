"""Promoted Listings endpoints — campaign link and counted ad management (P6).

The cost model is the whole point of this module:

* ``GET /marketing/campaign`` and ``PUT /marketing/campaign`` read/write the local
  ``app_settings['ebay.promoted_listings']`` row — **0 eBay calls**;
* ``POST /marketing/campaign/verify`` is exactly **1 call** (``getCampaign``) and
  ``POST /marketing/campaign/ensure`` is **1–3 calls** (verify stored → find by name → create);
* ``POST /marketing/ads/sync`` reads ads back and ``POST /marketing/ads`` applies/removes them,
  each ``⌈N / 25⌉`` calls and each reporting ``ebay_calls`` in the response.

Per-product refusals are rows in the batch ledger, exactly like ``/products/postage-preset`` and
``/products/approve-batch``: one item that cannot be advertised never fails the batch. Request
level guardrails are typed: no linked campaign → 409 ``AD_CAMPAIGN_NOT_CONFIGURED``, a refresh
token without ``sell.marketing`` → 409 ``MARKETING_SCOPE_MISSING``.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.core.exceptions import ValidationAppError
from app.schemas.marketing import (
    AdBatchRequest,
    AdBatchResponse,
    AdBatchRow,
    AdTargetRequest,
    CampaignEnsureRequest,
    CampaignMutationResponse,
    CampaignVerifyRequest,
    PromotedListingsRead,
    PromotedListingsUpdate,
)
from app.services import settings_service
from app.services.ebay import marketing

router = APIRouter(tags=["marketing"])


def _read(document: dict[str, object]) -> PromotedListingsRead:
    return PromotedListingsRead(**document)  # type: ignore[arg-type]


def _batch(outcome: marketing.AdBatchOutcome) -> AdBatchResponse:
    return AdBatchResponse(
        action=outcome.action,
        campaign_id=outcome.campaign_id or None,
        total=outcome.total,
        succeeded=outcome.succeeded,
        skipped=outcome.skipped,
        failed=outcome.failed,
        ebay_calls=outcome.ebay_calls,
        results=[
            AdBatchRow(
                product_id=row.product_id,
                sku_code=row.sku_code,
                outcome=row.outcome,
                code=row.code,
                message=row.message,
                ad_id=row.ad_id,
                ad_rate_pct=row.ad_rate_pct,
                ad_status=row.ad_status,
            )
            for row in outcome.results
        ],
    )


@router.get(
    "/marketing/campaign",
    response_model=PromotedListingsRead,
    summary="The Promoted Listings campaign link and auto-advertise switch (0 eBay calls)",
)
def read_campaign(db: DbSession) -> PromotedListingsRead:
    """The stored document, normalised — reading it never exchanges a token."""
    return _read(marketing.promoted_listings(db))


@router.put(
    "/marketing/campaign",
    response_model=PromotedListingsRead,
    summary="Save the campaign link, name or auto-advertise switch (0 eBay calls)",
    responses={
        422: {"description": "A malformed campaign id or a blank campaign name"},
    },
)
def update_campaign(
    payload: PromotedListingsUpdate, db: DbSession, settings: SettingsDep
) -> PromotedListingsRead:
    """Local settings only. Changing the campaign id clears its verification stamp.

    Saving a campaign id does not prove it exists — use ``POST /marketing/campaign/verify``
    (1 call) or ``/ensure``. ``auto_advertise`` is what gates the post-publish ad stage.
    """
    stored = marketing.promoted_listings(db)
    updated = dict(stored)
    if payload.campaign_id is not None:
        new_id = payload.campaign_id.strip()
        if new_id:
            error = marketing.campaign_id_error(new_id)
            if error is not None:
                raise ValidationAppError(
                    "That campaign id cannot be used.",
                    code="INVALID_CAMPAIGN_ID",
                    details={"fields": {"campaign_id": error}},
                )
        if new_id != stored["campaign_id"]:
            updated["campaign_status"] = None
            updated["verified_at"] = None
        updated["campaign_id"] = new_id
        if new_id:
            updated["marketplace_id"] = settings.ebay_marketplace_id
    if payload.campaign_name is not None:
        name = payload.campaign_name.strip()
        if not name:
            raise ValidationAppError(
                "The campaign name cannot be blank.",
                code="INVALID_CAMPAIGN_NAME",
                details={"fields": {"campaign_name": "Enter a campaign name."}},
            )
        updated["campaign_name"] = name
    if payload.auto_advertise is not None:
        updated["auto_advertise"] = payload.auto_advertise
    saved = marketing.normalise_promoted_listings(updated)
    settings_service.set_value(
        db,
        marketing.PROMOTED_LISTINGS_KEY,
        saved,
        description=marketing.PROMOTED_LISTINGS_DESCRIPTION,
    )
    db.commit()
    return _read(saved)


@router.post(
    "/marketing/campaign/ensure",
    response_model=CampaignMutationResponse,
    summary="Verify, find or create the Promoted Listings campaign (1–3 eBay calls)",
    responses={
        409: {"description": "No campaign found (create=false) or the marketing scope is missing"},
    },
)
def ensure_campaign(
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    payload: CampaignEnsureRequest | None = None,
) -> CampaignMutationResponse:
    """Make a working campaign link exist: verify stored → find by name → create if allowed.

    ``create=false`` never creates a campaign at eBay; an unlinked account then gets a 409
    naming the campaign to create by hand.
    """
    body = payload or CampaignEnsureRequest()
    outcome = marketing.ensure_campaign(
        db,
        client,
        settings=settings,
        create=body.create,
        campaign_name=body.campaign_name,
    )
    db.commit()
    return CampaignMutationResponse(
        campaign=_read(outcome.document),
        created=outcome.created,
        verified=outcome.verified,
        ebay_calls=outcome.ebay_calls,
    )


@router.post(
    "/marketing/campaign/verify",
    response_model=CampaignMutationResponse,
    summary="Confirm a campaign exists at eBay (exactly 1 eBay call)",
    responses={409: {"description": "No campaign id set, or eBay has no such campaign"}},
)
def verify_campaign(
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    payload: CampaignVerifyRequest | None = None,
) -> CampaignMutationResponse:
    """Read the campaign (or the one in the body) and store its status and verified stamp."""
    body = payload or CampaignVerifyRequest()
    outcome = marketing.verify_campaign(
        db, client, settings=settings, campaign_id=body.campaign_id
    )
    db.commit()
    return CampaignMutationResponse(
        campaign=_read(outcome.document),
        created=False,
        verified=outcome.verified,
        ebay_calls=outcome.ebay_calls,
    )


@router.post(
    "/marketing/ads/sync",
    response_model=AdBatchResponse,
    summary="Read the ads behind these listings from eBay (⌈N/25⌉ eBay calls)",
    responses={
        409: {"description": "No linked campaign, or the marketing scope is missing"},
    },
)
def sync_ads(
    payload: AdTargetRequest, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> AdBatchResponse:
    """Mirror eBay's ad state (``adId`` / bid % / status) onto each product's listing row."""
    outcome = marketing.sync_ads(
        db, client, settings=settings, product_ids=payload.product_ids
    )
    db.commit()
    return _batch(outcome)


@router.post(
    "/marketing/ads",
    response_model=AdBatchResponse,
    summary="Apply or remove Promoted Listings ads (⌈N/25⌉ eBay calls)",
    responses={
        409: {"description": "No linked campaign, or the marketing scope is missing"},
    },
)
def change_ads(
    payload: AdBatchRequest, db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> AdBatchResponse:
    """Apply the resolved rate to each eligible listing, or remove its ad.

    ``APPLY`` skips items with no listing, no 2%+ rate and an explicit 0 opt-out; ``REMOVE``
    skips items with no ad on record. Locked statuses (publishing/sold/ended/archived) are
    skipped per row, so the rest of the batch still applies.
    """
    if payload.action == "REMOVE":
        outcome = marketing.remove_ads_for_products(
            db, client, settings=settings, product_ids=payload.product_ids
        )
    else:
        outcome = marketing.apply_ads(
            db, client, settings=settings, product_ids=payload.product_ids
        )
    db.commit()
    return _batch(outcome)


__all__ = ["router"]

