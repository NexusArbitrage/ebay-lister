"""Phase 2 placeholders.

Both routes exist now so the API surface is stable: the frontend and the eBay developer
console can already point at them, and they fail loudly with ``501 NOT_IMPLEMENTED``
instead of ``404``. ``ebay_notifications`` / ``product_listings`` tables are already
migrated, so switching these on later is a code change only, never a schema change.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.core.exceptions import NotImplementedYetError

router = APIRouter(tags=["phase-2-stubs"])


@router.post(
    "/ebay/notifications",
    summary="eBay Marketplace Account Deletion / notification receiver (Phase 2)",
    responses={501: {"description": "Not implemented until Phase 2"}},
)
def receive_ebay_notification() -> None:
    raise NotImplementedYetError(
        "eBay notification handling arrives in Phase 2. "
        "The ebay_notifications table is already migrated."
    )


@router.get(
    "/listings",
    summary="Active eBay listings sync (Phase 2)",
    responses={501: {"description": "Not implemented until Phase 2"}},
)
def list_ebay_listings() -> None:
    raise NotImplementedYetError(
        "Listing sync arrives in Phase 2. Use /stats for local counters today."
    )
