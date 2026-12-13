"""eBay cache & auth endpoints (PLAN.md §4.7).

Split into three groups, each with a different call cost — the whole point of the module:

* ``/ebay/auth/*`` — 0 calls to read status, 1 call to force a refresh;
* ``/ebay/sync/*`` — 3 calls (policies), 1–2 calls (category tree), n calls (aspects, ≤ 10);
* ``/ebay/policies``, ``/ebay/categories``, ``/ebay/categories/{id}/aspects`` — 0 calls,
  served entirely from the local cache so the review UI's picker is free to type into;
* ``/ebay/categories/{id}/conditions`` — 0 calls once cached, at most 1 per leaf category:
  Sell Metadata's ``get_item_condition_policies`` is what tells the Condition dropdown which
  grades eBay actually accepts there;
* ``/ebay/postage-presets`` — 0 calls, the parcel classes the pickers offer (P3).
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.db.enums import EbayPolicyType
from app.schemas.ebay import (
    AspectSyncRequest,
    AspectSyncResponse,
    CacheStatus,
    CategoryCacheStatus,
    CategorySyncRequest,
    CategorySyncResponse,
    EbayAspectListResponse,
    EbayAspectRead,
    EbayAuthStatusResponse,
    EbayCategoryRead,
    EbayCategorySearchResponse,
    EbayConditionListResponse,
    EbayConditionRead,
    EbayPolicyListResponse,
    EbayPolicyRead,
    EbayPostagePresetListResponse,
    EbayPostagePresetRead,
    EbayTokenRefreshResponse,
    LocationSyncResponse,
    PolicySyncResponse,
)
from app.services import settings_service
from app.services.ebay import account, locations, mapper, metadata, postage, taxonomy

router = APIRouter(tags=["ebay"])


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
@router.get(
    "/ebay/auth/status",
    response_model=EbayAuthStatusResponse,
    summary="OAuth state, environment and cache freshness (0 eBay calls)",
)
def auth_status(
    db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> EbayAuthStatusResponse:
    """Never refreshes the token: a status poll must not cost an API call."""
    token = client.auth.cached
    policies = account.list_policies(db)
    policy_fetched = max((policy.fetched_at for policy in policies), default=None)
    category_total, category_fetched = taxonomy.category_cache_stats(db)

    return EbayAuthStatusResponse(
        configured=settings.ebay_configured,
        environment=settings.ebay_env,
        marketplace_id=settings.ebay_marketplace_id,
        content_language=settings.ebay_content_language,
        api_base_url=settings.ebay_api_base_url,
        token_present=token is not None and not token.is_expired(),
        token_expires_at=token.expires_at if token is not None else None,
        token_seconds_remaining=token.seconds_remaining() if token is not None else None,
        policy_cache=CacheStatus(items=len(policies), fetched_at=policy_fetched),
        category_cache=CategoryCacheStatus(
            items=category_total,
            fetched_at=category_fetched,
            tree_id=settings.ebay_category_tree_id,
        ),
    )


@router.post(
    "/ebay/auth/refresh",
    response_model=EbayTokenRefreshResponse,
    summary="Force a new access token (1 eBay call)",
)
def refresh_token(settings: SettingsDep, client: EbayClientDep) -> EbayTokenRefreshResponse:
    """Exchange the refresh token now; the token itself is never returned."""
    client.auth.token(force=True)
    token = client.auth.cached
    return EbayTokenRefreshResponse(
        token_present=token is not None,
        expires_at=token.expires_at if token is not None else None,
        seconds_remaining=token.seconds_remaining() if token is not None else None,
        environment=settings.ebay_env,
        marketplace_id=settings.ebay_marketplace_id,
    )


# --------------------------------------------------------------------------- #
# Cache sync (the only routes that write to eBay-backed tables)
# --------------------------------------------------------------------------- #
@router.post(
    "/ebay/sync/policies",
    response_model=PolicySyncResponse,
    summary="Refresh the business policy cache (3 eBay calls)",
)
def sync_policies(
    db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> PolicySyncResponse:
    result = account.sync_policies(db, client, settings=settings)
    db.commit()
    return PolicySyncResponse(
        marketplace_id=result.marketplace_id,
        counts=result.counts,
        total=result.total,
        defaults_applied=result.defaults_applied,
        fetched_at=result.fetched_at,
    )


@router.post(
    "/ebay/sync/location",
    response_model=LocationSyncResponse,
    summary="Create/find the inventory location an offer points at (1–2 eBay calls)",
)
def sync_location(
    db: DbSession, settings: SettingsDep, client: EbayClientDep
) -> LocationSyncResponse:
    """Make ``merchantLocationKey`` usable: list locations, create one if needed, remember it.

    ``bulkCreateOffer`` fails the whole batch when the key does not exist on the account, so a
    fresh sandbox account needs this once. The key is stored in
    ``app_settings['ebay.default_policies']`` and used by every later run.
    """
    result = locations.ensure_merchant_location(db, client, settings=settings)
    db.commit()
    return LocationSyncResponse(
        marketplace_id=settings.ebay_marketplace_id,
        key=result.key,
        created=result.created,
        existing=list(result.existing),
        address=result.address,
        stored=result.stored,
    )


@router.post(
    "/ebay/sync/categories",
    response_model=CategorySyncResponse,
    summary="Refresh the category tree cache (1–2 eBay calls)",
)
def sync_categories(
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    payload: CategorySyncRequest | None = None,
) -> CategorySyncResponse:
    result = taxonomy.sync_categories(
        db,
        client,
        tree_id=payload.tree_id if payload else None,
        settings=settings,
    )
    db.commit()
    return CategorySyncResponse(
        tree_id=result.tree_id,
        marketplace_id=result.marketplace_id,
        categories=result.categories,
        tree_version=result.tree_version,
        fetched_at=result.fetched_at,
    )


@router.post(
    "/ebay/sync/aspects",
    response_model=AspectSyncResponse,
    summary="Fetch item aspects for up to 10 categories (one call each)",
)
def sync_aspects(
    payload: AspectSyncRequest,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
) -> AspectSyncResponse:
    result = taxonomy.sync_category_aspects(
        db, client, payload.category_ids, tree_id=payload.tree_id, settings=settings
    )
    db.commit()
    return AspectSyncResponse(
        tree_id=result.tree_id,
        categories=result.categories,
        aspects=result.aspects,
        per_category=result.per_category,
        fetched_at=result.fetched_at,
    )


# --------------------------------------------------------------------------- #
# Local reads (0 eBay calls)
# --------------------------------------------------------------------------- #
@router.get(
    "/ebay/policies",
    response_model=EbayPolicyListResponse,
    summary="Cached business policies + the ids the publisher would use",
)
def list_policies(db: DbSession, settings: SettingsDep) -> EbayPolicyListResponse:
    """Cached rows plus the effective default ids (settings → cache → env, no raise)."""
    resolved_defaults: dict[str, str] = {}
    stored = settings_service.get_value(db, mapper.DEFAULT_POLICIES_KEY, {}) or {}
    if isinstance(stored, dict):
        resolved_defaults.update(
            {key: str(value) for key, value in stored.items() if str(value).strip()}
        )
    for policy_type in (EbayPolicyType.FULFILLMENT, EbayPolicyType.PAYMENT, EbayPolicyType.RETURN):
        key = policy_type.value.lower()
        if key not in resolved_defaults:
            cached = mapper.cached_policy_ids(db, settings.ebay_marketplace_id)
            if key in cached:
                resolved_defaults[key] = cached[key]

    return EbayPolicyListResponse(
        items=[EbayPolicyRead.model_validate(policy) for policy in account.list_policies(db)],
        defaults=resolved_defaults,
    )


@router.get(
    "/ebay/categories",
    response_model=EbayCategorySearchResponse,
    summary="Search the cached category tree (0 eBay calls)",
)
def search_categories(
    db: DbSession,
    settings: SettingsDep,
    q: str | None = Query(None, description="Name/path substring, or an exact category id"),
    limit: int = Query(taxonomy.DEFAULT_SEARCH_LIMIT, ge=1, le=taxonomy.MAX_SEARCH_LIMIT),
    leaf_only: bool = Query(False, description="Only categories that can hold a listing"),
) -> EbayCategorySearchResponse:
    """The review UI's category picker: fast, local and safe to type into."""
    rows, total = taxonomy.search_categories(
        db,
        q,
        tree_id=settings.ebay_category_tree_id,
        limit=limit * 4 if leaf_only else limit,
    )
    if leaf_only:
        rows = [row for row in rows if row.is_leaf][:limit]
    cached_total, _fetched_at = taxonomy.category_cache_stats(db)
    return EbayCategorySearchResponse(
        items=[EbayCategoryRead.model_validate(row) for row in rows],
        total=total,
        query=q,
        tree_id=settings.ebay_category_tree_id,
        cached=cached_total,
    )


