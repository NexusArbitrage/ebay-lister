"""Two-way Seller Hub sync schemas — estimate, audit runs and change rows.

Mirrors :mod:`app.services.inventory_sync` and :mod:`app.services.sync_changes`: the 0-call
estimate, the ``inventory_sync_runs`` audit trail and the open/resolved change ledger the UI
renders under the table and in the drawer.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import (
    SyncChangeKind,
    SyncChangeResolution,
    SyncRunStatus,
    SyncScope,
    SyncTrigger,
)
from app.schemas.common import UtcDatetime


class SyncSkipRead(BaseModel):
    """One product a sync skipped before spending a call, and the code explaining why."""

    product_id: int
    sku_code: str = ""
    code: str
    message: str = ""


class InventorySyncRequest(BaseModel):
    """Body of ``POST /inventory/sync`` (every field optional for back-compat).

    ``product_ids`` selects up to 25 rows instead of the catalogue; ``include_untracked`` adds
    offer lookups for eBay-only SKUs; ``include_orders=False`` skips the orders page (the UI
    passes ``false`` for row and selected sync, so those cost 2 calls per listing, not 3).
    """

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] | None = Field(
        default=None, description="Sync these products only (at most 25)"
    )
    include_untracked: bool = Field(
        default=False, description="Also look up offers for eBay-only SKUs"
    )
    include_orders: bool = Field(
        default=True, description="Read the orders feed for units sold and dispatch picks"
    )


class InventorySyncEstimateItem(BaseModel):
    """One product in the 0-call sync estimate."""

    product_id: int
    sku_code: str = ""
    title: str | None = None
    eligible: bool = False
    code: str | None = None
    message: str | None = None
    calls: int = 0


class InventorySyncEstimate(BaseModel):
    """Result of ``POST /inventory/sync/estimate`` — **0 eBay calls**."""

    marketplace_id: str
    scope: SyncScope
    include_untracked: bool = False
    include_orders: bool = True
    items: list[InventorySyncEstimateItem] = Field(default_factory=list)
    eligible: int = 0
    skipped: int = 0
    inventory_calls: int = 0
    offer_lookups: int = 0
    orders_calls: int = 0
    #: Upper bound on the per-order label follow-ups (capped by ``EBAY_LABEL_DETAIL_MAX_CALLS``).
    label_calls: int = 0
    ebay_calls: int = 0


class SyncRunRead(BaseModel):
    """One ``inventory_sync_runs`` audit row."""

    id: int
    scope: SyncScope
    triggered_by: SyncTrigger
    status: SyncRunStatus
    marketplace_id: str
    product_id: int | None = None
    requested_ids: list[int] | None = None
    products_scanned: int = 0
    products_updated: int = 0
    listings_updated: int = 0
    skipped: int = 0
    conflicts: int = 0
    drift_detected: int = 0
    missing_listings: int = 0
    changes_recorded: int = 0
    ebay_calls: int = 0
    orders_error: str | None = None
    errors: list[str] = Field(default_factory=list)
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None

    @classmethod
    def from_run(cls, run: Any) -> SyncRunRead:
        return cls(
            id=int(run.id),
            scope=run.scope,
            triggered_by=run.triggered_by,
            status=run.status,
            marketplace_id=run.marketplace_id,
            product_id=run.product_id,
            requested_ids=list(run.requested_ids) if run.requested_ids else None,
            products_scanned=int(run.products_scanned or 0),
            products_updated=int(run.products_updated or 0),
            listings_updated=int(run.listings_updated or 0),
            skipped=int(run.skipped or 0),
            conflicts=int(run.conflicts or 0),
            drift_detected=int(run.drift_detected or 0),
            missing_listings=int(run.missing_listings or 0),
            changes_recorded=int(run.changes_recorded or 0),
            ebay_calls=int(run.ebay_calls or 0),
            orders_error=run.orders_error,
            errors=[str(error) for error in (run.errors or [])],
            started_at=run.started_at,
            finished_at=run.finished_at,
        )


class SyncRunPage(BaseModel):
    """``GET /inventory/sync/runs`` — newest first."""

    items: list[SyncRunRead] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 20


class SyncChangeRead(BaseModel):
    """One ``listing_sync_changes`` row (open when ``resolution == CONFLICT``)."""

    id: int
    sync_run_id: int | None = None
    product_id: int
    listing_id: int | None = None
    kind: SyncChangeKind
    field: str | None = None
    ebay_value: Any = None
    local_value: Any = None
    resolution: SyncChangeResolution
    message: str | None = None
    resolved_at: UtcDatetime | None = None
    created_at: UtcDatetime
    updated_at: UtcDatetime

    @classmethod
    def from_change(cls, change: Any) -> SyncChangeRead:
        return cls(
            id=int(change.id),
            sync_run_id=change.sync_run_id,
            product_id=int(change.product_id),
            listing_id=change.listing_id,
            kind=change.kind,
            field=change.field,
            ebay_value=change.ebay_value,
            local_value=change.local_value,
            resolution=change.resolution,
            message=change.message,
            resolved_at=change.resolved_at,
            created_at=change.created_at,
            updated_at=change.updated_at,
        )


class SyncChangeList(BaseModel):
    """``GET /inventory/{product_id}/changes``."""

    items: list[SyncChangeRead] = Field(default_factory=list)
    total: int = 0
    open_count: int = 0


class SyncChangeResolveRequest(BaseModel):
    """Body of ``POST /inventory/changes/{change_id}/resolve``."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["ACKNOWLEDGE", "PULL_LOCALLY", "PUSH_LOCAL", "MARK_ENDED"]


class SyncRunDetail(SyncRunRead):
    """``GET /inventory/sync/runs/{run_id}`` — the run plus the change rows it wrote."""

    changes: list[SyncChangeRead] = Field(default_factory=list)


__all__ = [
    "InventorySyncEstimate",
    "InventorySyncEstimateItem",
    "InventorySyncRequest",
    "SyncChangeList",
    "SyncChangeRead",
    "SyncChangeResolveRequest",
    "SyncRunDetail",
    "SyncRunPage",
    "SyncRunRead",
    "SyncSkipRead",
]
