"""Aggregated API router mounted at ``/api/v1``."""

from __future__ import annotations

from fastapi import APIRouter

from app.api.v1 import (
    ai,
    backups,
    dispatch,
    ebay,
    finances,
    health,
    ingest,
    inventory,
    marketing,
    media,
    pricing,
    products,
    publish,
    settings,
    skus,
    vinted,
    webhooks,
    xero,
)

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(skus.router)
api_router.include_router(ingest.router)
api_router.include_router(media.router)
api_router.include_router(products.router)
#: Phase 2 stubs (``/ebay/notifications``, ``/listings``) stay 501 until Phase 2.
api_router.include_router(webhooks.router)
api_router.include_router(ai.router)
api_router.include_router(ebay.router)
api_router.include_router(publish.router)
api_router.include_router(inventory.router)
api_router.include_router(dispatch.router)
api_router.include_router(settings.router)
api_router.include_router(pricing.router)
api_router.include_router(marketing.router)
api_router.include_router(finances.router)
api_router.include_router(backups.router)
api_router.include_router(vinted.router)
api_router.include_router(xero.router)

__all__ = ["api_router"]