@router.get(
    "/ebay/categories/{category_id}/aspects",
    response_model=EbayAspectListResponse,
    summary="Cached item aspects for one category (auto-syncs once if missing)",
)
def category_aspects(
    category_id: str,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    refresh: bool = Query(False, description="Re-fetch from eBay even when cached"),
) -> EbayAspectListResponse:
    """Reads the cache; syncs once on demand (PLAN.md §4.7) when credentials allow it."""
    aspects = [] if refresh else taxonomy.get_cached_aspects(db, category_id)
    if not aspects and settings.ebay_configured:
        taxonomy.sync_category_aspects(db, client, [category_id], settings=settings)
        db.commit()
        aspects = taxonomy.get_cached_aspects(db, category_id)
    return EbayAspectListResponse(
        category_id=str(category_id),
        items=[EbayAspectRead.model_validate(aspect) for aspect in aspects],
        cached=bool(aspects),
    )


@router.get(
    "/ebay/categories/{category_id}/conditions",
    response_model=EbayConditionListResponse,
    summary="Allowed item conditions for a leaf category (≤ 1 eBay call, then cached)",
)
def category_conditions(
    category_id: str,
    settings: SettingsDep,
    client: EbayClientDep,
    refresh: bool = Query(False, description="Re-fetch from eBay even when cached"),
) -> EbayConditionListResponse:
    """Sell Metadata's ``get_item_condition_policies`` for one leaf category.

    The review UI calls this as soon as a leaf category is picked, which is also what warms
    the mapper's pre-flight check: publishing a grade the category does not publish is a
    ``25002`` on the whole bulk batch, so the list is fetched once per category, not per
    listing. ``cached: false`` with no items means eBay published nothing (or this install has
    no credentials yet) — the dropdown then keeps its preset grades.
    """
    options = metadata.get_item_conditions(
        client, category_id, settings=settings, refresh=refresh
    )
    return EbayConditionListResponse(
        category_id=str(category_id),
        marketplace_id=settings.ebay_marketplace_id,
        items=[
            EbayConditionRead(
                condition_id=option.condition_id,
                condition_code=option.condition_code,
                label=option.label,
            )
            for option in options
        ],
        cached=bool(options),
    )


@router.get(
    "/ebay/postage-presets",
    response_model=EbayPostagePresetListResponse,
    summary="Parcel classes mapped to fulfillment policies (0 eBay calls)",
)
def postage_presets(db: DbSession) -> EbayPostagePresetListResponse:
    """The configured postage presets, normalised, so every editor renders the same list.

    One JSON row (``ebay.postage_presets``) behind both dropdowns — the review form and the
    inventory drawer — instead of each one parsing the document itself. The four built-ins are
    always present (see :func:`app.services.ebay.postage.normalise_postage_presets`), and a
    blank ``fulfillment_policy_id`` means "inherit the account default", which the UI shows as
    such rather than as a broken option.
    """
    document = postage.normalise_postage_presets(
        settings_service.get_value(db, postage.POSTAGE_PRESETS_KEY, None)
    )
    return EbayPostagePresetListResponse(
        default=document["default"],
        items=[
            EbayPostagePresetRead(
                name=preset.name,
                label=preset.label,
                fulfillment_policy_id=preset.fulfillment_policy_id,
                inherits_default=preset.inherits_default,
            )
            for preset in postage.presets(document)
        ],
    )


__all__ = ["router"]
