"""FastAPI application factory.

Step 1 startup intentionally performs **zero network I/O**: no Gemini client, no R2
client, no eBay OAuth handshake, and the inbox watcher is not started. Startup only
creates the ``data/`` directory tree and probes the local SQLite file, so the app boots
with every API key blank.
"""

from __future__ import annotations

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
from app.db.base import ping_database

logger = get_logger("main")

DESCRIPTION = """
Local-first eBay listing and inventory management.

**Phase 1 / Step 1** ships the foundation only: schema, migrations and system
endpoints. Image ingestion, QR grouping, AI copy generation and eBay publishing are
delivered in later steps and are not wired up yet.
"""


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Create runtime directories and verify the local database is reachable."""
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
    logger.info("Inbox watcher not started (Step 3). eBay/ R2 clients not created (Steps 5-6).")

    app.state.settings = settings
    app.state.data_paths = paths

    try:
        yield
    finally:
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
