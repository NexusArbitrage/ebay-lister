"""eBay cache & auth endpoints (PLAN.md §4.7).

Split into three groups, each with a different call cost — the whole point of the module:

* ``/ebay/auth/*`` — 0 calls to read status, 1 call to force a refresh;
* ``/ebay/sync/*`` — 3 calls (policies), 1–2 calls (category tree), n calls (aspects, ≤ 10);
* ``/ebay/policies``, ``/ebay/categories``, ``/ebay/categories/{id}/aspects`` — 0 calls,
  served entirely from the local cache so the review UI's picker is free to type into;
* ``/ebay/categories/{id}/conditions`` — 0 calls once cached, at most 1 per leaf category:
  Sell Metadata's ``get_item_condition_policies`` is what tells the Condition dropdown which
  grades eBay actually accepts there;
* ``/ebay/postage-presets`` — 0 calls, the parcel classes the pickers offer (P3);
* ``/ebay/comps/link`` — 0 calls, a link into eBay UK's sold/completed search (P5), with an
  optional ``q`` override for an owner-typed phrase;
* ``/ebay/comps`` — exactly 1 Browse call, and only when the owner asks: active *asking* prices,
  clearly labelled, because sold prices are a partner-only API this app cannot reach (P5). Its
  optional body carries the same ``query`` override.
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.api.deps import DbSession, EbayClientDep, SettingsDep
from app.db.enums import EbayPolicyType
from app.models.product import Product
from app.schemas.ebay import (
    AspectSyncRequest,
    AspectSyncResponse,
    CacheStatus,
    CategoryCacheStatus,
    CategorySyncRequest,
    CategorySyncResponse,
    CompsRequest,
    EbayAspectListResponse,
    EbayAspectRead,
    EbayAuthStatusResponse,
    EbayCategoryRead,
    EbayCategorySearchResponse,
    EbayCompRead,
    EbayCompsLinkResponse,
    EbayCompsSnapshotResponse,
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
from app.services import listing_service, settings_service
from app.services.ebay import account, comps, locations, mapper, metadata, postage, taxonomy
from app.services.ebay.errors import EbayError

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
        marketing_scope=client.auth.has_marketing_scope,
        marketing_reauth_required=client.auth.has_marketing_scope is False,
        finances_scope=client.auth.has_finances_scope,
        finances_reauth_required=client.auth.has_finances_scope is False,
        finances_signing_key_configured=settings.ebay_signing_configured,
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
        marketing_scope=client.auth.has_marketing_scope,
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
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    refresh: bool = Query(False, description="Re-fetch from eBay even when cached"),
) -> EbayConditionListResponse:
    """Sell Metadata's ``get_item_condition_policies`` for one leaf category.

    The review UI calls this as soon as a leaf category is picked, which is also what warms
    the mapper's pre-flight check: publishing a grade the category does not publish is a
    ``25002`` on the whole bulk batch, so the list is fetched once per category, not per
    listing. The answer is written through to ``ebay_category_conditions`` (migration ``0021``),
    so the publish run — a different process — reads it with 0 calls. ``cached: false`` with no
    items means eBay published nothing (or this install has no credentials yet) — the dropdown
    then keeps its preset grades.
    """
    options = metadata.get_item_conditions(
        client, category_id, settings=settings, refresh=refresh, db=db
    )
    db.commit()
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


# --------------------------------------------------------------------------- #
# Comps (P5) — a free sold search link, plus opt-in asking prices
# --------------------------------------------------------------------------- #
def _comps_link(product: Product, query: str | None = None) -> EbayCompsLinkResponse:
    """The sold-search link for one product: the owner's override, else the generated phrase.

    Both routes go through here, so the sold URL and the Browse ``q`` parameter can never drift
    apart: the same resolved string is searched in each. A blank (or punctuation-only) override
    falls back to :func:`app.services.ebay.comps.comp_query`.
    """
    default_query = comps.comp_query(product)
    effective = comps.normalise_query(query) or default_query
    return EbayCompsLinkResponse(
        product_id=product.id,
        query=effective,
        default_query=default_query,
        url=comps.sold_comps_url(effective, category_id=product.category_id) if effective else None,
        category_id=product.category_id,
    )


@router.get(
    "/ebay/comps/link",
    response_model=EbayCompsLinkResponse,
    summary="Sold/completed search link for one product (0 eBay calls)",
    responses={404: {"description": "No such product"}},
)
def comps_sold_link(
    product_id: int,
    db: DbSession,
    q: str | None = Query(
        default=None,
        max_length=200,
        description="Owner-typed search phrase; omit or leave blank to use the generated one",
    ),
) -> EbayCompsLinkResponse:
    """The free half of comps: eBay UK's own sold archive, filtered to completed sales.

    Nothing is fetched and nothing is cached: opening the URL is what reads eBay, so the
    number is as current as the browser's next page load and costs no API quota. ``q`` swaps the
    phrase (an MPN beats an SEO title) without touching the listing's own title.
    """
    return _comps_link(listing_service.get_product(db, product_id), q)


@router.post(
    "/ebay/comps",
    response_model=EbayCompsSnapshotResponse,
    summary="Active asking prices for one product (1 eBay call)",
    responses={404: {"description": "No such product"}},
)
def comps_snapshot(
    product_id: int,
    db: DbSession,
    settings: SettingsDep,
    client: EbayClientDep,
    payload: CompsRequest | None = None,
    limit: int = Query(comps.DEFAULT_LIMIT, ge=1, le=comps.MAX_LIMIT),
) -> EbayCompsSnapshotResponse:
    """One Browse search for fixed-price asking prices — never sold prices, and never hidden.

    A failure is **degraded, not raised**: missing credentials, missing Browse approval or an
    exhausted quota all come back as ``available=False`` with eBay's message, because the sold
    link in the same response still answers the owner's question for free. An optional body's
    ``query`` overrides the generated phrase for both the search and the returned link.
    """
    product = listing_service.get_product(db, product_id)
    link = _comps_link(product, payload.query if payload else None)
    calls_before = client.tracker.api_calls

    try:
        snapshot = comps.active_comps(
            client, link.query, marketplace_id=settings.ebay_marketplace_id, limit=limit
        )
    except EbayError as exc:
        return EbayCompsSnapshotResponse(
            product_id=product_id,
            query=link.query,
            marketplace_id=settings.ebay_marketplace_id,
            notice=comps.ACTIVE_ONLY_NOTICE,
            ebay_calls=client.tracker.api_calls - calls_before,
            available=False,
            error=str(exc),
            link=link,
        )

    return EbayCompsSnapshotResponse(
        product_id=product_id,
        query=snapshot.query,
        marketplace_id=snapshot.marketplace_id,
        kind="active",
        notice=snapshot.notice,
        items=[
            EbayCompRead(
                title=item.title,
                price_cents=item.price_cents,
                currency=item.currency,
                condition=item.condition,
                url=item.url,
                image_url=item.image_url,
                location=item.location,
            )
            for item in snapshot.items
        ],
        total=snapshot.total,
        median_price_cents=snapshot.median_price_cents,
        low_price_cents=snapshot.low_price_cents,
        high_price_cents=snapshot.high_price_cents,
        ebay_calls=client.tracker.api_calls - calls_before,
        available=snapshot.error is None,
        error=snapshot.error,
        link=link,
    )



__all__ = ["router"]
