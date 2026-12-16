"""Promoted Listings Standard (Cost-Per-Sale) — Sell Marketing API v1.

Every endpoint here is metered like the rest of the publisher: creating ads for N listings is
``⌈N / chunk_size⌉`` calls (eBay's bulk limit is 25 items), reading them back is
``⌈N / chunk_size⌉`` calls and removing them is the same. Reading the campaign settings is a
local ``app_settings`` read (**0 calls**), and nothing in this module is ever invoked at startup
or on a page load.

The API surface, pinned as constants because eBay's Marketing API is easy to mis-call:

* ``GET  /sell/marketing/v1/ad_campaign`` — list campaigns (``campaign_name`` filter);
* ``POST /sell/marketing/v1/ad_campaign`` — create a manual CPS campaign
  (``fundingStrategy: {"fundingModel": "COST_PER_SALE"}``, **no** ``campaignCriterion`` — adding
  one turns the campaign rule-based, which refuses manual ``bulk_create_ads_*`` calls);
* ``GET  /sell/marketing/v1/ad_campaign/{campaign_id}`` — verify one campaign;
* ``POST /sell/marketing/v1/ad_campaign/{campaign_id}/bulk_create_ads_by_inventory_reference`` —
  create ads keyed by SKU (``inventoryReferenceId`` + ``inventoryReferenceType: "INVENTORY_ITEM"``
  + a 1-decimal ``bidPercentage`` string such as ``"5.0"``);
* ``POST /sell/marketing/v1/ad_campaign/{campaign_id}/bulk_delete_ads_by_inventory_reference`` —
  remove ads keyed by the same inventory reference;
* ``GET  /sell/marketing/v1/ad_campaign/{campaign_id}/ad?listing_ids=<comma-separated>`` — read
  ads back (``get_ads_by_inventory_reference`` only accepts one singular id, so the plural
  ``listing_ids`` filter is the batch read);
* ``POST /sell/marketing/v1/ad_campaign/{campaign_id}/ad/{ad_id}/update_bid`` — change one ad's
  bid percentage.

The campaign link and the ``auto_advertise`` switch live in
``app_settings['ebay.promoted_listings']`` (seeded by migration 0011). The document is normalised
on read, the same rule ``pricing.margin_defaults`` and ``ebay.postage_presets`` follow, so a
hand-edited row can never make the publisher call eBay with a malformed campaign id.

Every route raises a typed :class:`~app.services.ebay.errors.MarketingScopeMissingError` (409)
when the refresh token predates ``sell.marketing`` instead of letting eBay's bare 403 surface.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.exceptions import ConflictError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.db.enums import AdStatus, ProductStatus
from app.models.ebay import ProductListing
from app.models.product import Product
from app.services import pricing, settings_service
from app.services.ebay.bulk import BulkItemResult, BulkResponse, post_bulk
from app.services.ebay.chunking import chunked, resolve_chunk_size
from app.services.ebay.client import EbayClient, format_ebay_errors
from app.services.ebay.errors import EbayApiError, MarketingScopeMissingError

logger = get_logger("ebay.marketing")

#: ``app_settings`` key holding the campaign link and the auto-advertise switch.
PROMOTED_LISTINGS_KEY: Final = "ebay.promoted_listings"

PROMOTED_LISTINGS_DESCRIPTION: Final = (
    "Promoted Listings Standard: campaign id/name, auto-advertise switch and last verified state."
)

#: The campaign name a brand-new install creates when the owner presses "Find or create".
DEFAULT_CAMPAIGN_NAME: Final = "eBay Lister - Promoted Listings Standard"

#: Sell Marketing API v1 paths (see the module docstring for why each spelling matters).
AD_CAMPAIGN_PATH: Final = "/sell/marketing/v1/ad_campaign"
AD_CAMPAIGN_BY_ID_PATH: Final = "/sell/marketing/v1/ad_campaign/{campaign_id}"
BULK_CREATE_ADS_PATH: Final = (
    "/sell/marketing/v1/ad_campaign/{campaign_id}/bulk_create_ads_by_inventory_reference"
)
BULK_DELETE_ADS_PATH: Final = (
    "/sell/marketing/v1/ad_campaign/{campaign_id}/bulk_delete_ads_by_inventory_reference"
)
CAMPAIGN_ADS_PATH: Final = "/sell/marketing/v1/ad_campaign/{campaign_id}/ad"
UPDATE_BID_PATH: Final = "/sell/marketing/v1/ad_campaign/{campaign_id}/ad/{ad_id}/update_bid"

#: eBay's Promoted Listings Standard funding model and the manual-campaign bid strategy.
FUNDING_MODEL_CPS: Final = "COST_PER_SALE"
AD_RATE_STRATEGY_FIXED: Final = "FIXED"

#: ``inventoryReferenceType`` for an Inventory API SKU.
INVENTORY_REFERENCE_TYPE: Final = "INVENTORY_ITEM"

#: Bulk page size for the ``listing_ids`` filter (kept equal to eBay's bulk limit).
READ_CHUNK_SIZE: Final = 25

#: Per-row skip / failure codes (stable tokens the UI and tests group on).
CODE_NOT_FOUND: Final = "NOT_FOUND"
CODE_STATUS_LOCKED: Final = "STATUS_LOCKED"
CODE_NO_LISTING_ID: Final = "NO_LISTING_ID"
CODE_RATE_ZERO: Final = "RATE_ZERO"
CODE_NO_RATE: Final = "NO_RATE"
CODE_NO_AD: Final = "NO_AD"
CODE_AD_REJECTED: Final = "AD_REJECTED"
CODE_NOT_LINKED: Final = "NOT_LINKED"
CODE_DISABLED: Final = "DISABLED"
CODE_SCOPE_MISSING: Final = "SCOPE_MISSING"

#: Request-level error codes.
CAMPAIGN_NOT_CONFIGURED_CODE: Final = "AD_CAMPAIGN_NOT_CONFIGURED"
CAMPAIGN_NOT_FOUND_CODE: Final = "AD_CAMPAIGN_NOT_FOUND"

#: Guardrail reasons recorded on ``publish_runs.ad_summary`` when the post-publish ad stage
#: does nothing (no calls are spent in any of these cases).
REASON_NOT_LINKED: Final = CODE_NOT_LINKED
REASON_DISABLED: Final = CODE_DISABLED
REASON_SCOPE_MISSING: Final = CODE_SCOPE_MISSING

#: Product statuses whose live ads may not be mutated (and whose ads are not read).
AD_LOCKED_STATUSES: Final = (
    ProductStatus.PUBLISHING,
    ProductStatus.SOLD,
    ProductStatus.ENDED,
    ProductStatus.ARCHIVED,
)

#: Allowed ``ad_id`` / campaign-id characters: eBay identifiers are opaque tokens, so anything
#: outside this set is rejected before it can reach a URL path.
_ID_SAFE = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-")

AdAction = Literal["APPLY", "REMOVE", "SYNC"]
AdRowStatus = Literal["SUCCEEDED", "SKIPPED", "FAILED"]

# --------------------------------------------------------------------------- #
# Settings document
# --------------------------------------------------------------------------- #
def default_promoted_listings() -> dict[str, Any]:
    """A fresh copy of the seeded document: no campaign linked, auto-advertise on."""
    return {
        "marketplace_id": "",
        "campaign_id": "",
        "campaign_name": DEFAULT_CAMPAIGN_NAME,
        "auto_advertise": True,
        "verified_at": None,
        "campaign_status": None,
    }


def normalise_promoted_listings(raw: Any) -> dict[str, Any]:
    """Merge a stored document over the defaults, rejecting anything untrustworthy.

    A campaign id with a character outside the URL-safe set is dropped (never echoed into a
    request path), and a stale ``campaign_status``/``verified_at`` is cleared whenever the id is
    blank. ``campaign_name`` falls back to :data:`DEFAULT_CAMPAIGN_NAME`.
    """
    stored = raw if isinstance(raw, dict) else {}
    campaign_id = str(stored.get("campaign_id") or "").strip()
    if campaign_id and not set(campaign_id) <= _ID_SAFE:
        logger.warning("Ignoring a malformed ebay.promoted_listings campaign_id")
        campaign_id = ""
    name = str(stored.get("campaign_name") or "").strip() or DEFAULT_CAMPAIGN_NAME
    verified_at = stored.get("verified_at")
    status = stored.get("campaign_status")
    if not campaign_id:
        verified_at = None
        status = None
    return {
        "marketplace_id": str(stored.get("marketplace_id") or "").strip().upper(),
        "campaign_id": campaign_id,
        "campaign_name": name[:120],
        "auto_advertise": bool(stored.get("auto_advertise", True)),
        "verified_at": str(verified_at).strip() if verified_at else None,
        "campaign_status": str(status).strip() if status else None,
    }


def promoted_listings(db: Session) -> dict[str, Any]:
    """The normalised Promoted Listings document for this install (one row read, 0 calls)."""
    return normalise_promoted_listings(
        settings_service.get_value(db, PROMOTED_LISTINGS_KEY, default_promoted_listings())
    )


def campaign_id_for(document: Mapping[str, Any], marketplace_id: str) -> str:
    """The linked campaign id when it belongs to ``marketplace_id``, else ``""``.

    A campaign belongs to exactly one eBay marketplace, so a stored id from another marketplace
    (the owner switched ``EBAY_MARKETPLACE_ID``) is not used — the link has to be re-verified.
    """
    campaign_id = str(document.get("campaign_id") or "").strip()
    if not campaign_id:
        return ""
    stored_market = str(document.get("marketplace_id") or "").strip().upper()
    wanted = (marketplace_id or "").strip().upper()
    if stored_market and wanted and stored_market != wanted:
        return ""
    return campaign_id


def campaign_ready(db: Session, marketplace_id: str) -> bool:
    """``True`` when a campaign id for ``marketplace_id`` is linked (0 eBay calls)."""
    return bool(campaign_id_for(promoted_listings(db), marketplace_id))


def campaign_id_error(value: Any) -> str | None:
    """Why ``value`` is not a usable campaign id, or ``None`` when it is.

    Campaign ids are opaque tokens that end up in a request path; anything outside the URL-safe
    set (or longer than the 64-char column) is rejected at the door rather than silently dropped.
    """
    text = str(value or "").strip()
    if not text:
        return "Enter the campaign id eBay shows for the Promoted Listings campaign."
    if len(text) > 64 or not set(text) <= _ID_SAFE:
        return "Campaign ids are letters, digits, '-' and '_' only (at most 64 characters)."
    return None


def auto_advertise_enabled(db: Session) -> bool:
    """``True`` when the account asks the publisher to create ads post-publish (0 calls)."""
    return bool(promoted_listings(db)["auto_advertise"])


def require_campaign(db: Session, settings: Settings) -> str:
    """The linked campaign id for the configured marketplace, or a 409 that says how to fix it."""
    campaign_id = campaign_id_for(promoted_listings(db), settings.ebay_marketplace_id)
    if not campaign_id:
        raise ConflictError(
            "No Promoted Listings campaign is linked for this marketplace. Link or create one "
            "in Settings first.",
            code=CAMPAIGN_NOT_CONFIGURED_CODE,
            details={"marketplace_id": settings.ebay_marketplace_id},
        )
    return campaign_id


# --------------------------------------------------------------------------- #
# Result shapes
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class CampaignInfo:
    """One Sell Marketing ``ad_campaign`` row reduced to what the app stores."""

    campaign_id: str
    name: str
    status: str | None = None
    funding_model: str | None = None


@dataclass(frozen=True, slots=True)
class CampaignOutcome:
    """What ``ensure_campaign`` / ``verify_campaign`` did, with the calls it spent."""

    document: dict[str, Any]
    created: bool = False
    verified: bool = False
    ebay_calls: int = 0


@dataclass(frozen=True, slots=True)
class AdTarget:
    """One listing an ad call will touch."""

    product_id: int
    sku_code: str
    rate_pct: float
    listing_id: str = ""


@dataclass(frozen=True, slots=True)
class AdSkip:
    """One product that will not get an ad, and why."""

    product_id: int
    sku_code: str | None
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class AdPlan:
    """Who gets an ad at publish time, and who was left out (``NO_RATE`` is the normal case)."""

    ads: list[AdTarget] = field(default_factory=list)
    skipped: list[AdSkip] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class AdRecord:
    """An ad eBay reported for one listing."""

    ad_id: str
    listing_id: str
    rate_pct: float | None
    status: AdStatus


@dataclass(frozen=True, slots=True)
class AdBatchRow:
    """Per-product ledger row for an ad action."""

    product_id: int
    sku_code: str | None
    outcome: AdRowStatus
    code: str | None = None
    message: str | None = None
    ad_id: str | None = None
    ad_rate_pct: float | None = None
    ad_status: AdStatus | None = None


@dataclass(frozen=True, slots=True)
class AdBatchOutcome:
    """The per-product results of one ad action plus the calls it spent."""

    action: AdAction
    campaign_id: str
    ebay_calls: int
    results: tuple[AdBatchRow, ...]

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def succeeded(self) -> int:
        return sum(1 for row in self.results if row.outcome == "SUCCEEDED")

    @property
    def skipped(self) -> int:
        return sum(1 for row in self.results if row.outcome == "SKIPPED")

    @property
    def failed(self) -> int:
        return sum(1 for row in self.results if row.outcome == "FAILED")


# --------------------------------------------------------------------------- #
# Planning (pure, 0 calls)
# --------------------------------------------------------------------------- #
def format_bid_percentage(rate_pct: float) -> str:
    """eBay's ``bidPercentage`` is a decimal string with one place (``"5.0"``, ``"12.5"``)."""
    return f"{float(rate_pct):.1f}"


