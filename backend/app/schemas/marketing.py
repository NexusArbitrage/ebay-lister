"""Promoted Listings schemas — the campaign link, ad actions and their counted results.

Every route behind these models either reads the local ``ebay.promoted_listings`` row
(**0 eBay calls**) or says exactly how many calls it spent (``ebay_calls``): campaign
verify/ensure is 1–3, an ad apply/remove/sync is ``⌈N/25⌉``. Money is never here; the only
number is a bid percentage, and the effective rate is computed from the stored assumptions.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import AdStatus
from app.schemas.product import MAX_BATCH_ACTION

#: The action an ``POST /marketing/ads`` call performs (``SYNC`` reads back, never writes).
AdBatchAction = Literal["APPLY", "REMOVE", "SYNC"]


class PromotedListingsRead(BaseModel):
    """``GET /api/v1/marketing/campaign`` — the stored campaign link (0 eBay calls)."""

    marketplace_id: str
    campaign_id: str
    campaign_name: str
    auto_advertise: bool
    campaign_status: str | None = None
    verified_at: str | None = None


class PromotedListingsUpdate(BaseModel):
    """Body for ``PUT /api/v1/marketing/campaign`` — local settings only (0 calls)."""

    model_config = ConfigDict(extra="forbid")

    campaign_id: str | None = Field(default=None, max_length=64)
    campaign_name: str | None = Field(default=None, min_length=1, max_length=120)
    auto_advertise: bool | None = None


class CampaignEnsureRequest(BaseModel):
    """Body for ``POST /api/v1/marketing/campaign/ensure`` (1–3 calls)."""

    model_config = ConfigDict(extra="forbid")

    #: ``False`` = look the campaign up by name only; never create one on eBay.
    create: bool = True
    campaign_name: str | None = Field(default=None, max_length=120)


class CampaignVerifyRequest(BaseModel):
    """Body for ``POST /api/v1/marketing/campaign/verify`` (1 call)."""

    model_config = ConfigDict(extra="forbid")

    campaign_id: str | None = Field(default=None, max_length=64)


class CampaignMutationResponse(BaseModel):
    """Result of ensure/verify: the stored document plus what the call did and cost."""

    campaign: PromotedListingsRead
    created: bool = False
    verified: bool = False
    ebay_calls: int = 0
    warnings: list[str] = Field(default_factory=list)


class AdTargetRequest(BaseModel):
    """Body naming the products one ad read/sync covers (``⌈N/25⌉`` eBay calls)."""

    model_config = ConfigDict(extra="forbid")

    product_ids: list[int] = Field(min_length=1, max_length=MAX_BATCH_ACTION)


class AdBatchRequest(AdTargetRequest):
    """Body for ``POST /api/v1/marketing/ads`` — apply or remove ads for products."""

    action: Literal["APPLY", "REMOVE"]


class AdBatchRow(BaseModel):
    """What one ad action did to one product (never left implicit)."""

    product_id: int
    sku_code: str | None = None
    outcome: Literal["SUCCEEDED", "SKIPPED", "FAILED"]
    code: str | None = None
    message: str | None = None
    ad_id: str | None = None
    ad_rate_pct: float | None = None
    ad_status: AdStatus | None = None


class AdBatchResponse(BaseModel):
    """The per-SKU ledger of one ad batch plus the calls it spent."""

    action: AdBatchAction
    campaign_id: str | None = None
    total: int
    succeeded: int
    skipped: int
    failed: int
    ebay_calls: int = 0
    results: list[AdBatchRow] = Field(default_factory=list)


__all__ = [
    "AdBatchAction",
    "AdBatchRequest",
    "AdBatchResponse",
    "AdBatchRow",
    "AdTargetRequest",
    "CampaignEnsureRequest",
    "CampaignMutationResponse",
    "CampaignVerifyRequest",
    "PromotedListingsRead",
    "PromotedListingsUpdate",
]
