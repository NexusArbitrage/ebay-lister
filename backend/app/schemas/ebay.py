"""eBay cache & auth schemas (PLAN.md §4.7)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import AspectCardinality, AspectMode, EbayPolicyType
from app.schemas.common import UtcDatetime


class CacheStatus(BaseModel):
    """Row count plus freshness of one cache table (drives the staleness badge)."""

    items: int = 0
    fetched_at: UtcDatetime | None = None


class CategoryCacheStatus(CacheStatus):
    """Category cache plus the tree the rows belong to."""

    tree_id: str | None = None


class EbayAuthStatusResponse(BaseModel):
    """``GET /api/v1/ebay/auth/status`` — everything Settings needs, no secrets."""

    configured: bool
    environment: str
    marketplace_id: str
    content_language: str
    api_base_url: str
    token_present: bool
    token_expires_at: UtcDatetime | None = None
    token_seconds_remaining: int | None = None
    policy_cache: CacheStatus = Field(default_factory=CacheStatus)
    category_cache: CategoryCacheStatus = Field(default_factory=CategoryCacheStatus)
    #: Whether the refresh token carries ``sell.marketing`` — ``None`` until a token exchange
    #: has happened in this process (reading it never spends a call).
    marketing_scope: bool | None = None
    #: ``True`` when a token exchange proved the marketing scope is missing (re-auth needed).
    marketing_reauth_required: bool = False
    #: Whether the refresh token carries ``sell.finances`` — ``None`` until an exchange ran.
    finances_scope: bool | None = None
    #: ``True`` when a token exchange proved the finances scope is missing (re-auth needed).
    finances_reauth_required: bool = False
    #: ``True`` when ``EBAY_SIGNING_JWE`` + ``EBAY_SIGNING_PRIVATE_KEY`` are both configured —
    #: UK/EU Sell Finances calls are refused without an RFC 9421 signature.
    finances_signing_key_configured: bool = False


class EbayTokenRefreshResponse(BaseModel):
    """``POST /api/v1/ebay/auth/refresh`` — the new token's lifetime, never the token."""

    token_present: bool
    expires_at: UtcDatetime | None = None
    seconds_remaining: int | None = None
    environment: str
    marketplace_id: str
    #: ``True``/``False`` once this exchange proved which scope tier the refresh token grants.
    marketing_scope: bool | None = None


class EbayPolicyRead(BaseModel):
    """One cached business policy."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    policy_type: EbayPolicyType
    ebay_policy_id: str
    marketplace_id: str
    name: str | None = None
    description: str | None = None
    is_default: bool = False
    fetched_at: UtcDatetime


class EbayPolicyListResponse(BaseModel):
    """Cached policies plus the ids the publisher would use right now."""

    items: list[EbayPolicyRead] = Field(default_factory=list)
    defaults: dict[str, str] = Field(default_factory=dict)


class EbayCategoryRead(BaseModel):
    """One cached category (the picker's row)."""

    model_config = ConfigDict(from_attributes=True)

    category_id: str
    name: str
    full_path: str | None = None
    parent_category_id: str | None = None
    is_leaf: bool = True
    category_tree_id: str


class EbayCategorySearchResponse(BaseModel):
    """``GET /api/v1/ebay/categories?q=`` — search results over the local cache."""

    items: list[EbayCategoryRead] = Field(default_factory=list)
    total: int = 0
    query: str | None = None
    tree_id: str | None = None
    cached: int = Field(0, description="Total cached categories for this tree")


class EbayAspectRead(BaseModel):
    """One cached item aspect (with the allowed values when eBay restricts them)."""

    model_config = ConfigDict(from_attributes=True)

    aspect_name: str
    is_required: bool = False
    aspect_mode: AspectMode | None = None
    cardinality: AspectCardinality | None = None
    data_type: str | None = None
    allowed_values: list[str] | None = None
    fetched_at: UtcDatetime


class EbayAspectListResponse(BaseModel):
    """``GET /api/v1/ebay/categories/{id}/aspects``."""

    category_id: str
    items: list[EbayAspectRead] = Field(default_factory=list)
    cached: bool = True

    @property
    def required_names(self) -> list[str]:
        return [aspect.aspect_name for aspect in self.items if aspect.is_required]


class EbayConditionRead(BaseModel):
    """One condition grade a leaf category accepts (Sell Metadata ``itemConditions``)."""

    condition_id: int = Field(description="eBay's conditionId, e.g. 3000")
    condition_code: str = Field(description="Inventory API ConditionEnum, e.g. USED_EXCELLENT")
    label: str = Field(description="eBay's own wording for it, e.g. 'Used'")


class EbayConditionListResponse(BaseModel):
    """``GET /api/v1/ebay/categories/{id}/conditions`` — what the dropdown may offer."""

    category_id: str
    marketplace_id: str
    items: list[EbayConditionRead] = Field(default_factory=list)
    #: ``False`` when eBay published nothing (or has not been asked yet) — the UI shows presets.
    cached: bool = False


class EbayPostagePresetRead(BaseModel):
    """One parcel class from ``app_settings['ebay.postage_presets']`` (P3)."""

    name: str = Field(description="Stored key, e.g. 'small_parcel'")
    label: str = Field(description="The wording the pickers show, e.g. 'Small Parcel'")
    fulfillment_policy_id: str = Field(
        default="", description="Blank means 'inherit the account default postage'"
    )
    #: ``True`` when the preset has no policy of its own — the UI says so instead of showing "—".
    inherits_default: bool = True


class EbayPostagePresetListResponse(BaseModel):
    """``GET /api/v1/ebay/postage-presets`` — 0 eBay calls, read from ``app_settings``."""

    default: str = Field(description="The class an item that names none ships under")
    items: list[EbayPostagePresetRead] = Field(default_factory=list)


class CompsRequest(BaseModel):
    """Optional body for ``POST /api/v1/ebay/comps``: an owner-typed search override.

    Omit it — or send a blank/null ``query`` — and the server falls back to the product's own
    default phrase (:func:`app.services.ebay.comps.comp_query`), so the panel works without
    sending a body at all.
    """

    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Search phrase to use instead of the generated one; blank/null falls back to it"
        ),
    )