def plan_ads(products: Sequence[Any], *, defaults: Any) -> AdPlan:
    """Decide which published products get an ad and at what rate (0 eBay calls).

    ``defaults`` is the stored margin document (raw or normalised). A product's own
    ``ad_rate_pct`` beats the account default; ``0`` is an explicit opt-out; an effective rate
    below eBay's 2% minimum (the seeded default ``0.0`` included) means "not promoted".
    """
    document = pricing.normalise_margin_defaults(defaults)
    account_default = document["ad_rate_percent"]
    plan = AdPlan()
    for product in products:
        product_id = int(product.id)
        sku_code = str(getattr(product, "sku_code", "") or "")
        status = getattr(product, "status", None)
        if status in AD_LOCKED_STATUSES:
            plan.skipped.append(
                AdSkip(
                    product_id,
                    sku_code,
                    CODE_STATUS_LOCKED,
                    f"{status.value} products cannot have their ads changed.",
                )
            )
            continue
        listing_id = str(getattr(product, "ebay_listing_id", "") or "").strip()
        if not listing_id:
            plan.skipped.append(
                AdSkip(
                    product_id,
                    sku_code,
                    CODE_NO_LISTING_ID,
                    "This product has no eBay listing to advertise.",
                )
            )
            continue
        override = getattr(product, "ad_rate_pct", None)
        if override is not None and float(override) == 0.0:
            plan.skipped.append(
                AdSkip(
                    product_id,
                    sku_code,
                    CODE_RATE_ZERO,
                    "This item is excluded from Promoted Listings (ad rate 0).",
                )
            )
            continue
        effective = pricing.effective_ad_rate_pct(override, account_default)
        if effective is None:
            plan.skipped.append(
                AdSkip(
                    product_id,
                    sku_code,
                    CODE_NO_RATE,
                    "No Promoted Listings ad rate is set for this item or the account.",
                )
            )
            continue
        plan.ads.append(
            AdTarget(
                product_id=product_id,
                sku_code=sku_code,
                rate_pct=effective,
                listing_id=listing_id,
            )
        )
    return plan


