"""FastAPI application factory.

Startup performs no blocking network I/O: the Google SDK client is built lazily on the
first generation, and the optional ``GEMINI_VALIDATE_MODEL_ON_STARTUP`` probe runs in a
background thread so a slow or unreachable API never delays boot. Startup does create the
``data/`` tree, probe the local SQLite file, seed the prompt template + SEO rules (Step 4)
and — when ``WATCHER_ENABLED`` is set — start the inbox watcher (Step 3). The eBay poller is
opt-in too: it only starts when ``EBAY_BACKGROUND_SYNC_MINUTES`` is greater than zero, and the
Vinted (Dotb) poller only when ``VINTED_BACKGROUND_SYNC_MINUTES`` is greater than zero.
"""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import API_PREFIX, __version__
from app.api.v1.router import api_router
from app.core.config import Settings, get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.core.paths import get_data_paths
from app.db.base import ping_database, session_scope
from app.services import ai_job_service, prompt_service
from app.services.vision import get_vision_provider
from app.workers.db_backup import reset_backup_worker, start_default_backup_worker
from app.workers.ebay_sync import reset_sync_worker, start_default_sync_worker
from app.workers.vinted_sync import (
    reset_vinted_sync_worker,
    start_default_vinted_sync_worker,
)
from app.workers.watcher import reset_watcher, start_default_watcher

logger = get_logger("main")

DESCRIPTION = """
Local-first eBay listing and inventory management.

**Steps 1-6** ship the whole Phase 1 pipeline: schema and migrations, QR SKU labels, photo
ingestion, the Vision AI listing engine, the local review queue, and the R2 + call-efficient
eBay publisher (`3 × ⌈N/25⌉` API calls per run, metered and recorded on every run).
The Phase 2 webhook receiver and listings dashboard are registered as `501` stubs.
"""


def _seed_ai_defaults() -> None:
    """Idempotently seed ``listing.seo_rules`` and the default prompt template."""
    try:
        with session_scope() as db:
            prompt_service.ensure_seeded(db)
    except Exception:  # noqa: BLE001 - a stale schema must not stop the API from booting
        logger.warning(
            "Could not seed the prompt template / SEO rules; run `make migrate`.", exc_info=True
        )


def _probe_gemini_model(settings: Settings) -> None:
    """Background check that ``GEMINI_MODEL`` exists for the configured key."""
    try:
        provider = get_vision_provider(settings)
    except ValueError as exc:
        logger.warning("Vision provider misconfigured: %s", exc)
        return
    validate = getattr(provider, "validate_model", None)
    if validate is None:  # the fake provider has nothing to validate
        return
    ok, detail = validate()
    if ok:
        logger.info("Gemini model %r is available (%s)", settings.gemini_model, detail)
    else:
        logger.warning("Gemini model %r could not be verified: %s", settings.gemini_model, detail)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Prepare runtime state: directories, database probe and the inbox watcher."""
    settings = get_settings()
    paths = get_data_paths().ensure()

    logger.info(
        "Starting ebay-lister %s (env=%s, data=%s)",
        __version__,
        settings.app_env,
        paths.root,
    )

    database_ok, database_error = ping_database()
    if database_ok:
        logger.info("SQLite reachable at %s (WAL, foreign_keys=ON)", settings.database_url)
    else:
        logger.warning(
            "Database not reachable at %s (%s). Run `make migrate` to create it.",
            settings.database_url,
            database_error,
        )

    if not settings.gemini_api_key:
        logger.info("GEMINI_API_KEY is empty: vision features stay disabled (no calls made).")
    if settings.ebay_configured:
        logger.info(
            "eBay configured for %s (network calls only on publish/sync%s).",
            settings.ebay_env,
            ", plus the background sync" if settings.ebay_background_sync_enabled else "",
        )
    else:
        logger.info("eBay credentials are empty: publishing stays disabled (no calls made).")
    if settings.r2_configured:
        logger.info("Cloudflare R2 configured for bucket %s.", settings.r2_bucket)
    else:
        logger.info("R2 credentials are empty: a local fake image host is used instead.")
    if settings.dotb_configured:
        logger.info(
            "Vinted via Dotb configured (read-only%s).",
            ", plus the background sync" if settings.vinted_background_sync_enabled else "",
        )
    else:
        logger.info("DOTB_API_TOKEN is empty: the Vinted mirror stays empty (no calls made).")

    _seed_ai_defaults()

    if settings.gemini_configured and settings.gemini_validate_model_on_startup:
        threading.Thread(
            target=_probe_gemini_model, args=(settings,), name="gemini-probe", daemon=True
        ).start()

    app.state.settings = settings
    app.state.data_paths = paths
    app.state.watcher = start_default_watcher(settings, paths)
    # Off unless EBAY_BACKGROUND_SYNC_MINUTES > 0: an idle app makes no eBay calls at all.
    app.state.sync_worker = start_default_sync_worker(settings)
    # Off unless VINTED_BACKGROUND_SYNC_MINUTES > 0: an idle app makes no Dotb calls at all.
    app.state.vinted_sync_worker = start_default_vinted_sync_worker(settings)
    # Daily SQLite backup: off when R2_BACKUP_ENABLED=false or R2_BACKUP_* is blank.
    app.state.backup_worker = start_default_backup_worker(settings)

    try:
        yield
    finally:
        reset_backup_worker()
        reset_vinted_sync_worker()
        reset_sync_worker()
        reset_watcher()
        ai_job_service.reset_jobs()
        logger.info("Shutting down ebay-lister backend")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application (used by uvicorn and by the tests)."""
    resolved = settings or get_settings()
    configure_logging(resolved.app_log_level)

    app = FastAPI(
        title="eBay Lister API",
        description=DESCRIPTION,
        version=__version__,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved.cors_origin_list,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    register_exception_handlers(app)
    app.include_router(api_router, prefix=API_PREFIX)

    return app


app = create_app()
