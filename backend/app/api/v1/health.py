"""System endpoints: liveness, safe configuration snapshot and queue counters.

These are the only routes implemented in Step 1. They touch nothing but the local
SQLite file and the local filesystem — no eBay, Gemini or R2 calls are made here.
"""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Response
from sqlalchemy import func, select

from app import __version__
from app.api.deps import DbSession, SettingsDep
from app.core.paths import get_data_paths
from app.db.base import get_engine, ping_database
from app.db.enums import ProductStatus
from app.models.photo import Photo
from app.models.product import Product
from app.models.sku import Sku
from app.schemas.health import (
    AppConfigResponse,
    ConfigFeatures,
    ConfigPaths,
    DatabaseHealth,
    DataDirsHealth,
    HealthResponse,
    SkuDefaults,
    StatsResponse,
)

router = APIRouter(tags=["system"])

#: ``True`` since Step 3: the inbox watcher is real, so ``features.watcher_enabled``
#: simply mirrors the ``WATCHER_ENABLED`` setting.
WATCHER_IMPLEMENTED = True


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Liveness and dependency health",
    responses={503: {"description": "Database or data directories are unhealthy"}},
)
def health(response: Response, settings: SettingsDep) -> HealthResponse:
    """Report process, SQLite and data-directory health.

    Returns ``200`` when everything is reachable and ``503`` when the database or a
    required directory is missing, so the frontend pill can go red without guessing.
    """
    paths = get_data_paths()
    missing = paths.missing()
    database_ok, database_error = ping_database()

    healthy = database_ok and not missing
    if not healthy:
        response.status_code = 503

    return HealthResponse(
        status="ok" if healthy else "degraded",
        service="ebay-lister-backend",
        version=__version__,
        environment=settings.app_env,
        timestamp=datetime.now(UTC),
        database=DatabaseHealth(
            ok=database_ok,
            dialect=get_engine().dialect.name,
            error=database_error,
        ),
        data_dirs=DataDirsHealth(
            ok=not missing,
            missing=[str(path) for path in missing],
        ),
    )


@router.get(
    "/config",
    response_model=AppConfigResponse,
    summary="Non-secret configuration snapshot",
)
def config(settings: SettingsDep) -> AppConfigResponse:
    """Non-secret configuration for the UI (marketplace, defaults, feature flags)."""
    paths = get_data_paths()
    return AppConfigResponse(
        app_env=settings.app_env,
        version=__version__,
        marketplace_id=settings.ebay_marketplace_id,
        category_tree_id=settings.ebay_category_tree_id,
        currency=settings.ebay_default_currency,
        listing_format=settings.ebay_listing_format,
        default_condition=settings.ebay_default_condition,
        bulk_chunk_size=settings.ebay_bulk_chunk_size,
        vision_provider=settings.vision_provider,
        vision_model=settings.gemini_model,
        label_layout=settings.label_layout,
        sku_defaults=SkuDefaults(
            prefix=settings.sku_default_prefix,
            padding=settings.sku_default_padding,
            separator=settings.sku_separator,
        ),
        features=ConfigFeatures(
            gemini_configured=settings.gemini_configured,
            ebay_configured=settings.ebay_configured,
            r2_configured=settings.r2_configured,
            watcher_enabled=settings.watcher_enabled and WATCHER_IMPLEMENTED,
            xero_configured=settings.xero_configured,
        ),
        paths=ConfigPaths(
            inbox=str(paths.inbox),
            processed=str(paths.processed),
            derived_ai=str(paths.derived_ai),
            labels=str(paths.labels),
        ),
        cors_origins=settings.cors_origin_list,
    )


@router.get("/stats", response_model=StatsResponse, summary="Dashboard counters")
def stats(db: DbSession) -> StatsResponse:
    """Counters for the dashboard, computed on every call (never cached).

    Every status key is present, zeroed when empty, so the UI can render a fixed grid. The
    counters are read straight from the tables the pipeline writes, which is why an approve
    in the review queue shows up here on the very next poll.
    """
    products_by_status = {status.value: 0 for status in ProductStatus}
    rows = db.execute(select(Product.status, func.count()).group_by(Product.status)).all()
    for status, count in rows:
        key = status.value if isinstance(status, ProductStatus) else str(status)
        products_by_status[key] = products_by_status.get(key, 0) + int(count)

    total_products = sum(products_by_status.values())
    total_skus = int(db.execute(select(func.count()).select_from(Sku)).scalar_one())
    total_photos = int(db.execute(select(func.count()).select_from(Photo)).scalar_one())
    orphan_photos = int(
        db.execute(
            select(func.count()).select_from(Photo).where(Photo.product_id.is_(None))
        ).scalar_one()
    )

    return StatsResponse(
        total_products=total_products,
        total_skus=total_skus,
        total_photos=total_photos,
        products_by_status=products_by_status,
        pending_review=products_by_status[ProductStatus.DRAFT.value],
        approved_not_published=products_by_status[ProductStatus.APPROVED.value],
        orphan_photos=orphan_photos,
    )