# --------------------------------------------------------------------------- #
# Campaigns
# --------------------------------------------------------------------------- #
def _scope_guard(client: EbayClient) -> None:
    """Refuse before spending a call when the token is already known to lack the scope."""
    if client.auth.has_marketing_scope is False:
        raise MarketingScopeMissingError()


def _translate(exc: EbayApiError) -> Exception:
    """Map eBay's ``403`` on a Marketing path to the actionable re-auth error."""
    if exc.http_status == 403:
        return MarketingScopeMissingError(details=dict(exc.details or {}))
    return exc


def _get_json(
    client: EbayClient, path: str, params: dict[str, Any] | None = None
) -> dict[str, Any]:
    try:
        return client.get_json(path, params=params)
    except EbayApiError as exc:
        raise _translate(exc) from None


def _post_json(client: EbayClient, path: str, body: Any) -> dict[str, Any]:
    try:
        return client.post_json(path, body)
    except EbayApiError as exc:
        raise _translate(exc) from None


def _campaign_path(campaign_id: str, template: str = AD_CAMPAIGN_BY_ID_PATH, **extra: str) -> str:
    return template.format(campaign_id=quote(campaign_id, safe=""), **extra)


def campaign_info(row: Mapping[str, Any]) -> CampaignInfo:
    """One ``campaigns[]`` / campaign resource row reduced to :class:`CampaignInfo`."""
    funding = row.get("fundingStrategy")
    model = str(funding.get("fundingModel") or "") if isinstance(funding, Mapping) else ""
    return CampaignInfo(
        campaign_id=str(row.get("campaignId") or "").strip(),
        name=str(row.get("campaignName") or "").strip(),
        status=str(row.get("campaignStatus") or "").strip() or None,
        funding_model=model.upper() or None,
    )


