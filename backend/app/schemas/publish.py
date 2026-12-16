"""Publish schemas — the estimator banner, run history and the per-item ledger (§4.6)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import (
    PublishItemStatus,
    PublishRunMode,
    PublishRunStatus,
    PublishStage,
)
from app.schemas.common import UtcDatetime


class PublishTargetRequest(BaseModel):
    """How a run picks its products: an explicit list, or "everything approved"."""

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] = Field(default_factory=list)
    all_approved: bool = False


class PublishEstimateRequest(PublishTargetRequest):
    """Body for ``POST /api/v1/publish/estimate`` (same selector as a run)."""


class SkippedProduct(BaseModel):
    """A named product that will not be published, and why (never silently dropped)."""

    product_id: int
    sku_code: str
    reason: str


class PublishEstimateResponse(BaseModel):
    """``POST /api/v1/publish/estimate`` — the call-efficiency banner."""

    items: int
    image_uploads: int
    inventory_calls: int
    offer_calls: int
    publish_calls: int
    #: Promoted Listings ``bulk_create_ads_by_inventory_reference`` chunks: ``0`` unless a
    #: campaign is linked, auto-advertise is on and at least one item resolves to a 2%+ rate.
    ad_calls: int = 0
    total_ebay_calls: int
    chunk_size: int
    product_ids: list[int] = Field(default_factory=list)
    skipped: list[SkippedProduct] = Field(default_factory=list)

    @property
    def formula(self) -> str:
        """Human-readable form of the arithmetic, e.g. ``3 × ⌈30/25⌉ = 6``."""
        base = f"3 × ⌈{self.items}/{self.chunk_size}⌉"
        if self.ad_calls:
            base = f"{base} + {self.ad_calls} ad"
        return f"{base} = {self.total_ebay_calls}"


class PublishRunRequest(PublishTargetRequest):
    """Body for ``POST /api/v1/publish/run``.

    ``dry_run`` walks the entire pipeline (validation, policies, payloads, chunking) without a
    single network call. ``wait`` blocks until the run finishes instead of returning ``202``
    immediately — useful for scripts and for the single-product endpoint.
    """

    dry_run: bool = False
    wait: bool = False
    #: Where the click came from. Stored in ``request_filter.trigger`` so a run ledger shows
    #: whether it was a one-off publish or the review page's queued batch action.
    trigger: Literal["UI", "REVIEW_BATCH"] = "UI"


class PublishItemRead(BaseModel):
    """One product's row in the run ledger, including eBay's own error messages."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    run_id: int
    product_id: int
    sku_code: str | None = None
    product_title: str | None = None
    stage: PublishStage
    status: PublishItemStatus
    ebay_http_status: int | None = None
    ebay_errors: list[dict[str, Any]] | None = None
    offer_id: str | None = None
    listing_id: str | None = None
    attempts: int = 1
    started_at: UtcDatetime | None = None
    finished_at: UtcDatetime | None = None

    @classmethod
    def from_item(cls, item: Any) -> PublishItemRead:
        """Build from a ``PublishItem`` ORM row (product is loaded by the caller)."""
        product = getattr(item, "product", None)
        return cls(
            id=item.id,
            run_id=item.run_id,
            product_id=item.product_id,
            sku_code=getattr(product, "sku_code", None),
            product_title=getattr(product, "title", None),
            stage=item.stage,
            status=item.status,
            ebay_http_status=item.ebay_http_status,
            ebay_errors=item.ebay_errors,
            offer_id=item.offer_id,
            listing_id=item.listing_id,
            attempts=item.attempts,
            started_at=item.started_at,
            finished_at=item.finished_at,
        )


class PublishRunCounts(BaseModel):
    """Per-run tallies for the history table."""

    total: int = 0
    succeeded: int = 0
    failed: int = 0
    skipped: int = 0
    pending: int = 0


class PublishRunRead(BaseModel):
    """One publish run (the ledger row the call-efficiency invariant is checked against)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    mode: PublishRunMode
    status: PublishRunStatus
    requested_product_count: int
    chunk_size: int
    estimated_ebay_calls: int
    actual_ebay_calls: int
    request_filter: dict[str, Any] | None = None
    started_at: UtcDatetime | None = None
    finished_at: UtcDatetime | None = None
    error_summary: str | None = None
    #: Non-fatal Promoted Listings stage verdict: status, campaign id, promoted/failed counts.
    ad_summary: dict[str, Any] | None = None
    created_at: UtcDatetime
    counts: PublishRunCounts = Field(default_factory=PublishRunCounts)

    @classmethod
    def from_run(cls, run: Any, *, counts: PublishRunCounts | None = None) -> PublishRunRead:
        """Build from a ``PublishRun`` row, optionally with per-status tallies."""
        model = cls.model_validate(run)
        if counts is not None:
            model.counts = counts
        return model


class PublishRunDetail(PublishRunRead):
    """A run plus every per-item stage result."""

    items: list[PublishItemRead] = Field(default_factory=list)


class PublishRunPage(BaseModel):
    """Paged run history."""

    items: list[PublishRunRead]
    total: int
    page: int
    page_size: int