class EbayCompsLinkResponse(BaseModel):
    """``GET /api/v1/ebay/comps/link`` — eBay UK's sold search for one product (0 calls).

    This is the **sold** half of comps: Marketplace Insights is partner-only, so the honest,
    zero-quota answer is a link into eBay's own sold/completed archive.
    """

    product_id: int
    query: str = Field(description="The phrase searched: the owner's override, else the default")
    default_query: str = Field(
        default="",
        description="The generated phrase (brand + first title words); what Reset returns to",
    )
    url: str | None = Field(
        default=None,
        description="eBay UK sold/completed search; null when there is nothing to search for",
    )
    category_id: str | None = None
    note: str = (
        "Opens eBay UK's sold and completed listings in a new tab — free, and always current."
    )


class EbayCompRead(BaseModel):
    """One active listing from a Browse snapshot (an *asking* price, never a sale)."""

    title: str
    price_cents: int | None = None
    currency: str = ""
    condition: str | None = None
    url: str | None = None
    image_url: str | None = None
    location: str | None = None


class EbayCompsSnapshotResponse(BaseModel):
    """``POST /api/v1/ebay/comps`` — one Browse call, or a degraded answer that says why.

    ``kind`` is always ``active``: Browse cannot return sold prices, and ``notice`` says so in
    the UI. ``available=False`` means the call could not be made (no credentials, no Browse
    approval, quota) — the panel then shows ``error`` plus the sold link, instead of failing.
    """

    product_id: int
    query: str
    marketplace_id: str
    kind: Literal["active"] = "active"
    notice: str
    items: list[EbayCompRead] = Field(default_factory=list)
    total: int = 0
    median_price_cents: int | None = None
    low_price_cents: int | None = None
    high_price_cents: int | None = None
    #: Metered eBay calls this request spent (0 when degraded or when the query was blank).
    ebay_calls: int = 0
    available: bool = True
    error: str | None = None
    #: The same sold-search link the GET route serves, so the panel needs one round trip.
    link: EbayCompsLinkResponse


class CategorySyncRequest(BaseModel):
    """Body for ``POST /api/v1/ebay/sync/categories`` (omitting ``tree_id`` auto-detects)."""

    model_config = ConfigDict(extra="forbid")

    tree_id: str | None = None


class AspectSyncRequest(BaseModel):
    """Body for ``POST /api/v1/ebay/sync/aspects`` (≤ 10 category ids)."""

    model_config = ConfigDict(extra="forbid")

    category_ids: list[str] = Field(default_factory=list)
    tree_id: str | None = None


class PolicySyncResponse(BaseModel):
    """Result of a 3-call policy sync."""

    marketplace_id: str
    counts: dict[str, int] = Field(default_factory=dict)
    total: int = 0
    defaults_applied: dict[str, str] = Field(default_factory=dict)
    fetched_at: UtcDatetime


class LocationSyncResponse(BaseModel):
    """Result of a 1–2 call inventory-location sync (the offer's ``merchantLocationKey``)."""

    marketplace_id: str
    key: str
    created: bool = False
    #: Keys that already existed on the account (diagnostics for a misconfigured key).
    existing: list[str] = Field(default_factory=list)
    #: Address sent when the location had to be created.
    address: dict[str, str] = Field(default_factory=dict)
    #: ``True`` when the key became the publisher's stored default.
    stored: bool = False


class CategorySyncResponse(BaseModel):
    """Result of a 1-call category tree sync."""

    tree_id: str
    marketplace_id: str
    categories: int
    tree_version: str | None = None
    fetched_at: UtcDatetime


class AspectSyncResponse(BaseModel):
    """Result of an on-demand aspect sync."""

    tree_id: str
    categories: list[str] = Field(default_factory=list)
    aspects: int = 0
    per_category: dict[str, int] = Field(default_factory=dict)
    fetched_at: UtcDatetime