def find_campaign(
    client: EbayClient, name: str, *, marketplace_id: str = ""
) -> CampaignInfo | None:
    """Look a Cost-Per-Sale campaign up by name (1 call; ``None`` when there is none).

    Only ``campaign_name`` is sent as a filter (eBay rejects unknown query parameters with a
    400); the funding model and marketplace are matched client-side because the campaign name
    is not unique across them.
    """
    _scope_guard(client)
    wanted_name = name.strip().lower()
    wanted_market = (marketplace_id or "").strip().upper()
    payload = _get_json(client, AD_CAMPAIGN_PATH, {"campaign_name": name.strip(), "limit": 100})
    rows = payload.get("campaigns")
    if not isinstance(rows, list):
        return None
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        info = campaign_info(row)
        if not info.campaign_id or info.name.strip().lower() != wanted_name:
            continue
        if info.funding_model and info.funding_model != FUNDING_MODEL_CPS:
            continue
        row_market = str(row.get("marketplaceId") or "").strip().upper()
        if wanted_market and row_market and row_market != wanted_market:
            continue
        return info
    return None


def create_standard_campaign(
    client: EbayClient,
    name: str,
    *,
    marketplace_id: str,
    start_date: datetime | None = None,
) -> CampaignInfo:
    """Create a manual Cost-Per-Sale campaign (1 call).

    ``campaignCriterion`` is deliberately **omitted**: adding a criterion turns the campaign
    into a rule-based one, and eBay refuses manual ``bulk_create_ads_by_inventory_reference``
    calls on a rule-based campaign. ``startDate`` is an ISO-8601 UTC timestamp.
    """
    _scope_guard(client)
    moment = (start_date or datetime.now(UTC)).astimezone(UTC).replace(microsecond=0)
    body: dict[str, Any] = {
        "campaignName": name.strip(),
        "startDate": moment.isoformat().replace("+00:00", "Z"),
        "fundingStrategy": {"fundingModel": FUNDING_MODEL_CPS},
        "marketplaceId": marketplace_id,
    }
    payload = _post_json(client, AD_CAMPAIGN_PATH, body)
    info = campaign_info(payload)
    if not info.campaign_id:
        raise ConflictError(
            "eBay created the campaign but returned no campaignId.",
            code=CAMPAIGN_NOT_FOUND_CODE,
            details={"campaign_name": name},
        )
    return info


def fetch_campaign(client: EbayClient, campaign_id: str) -> CampaignInfo:
    """Read one campaign (1 call); a ``404`` is ``AD_CAMPAIGN_NOT_FOUND`` (409)."""
    _scope_guard(client)
    try:
        payload = client.get_json(_campaign_path(campaign_id))
    except EbayApiError as exc:
        if exc.http_status == 404:
            raise ConflictError(
                f"eBay has no Promoted Listings campaign {campaign_id!r}.",
                code=CAMPAIGN_NOT_FOUND_CODE,
                details={"campaign_id": campaign_id},
            ) from None
        raise _translate(exc) from None
    info = campaign_info(payload)
    if not info.campaign_id:
        info = CampaignInfo(campaign_id=campaign_id, name="", status=info.status)
    return info


def _iso_utc(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat() + "Z"


def _store_campaign(
    db: Session,
    document: Mapping[str, Any],
    *,
    info: CampaignInfo,
    marketplace_id: str,
    fallback_name: str,
) -> dict[str, Any]:
    """Persist the campaign link + verification stamp and return the normalised document."""
    updated = {
        **document,
        "marketplace_id": marketplace_id,
        "campaign_id": info.campaign_id,
        "campaign_name": info.name or fallback_name,
        "campaign_status": info.status,
        "verified_at": _iso_utc(utcnow()),
    }
    settings_service.set_value(
        db, PROMOTED_LISTINGS_KEY, updated, description=PROMOTED_LISTINGS_DESCRIPTION
    )
    return normalise_promoted_listings(updated)


def verify_campaign(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings,
    campaign_id: str | None = None,
) -> CampaignOutcome:
    """Confirm a campaign exists at eBay and store its status (exactly 1 call)."""
    document = promoted_listings(db)
    wanted = (campaign_id or campaign_id_for(document, settings.ebay_marketplace_id)).strip()
    if not wanted:
        raise ConflictError(
            "Link a campaign id (or press Find or create) before verifying it.",
            code=CAMPAIGN_NOT_CONFIGURED_CODE,
            details={"marketplace_id": settings.ebay_marketplace_id},
        )
    calls_before = client.tracker.api_calls
    info = fetch_campaign(client, wanted)
    if not info.campaign_id:
        info = CampaignInfo(campaign_id=wanted, name=document["campaign_name"], status=info.status)
    saved = _store_campaign(
        db,
        document,
        info=info,
        marketplace_id=settings.ebay_marketplace_id,
        fallback_name=document["campaign_name"],
    )
    return CampaignOutcome(
        document=saved, verified=True, ebay_calls=client.tracker.api_calls - calls_before
    )


def ensure_campaign(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings,
    create: bool = True,
    campaign_name: str | None = None,
) -> CampaignOutcome:
    """Make a working campaign link exist: verify → find by name → optionally create (1–3 calls).

    The stored id is verified first (a campaign can be deleted at eBay without notice), then
    the campaign name is looked up, and only then is a new manual CPS campaign created. With
    ``create=False`` an unlinked account gets a 409 naming the campaign to create by hand.
    """
    document = promoted_listings(db)
    name = (campaign_name or document["campaign_name"] or DEFAULT_CAMPAIGN_NAME).strip()
    marketplace_id = settings.ebay_marketplace_id
    calls_before = client.tracker.api_calls
    info: CampaignInfo | None = None
    created = False

    stored_id = campaign_id_for(document, marketplace_id)
    if stored_id:
        try:
            info = fetch_campaign(client, stored_id)
        except ConflictError:
            logger.warning(
                "The stored Promoted Listings campaign %s no longer exists at eBay", stored_id
            )
            info = None

    if info is None:
        info = find_campaign(client, name, marketplace_id=marketplace_id)
    if info is None:
        if not create:
            raise ConflictError(
                f"eBay has no Promoted Listings Cost-Per-Sale campaign named {name!r}. "
                "Create one in eBay Seller Hub, or link its id in Settings.",
                code=CAMPAIGN_NOT_CONFIGURED_CODE,
                details={"campaign_name": name, "marketplace_id": marketplace_id},
            )
        info = create_standard_campaign(client, name, marketplace_id=marketplace_id)
        created = True

    saved = _store_campaign(
        db,
        document,
        info=info,
        marketplace_id=marketplace_id,
        fallback_name=name,
    )
    return CampaignOutcome(
        document=saved,
        created=created,
        verified=True,
        ebay_calls=client.tracker.api_calls - calls_before,
    )


# --------------------------------------------------------------------------- #
# Ad calls
# --------------------------------------------------------------------------- #
def create_ads(
    client: EbayClient,
    campaign_id: str,
    targets: Sequence[AdTarget],
    *,
    chunk_size: int = READ_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Create ads by inventory reference: one call per ≤25 SKUs.

    Each request references the Inventory API SKU (``inventoryReferenceId``), so the call works
    the moment a product is published and needs no extra lookup. A whole-call failure is turned
    into per-item results by :func:`post_bulk`; the caller decides whether the run continues.
    """
    _scope_guard(client)
    requests = [
        {
            "inventoryReferenceId": target.sku_code,
            "inventoryReferenceType": INVENTORY_REFERENCE_TYPE,
            "bidPercentage": format_bid_percentage(target.rate_pct),
        }
        for target in targets
        if target.sku_code
    ]
    if not requests:
        return []
    return post_bulk(
        client,
        _campaign_path(campaign_id, BULK_CREATE_ADS_PATH),
        requests,
        chunk_size=chunk_size,
        key_field="inventoryReferenceId",
    )


def remove_ads(
    client: EbayClient,
    campaign_id: str,
    sku_codes: Sequence[str],
    *,
    chunk_size: int = READ_CHUNK_SIZE,
) -> list[BulkResponse]:
    """Remove ads by inventory reference: one call per ≤25 SKUs."""
    _scope_guard(client)
    requests = [
        {"inventoryReferenceId": sku, "inventoryReferenceType": INVENTORY_REFERENCE_TYPE}
        for sku in sku_codes
        if sku
    ]
    if not requests:
        return []
    return post_bulk(
        client,
        _campaign_path(campaign_id, BULK_DELETE_ADS_PATH),
        requests,
        chunk_size=chunk_size,
        key_field="inventoryReferenceId",
    )


def read_ads(
    client: EbayClient,
    campaign_id: str,
    listing_ids: Sequence[str],
    *,
    chunk_size: int = READ_CHUNK_SIZE,
) -> dict[str, AdRecord]:
    """Read the ads behind ``listing_ids`` (one GET per ≤25 ids), keyed by listing id.

    ``get_ads_by_inventory_reference`` only accepts a singular reference id, so the plural
    ``listing_ids`` filter on the campaign's ``ad`` collection is the batch read. A listing
    with no ad simply does not appear in the returned mapping.
    """
    _scope_guard(client)
    wanted = list(dict.fromkeys(str(listing_id) for listing_id in listing_ids if listing_id))
    records: dict[str, AdRecord] = {}
    for batch in chunked(wanted, chunk_size or READ_CHUNK_SIZE):
        payload = _get_json(
            client,
            _campaign_path(campaign_id, CAMPAIGN_ADS_PATH),
            {"listing_ids": ",".join(batch)},
        )
        ads = payload.get("ads")
        if not isinstance(ads, list):
            continue
        for row in ads:
            if not isinstance(row, Mapping):
                continue
            record = _ad_record(row)
            if record is not None:
                records[record.listing_id] = record
    return records


def _ad_record(row: Mapping[str, Any]) -> AdRecord | None:
    """One ``ads[]`` row → :class:`AdRecord`; rows without ids are ignored."""
    ad_id = str(row.get("adId") or "").strip()
    listing_id = str(row.get("listingId") or "").strip()
    if not ad_id or not listing_id:
        return None
    rate = row.get("bidPercentage")
    try:
        rate_pct: float | None = round(float(str(rate)), 1) if rate is not None else None
    except (TypeError, ValueError):
        rate_pct = None
    raw_status = str(row.get("adStatus") or "").strip().upper()
    try:
        status = AdStatus(raw_status) if raw_status else AdStatus.UNKNOWN
    except ValueError:
        status = AdStatus.UNKNOWN
    return AdRecord(ad_id=ad_id, listing_id=listing_id, rate_pct=rate_pct, status=status)


def update_ad_rate(
    client: EbayClient, campaign_id: str, ad_id: str, rate_pct: float
) -> dict[str, Any]:
    """Change one ad's bid percentage (1 call)."""
    _scope_guard(client)
    return _post_json(
        client,
        _campaign_path(campaign_id, UPDATE_BID_PATH, ad_id=quote(ad_id, safe="")),
        {"bidPercentage": format_bid_percentage(rate_pct)},
    )


def _raise_if_scope_denied(responses: Sequence[BulkResponse]) -> None:
    """A bulk call rejected with ``403`` is the missing scope, not a payload problem."""
    if any(response.http_status == 403 for response in responses):
        raise MarketingScopeMissingError()


def _results_by_sku(responses: Sequence[BulkResponse]) -> dict[str, BulkItemResult]:
    """Flatten chunk responses into ``{key: result}`` (the key sent was the SKU)."""
    indexed: dict[str, BulkItemResult] = {}
    for response in responses:
        for key, result in zip(response.keys, response.results, strict=False):
            if key:
                indexed[key] = result
    return indexed


def _error_message(result: BulkItemResult | None, fallback: str) -> str:
    if result is None:
        return fallback
    text = format_ebay_errors(result.errors)
    return text or fallback


# --------------------------------------------------------------------------- #
# Applying ads to products (the API's counted operations)
# --------------------------------------------------------------------------- #
def _wanted_ids(product_ids: Sequence[int]) -> tuple[int, ...]:
    return tuple(dict.fromkeys(int(product_id) for product_id in product_ids))


def _load_products(db: Session, wanted: Sequence[int]) -> dict[int, Product]:
    if not wanted:
        return {}
    rows = db.scalars(select(Product).where(Product.id.in_(wanted)))
    return {product.id: product for product in rows}


def _listing_for(product: Product, marketplace_id: str) -> ProductListing | None:
    """The product's listing row on ``marketplace_id`` (else its newest one)."""
    wanted = (marketplace_id or "").strip().upper()
    listings = list(product.listings)
    for listing in listings:
        if (listing.marketplace_id or "").strip().upper() == wanted:
            return listing
    return listings[-1] if listings else None


def _missing_row(product_id: int) -> AdBatchRow:
    return AdBatchRow(
        product_id=product_id,
        sku_code=None,
        outcome="FAILED",
        code=CODE_NOT_FOUND,
        message=f"Product {product_id} does not exist.",
    )


def _locked_row(product: Product) -> AdBatchRow:
    return AdBatchRow(
        product_id=product.id,
        sku_code=product.sku_code,
        outcome="SKIPPED",
        code=CODE_STATUS_LOCKED,
        message=f"{product.status.value} products cannot have their ads changed.",
    )


def _no_listing_row(product: Product) -> AdBatchRow:
    return AdBatchRow(
        product_id=product.id,
        sku_code=product.sku_code,
        outcome="SKIPPED",
        code=CODE_NO_LISTING_ID,
        message="This product has no eBay listing to advertise.",
    )


def apply_ads(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings,
    product_ids: Sequence[int],
) -> AdBatchOutcome:
    """Create (or re-rate) ads for ``product_ids`` by inventory reference (counted calls).

    Request-level guardrails raise before any call: no linked campaign → 409
    ``AD_CAMPAIGN_NOT_CONFIGURED``; a token known to lack ``sell.marketing`` → 409
    ``MARKETING_SCOPE_MISSING``. Per-product refusals (locked status, no listing, opt-out, no
    rate) are ``SKIPPED`` rows so the rest of the batch still applies. eBay's per-item rejection
    leaves that product's ad columns untouched and is recorded as a ``FAILED`` row.
    """
    campaign_id = require_campaign(db, settings)
    _scope_guard(client)
    defaults = pricing.margin_defaults(db)
    marketplace = settings.ebay_marketplace_id
    chunk_size = resolve_chunk_size(settings)
    wanted = _wanted_ids(product_ids)
    by_id = _load_products(db, wanted)
    calls_before = client.tracker.api_calls

    rows: dict[int, AdBatchRow] = {}
    targets: list[AdTarget] = []
    for product_id in wanted:
        product = by_id.get(product_id)
        if product is None:
            rows[product_id] = _missing_row(product_id)
            continue
        if product.status in AD_LOCKED_STATUSES:
            rows[product_id] = _locked_row(product)
            continue
        listing_id = (product.ebay_listing_id or "").strip()
        if not listing_id:
            rows[product_id] = _no_listing_row(product)
            continue
        override = product.ad_rate_pct
        if override is not None and float(override) == 0.0:
            rows[product_id] = AdBatchRow(
                product_id=product.id,
                sku_code=product.sku_code,
                outcome="SKIPPED",
                code=CODE_RATE_ZERO,
                message="This item is excluded from Promoted Listings (ad rate 0).",
            )
            continue
        rate = pricing.effective_ad_rate_pct(override, defaults["ad_rate_percent"])
        if rate is None:
            rows[product_id] = AdBatchRow(
                product_id=product.id,
                sku_code=product.sku_code,
                outcome="SKIPPED",
                code=CODE_NO_RATE,
                message="Set an ad rate on this item or an account default of at least 2%.",
            )
            continue
        targets.append(
            AdTarget(
                product_id=product.id,
                sku_code=product.sku_code,
                rate_pct=rate,
                listing_id=listing_id,
            )
        )

    if targets:
        responses = create_ads(client, campaign_id, targets, chunk_size=chunk_size)
        _raise_if_scope_denied(responses)
        results = _results_by_sku(responses)
        now = utcnow()
        for target in targets:
            product = by_id[target.product_id]
            listing = _listing_for(product, marketplace)
            result = results.get(target.sku_code)
            if result is not None and result.ok:
                ad_id = (result.ad_id or "").strip() or None
                if listing is not None:
                    listing.ad_id = ad_id or listing.ad_id
                    listing.ad_rate_pct = target.rate_pct
                    listing.ad_status = AdStatus.ACTIVE
                    listing.updated_at = now
                rows[target.product_id] = AdBatchRow(
                    product_id=target.product_id,
                    sku_code=target.sku_code,
                    outcome="SUCCEEDED",
                    ad_id=ad_id,
                    ad_rate_pct=target.rate_pct,
                    ad_status=AdStatus.ACTIVE,
                )
            else:
                rows[target.product_id] = AdBatchRow(
                    product_id=target.product_id,
                    sku_code=target.sku_code,
                    outcome="FAILED",
                    code=CODE_AD_REJECTED,
                    message=_error_message(result, "eBay did not return a result for this ad."),
                    ad_status=listing.ad_status if listing is not None else None,
                )
    if rows:
        db.flush()
    return AdBatchOutcome(
        action="APPLY",
        campaign_id=campaign_id,
        ebay_calls=client.tracker.api_calls - calls_before,
        results=tuple(rows[product_id] for product_id in wanted if product_id in rows),
    )


def remove_ads_for_products(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings,
    product_ids: Sequence[int],
) -> AdBatchOutcome:
    """Remove the ads behind ``product_ids`` by inventory reference (counted calls).

    Only products with an ad on record (``product_listings.ad_id``) are sent: deleting an ad
    that does not exist would spend a call for an eBay error. A successful removal clears the
    rate and records ``REMOVED`` so the drawer stops claiming the item is advertised.
    """
    campaign_id = require_campaign(db, settings)
    _scope_guard(client)
    marketplace = settings.ebay_marketplace_id
    chunk_size = resolve_chunk_size(settings)
    wanted = _wanted_ids(product_ids)
    by_id = _load_products(db, wanted)
    calls_before = client.tracker.api_calls

    rows: dict[int, AdBatchRow] = {}
    targets: list[Product] = []
    for product_id in wanted:
        product = by_id.get(product_id)
        if product is None:
            rows[product_id] = _missing_row(product_id)
            continue
        if product.status in AD_LOCKED_STATUSES:
            rows[product_id] = _locked_row(product)
            continue
        if not (product.ebay_listing_id or "").strip():
            rows[product_id] = _no_listing_row(product)
            continue
        listing = _listing_for(product, marketplace)
        recorded = listing is not None and (
            bool((listing.ad_id or "").strip())
            or (listing.ad_status is not None and listing.ad_status is not AdStatus.REMOVED)
        )
        if not recorded:
            rows[product_id] = AdBatchRow(
                product_id=product.id,
                sku_code=product.sku_code,
                outcome="SKIPPED",
                code=CODE_NO_AD,
                message="No Promoted Listings ad is recorded for this listing.",
            )
            continue
        targets.append(product)

    if targets:
        responses = remove_ads(
            client, campaign_id, [product.sku_code for product in targets], chunk_size=chunk_size
        )
        _raise_if_scope_denied(responses)
        results = _results_by_sku(responses)
        now = utcnow()
        for product in targets:
            listing = _listing_for(product, marketplace)
            result = results.get(product.sku_code)
            if result is not None and result.ok:
                if listing is not None:
                    listing.ad_id = None
                    listing.ad_rate_pct = None
                    listing.ad_status = AdStatus.REMOVED
                    listing.updated_at = now
                rows[product.id] = AdBatchRow(
                    product_id=product.id,
                    sku_code=product.sku_code,
                    outcome="SUCCEEDED",
                    ad_status=AdStatus.REMOVED,
                )
            else:
                rows[product.id] = AdBatchRow(
                    product_id=product.id,
                    sku_code=product.sku_code,
                    outcome="FAILED",
                    code=CODE_AD_REJECTED,
                    message=_error_message(
                        result, "eBay did not return a result for this removal."
                    ),
                    ad_id=listing.ad_id if listing is not None else None,
                    ad_rate_pct=listing.ad_rate_pct if listing is not None else None,
                    ad_status=listing.ad_status if listing is not None else None,
                )
    if rows:
        db.flush()
    return AdBatchOutcome(
        action="REMOVE",
        campaign_id=campaign_id,
        ebay_calls=client.tracker.api_calls - calls_before,
        results=tuple(rows[product_id] for product_id in wanted if product_id in rows),
    )


def sync_ads(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings,
    product_ids: Sequence[int],
) -> AdBatchOutcome:
    """Read the ads behind ``product_ids`` from eBay and mirror them locally (counted calls).

    One ``GET .../ad?listing_ids=…`` per ≤25 listings. A listing with no ad clears the local ad
    columns (it is not advertised) and still counts as a successful read; a listing eBay reports
    fills ``ad_id`` / ``ad_rate_pct`` / ``ad_status`` from eBay's own answer.
    """
    campaign_id = require_campaign(db, settings)
    _scope_guard(client)
    marketplace = settings.ebay_marketplace_id
    chunk_size = resolve_chunk_size(settings)
    wanted = _wanted_ids(product_ids)
    by_id = _load_products(db, wanted)
    calls_before = client.tracker.api_calls

    rows: dict[int, AdBatchRow] = {}
    targets: list[tuple[Product, str]] = []
    for product_id in wanted:
        product = by_id.get(product_id)
        if product is None:
            rows[product_id] = _missing_row(product_id)
            continue
        if product.status in AD_LOCKED_STATUSES:
            rows[product_id] = _locked_row(product)
            continue
        listing_id = (product.ebay_listing_id or "").strip()
        if not listing_id:
            rows[product_id] = _no_listing_row(product)
            continue
        targets.append((product, listing_id))

    if targets:
        records = read_ads(
            client,
            campaign_id,
            [listing_id for _product, listing_id in targets],
            chunk_size=chunk_size,
        )
        now = utcnow()
        for product, listing_id in targets:
            listing = _listing_for(product, marketplace)
            record = records.get(listing_id)
            if record is None:
                if listing is not None:
                    listing.ad_id = None
                    listing.ad_rate_pct = None
                    listing.ad_status = None
                    listing.updated_at = now
                rows[product.id] = AdBatchRow(
                    product_id=product.id,
                    sku_code=product.sku_code,
                    outcome="SUCCEEDED",
                    message="No ad is running for this listing.",
                )
                continue
            if listing is not None:
                listing.ad_id = record.ad_id
                listing.ad_rate_pct = record.rate_pct
                listing.ad_status = record.status
                listing.updated_at = now
            rows[product.id] = AdBatchRow(
                product_id=product.id,
                sku_code=product.sku_code,
                outcome="SUCCEEDED",
                ad_id=record.ad_id,
                ad_rate_pct=record.rate_pct,
                ad_status=record.status,
            )
    if rows:
        db.flush()
    return AdBatchOutcome(
        action="SYNC",
        campaign_id=campaign_id,
        ebay_calls=client.tracker.api_calls - calls_before,
        results=tuple(rows[product_id] for product_id in wanted if product_id in rows),
    )


__all__ = [
    "AD_CAMPAIGN_PATH",
    "AD_LOCKED_STATUSES",
    "AD_RATE_STRATEGY_FIXED",
    "BULK_CREATE_ADS_PATH",
    "BULK_DELETE_ADS_PATH",
    "CAMPAIGN_ADS_PATH",
    "CAMPAIGN_NOT_CONFIGURED_CODE",
    "CAMPAIGN_NOT_FOUND_CODE",
    "CODE_AD_REJECTED",
    "CODE_DISABLED",
    "CODE_NO_AD",
    "CODE_NO_LISTING_ID",
    "CODE_NO_RATE",
    "CODE_NOT_FOUND",
    "CODE_NOT_LINKED",
    "CODE_RATE_ZERO",
    "CODE_SCOPE_MISSING",
    "CODE_STATUS_LOCKED",
    "DEFAULT_CAMPAIGN_NAME",
    "FUNDING_MODEL_CPS",
    "INVENTORY_REFERENCE_TYPE",
    "PROMOTED_LISTINGS_DESCRIPTION",
    "PROMOTED_LISTINGS_KEY",
    "READ_CHUNK_SIZE",
    "REASON_DISABLED",
    "REASON_NOT_LINKED",
    "REASON_SCOPE_MISSING",
    "UPDATE_BID_PATH",
    "AdBatchOutcome",
    "AdBatchRow",
    "AdPlan",
    "AdRecord",
    "AdSkip",
    "AdTarget",
    "CampaignInfo",
    "CampaignOutcome",
    "apply_ads",
    "auto_advertise_enabled",
    "campaign_id_error",
    "campaign_id_for",
    "campaign_info",
    "campaign_ready",
    "create_ads",
    "create_standard_campaign",
    "default_promoted_listings",
    "ensure_campaign",
    "fetch_campaign",
    "find_campaign",
    "format_bid_percentage",
    "normalise_promoted_listings",
    "plan_ads",
    "promoted_listings",
    "read_ads",
    "remove_ads",
    "remove_ads_for_products",
    "require_campaign",
    "sync_ads",
    "update_ad_rate",
    "verify_campaign",
]










