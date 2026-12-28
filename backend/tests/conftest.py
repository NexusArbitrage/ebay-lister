"""Pytest fixtures.

The environment is configured *before* ``app`` is imported, because settings and the
SQLAlchemy engine are process-wide caches. Every test therefore runs against a throwaway
SQLite file that was built by the real Alembic migration — never against ``data/``.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

BACKEND_ROOT = Path(__file__).resolve().parents[1]

_TMP_ROOT = Path(tempfile.mkdtemp(prefix="ebay-lister-tests-"))
_TEST_DATA_DIR = _TMP_ROOT / "data"
_TEST_DB_PATH = _TEST_DATA_DIR / "db" / "app.db"
_TEST_DB_PATH.parent.mkdir(parents=True, exist_ok=True)

os.environ.update(
    {
        "APP_ENV": "test",
        "DATABASE_URL": f"sqlite:///{_TEST_DB_PATH}",
        "DATA_DIR": str(_TEST_DATA_DIR),
        "WATCHER_ENABLED": "false",
        "VISION_PROVIDER": "fake",
        # Blank credentials prove the app boots with no external integrations.
        "GEMINI_API_KEY": "",
        "EBAY_CLIENT_ID": "",
        "EBAY_CLIENT_SECRET": "",
        "EBAY_REFRESH_TOKEN": "",
        # Blank so a developer's real signing key never signs or leaks into the suite.
        "EBAY_SIGNING_KEY_ID": "",
        "EBAY_SIGNING_JWE": "",
        "EBAY_SIGNING_PRIVATE_KEY": "",
        "R2_ACCOUNT_ID": "",
        "R2_BUCKET": "",
        "R2_ACCESS_KEY_ID": "",
        "R2_SECRET_ACCESS_KEY": "",
        "R2_PUBLIC_BASE_URL": "",
        # Daily backups: blank bucket (unconfigured) and off, so no worker or upload can run.
        "R2_BACKUP_ENABLED": "false",
        "R2_BACKUP_BUCKET": "",
        "R2_BACKUP_KEY_PREFIX": "db/",
        "R2_BACKUP_INTERVAL_HOURS": "24",
        "R2_BACKUP_RETENTION_DAYS": "30",
        # Xero (P2-9): dormant by default — blank credentials, push gate closed. A developer's
        # real Xero app in ``backend/.env`` must never reach the suite.
        "XERO_CLIENT_ID": "",
        "XERO_CLIENT_SECRET": "",
        "XERO_PUSH_ENABLED": "false",
        "XERO_PUSH_STATUS": "AUTHORISED",
        "XERO_REDIRECT_URI": "http://127.0.0.1:8000/api/v1/xero/callback",
        # Vinted via Dotb (P2-12): dormant by default — blank token and webhook secret, both
        # write gates closed, no poller. A developer's real token in ``backend/.env`` must
        # never reach the suite (and nothing here ever calls dotb.io).
        "DOTB_API_TOKEN": "",
        "DOTB_API_BASE_URL": "https://dotb.io/api/public/v1",
        "DOTB_WEBHOOK_SECRET": "",
        "DOTB_API_SCOPES": "accounts_read orders_read items_read",
        "VINTED_WRITE_ENABLED": "false",
        "VINTED_DIRECT_PUBLISH_ENABLED": "false",
        "VINTED_REQUEST_TIMEOUT_SECONDS": "5",
        "VINTED_SYNC_LOOKBACK_DAYS": "60",
        "VINTED_SYNC_OVERLAP_DAYS": "2",
        "VINTED_CLEAR_HOLD_DAYS": "14",
        "VINTED_MAX_ORDER_REFRESHES": "50",
        "VINTED_BACKGROUND_SYNC_MINUTES": "0",
        # --- Hermetic configuration -------------------------------------
        # A developer's real ``backend/.env`` (sandbox credentials, another marketplace, an R2
        # bucket, a different vision model) must never reach the suite: pydantic-settings gives
        # ``os.environ`` priority over the ``.env`` file, so pinning every knob the tests assert
        # on is what makes the results identical on a blank machine and on a configured one.
        "CORS_ORIGINS": "http://127.0.0.1:5173,http://localhost:5173",
        "EBAY_ENV": "sandbox",
        "EBAY_REDIRECT_URI": "",
        "EBAY_MARKETPLACE_ID": "EBAY_US",
        "EBAY_CATEGORY_TREE_ID": "0",
        "EBAY_LISTING_FORMAT": "fixed_price",
        "EBAY_DEFAULT_CONDITION": "USED_EXCELLENT",
        "EBAY_DEFAULT_CURRENCY": "USD",
        "EBAY_BULK_CHUNK_SIZE": "25",
        "EBAY_MAX_IMAGES_PER_LISTING": "12",
        # Inventory sync: pinned so the call count a test asserts cannot depend on a .env.
        "EBAY_SYNC_PAGE_SIZE": "100",
        "EBAY_SYNC_MAX_PAGES": "20",
        "EBAY_SALES_LOOKBACK_DAYS": "60",
        "EBAY_SYNC_MISSING_GRACE_MINUTES": "60",
        # The poller is opt-in; a developer's `.env` that enables it must not start a thread here.
        "EBAY_BACKGROUND_SYNC_MINUTES": "0",
        # No sleeps and no long hangs: the fake transports answer immediately.
        "EBAY_MAX_RETRIES": "0",
        "EBAY_RETRY_BACKOFF_SECONDS": "0",
        "EBAY_REQUEST_TIMEOUT_SECONDS": "5",
        "EBAY_MERCHANT_LOCATION_KEY": "",
        # Blank so the country derives from the pinned EBAY_US marketplace, never a
        # developer's .env (e.g. EBAY_MERCHANT_LOCATION_COUNTRY=GB).
        "EBAY_MERCHANT_LOCATION_COUNTRY": "",
        "EBAY_FULFILLMENT_POLICY_ID": "",
        "EBAY_PAYMENT_POLICY_ID": "",
        "EBAY_RETURN_POLICY_ID": "",
        "GEMINI_MODEL": "gemini-3.5-flash-lite",
        # Printed-code identify → resolve pre-pass (prompt v5): pinned so a developer's .env
        # cannot switch it off (or change the guardrail) for the suite.
        "GEMINI_MODEL_LOOKUP_ENABLED": "true",
        "GEMINI_LOOKUP_MIN_CONFIDENCE": "0.6",
        "GEMINI_LOOKUP_NO_MATCH_TTL_DAYS": "30",
        # Vision retries: a zero backoff means the failure paths a test exercises never sleep,
        # and a blank fallback model keeps a developer's .env from changing the recorded model.
        "GEMINI_MAX_RETRIES": "2",
        "GEMINI_FALLBACK_MODEL": "",
        "GEMINI_FALLBACK_MAX_RETRIES": "1",
        "GEMINI_RETRY_BACKOFF_SECONDS": "0",
        "GEMINI_RETRY_MAX_BACKOFF_SECONDS": "12",
        "GEMINI_RETRY_JITTER": "0.5",
        "LABEL_LAYOUT": "avery_5160",
        "SKU_DEFAULT_PREFIX": "SKU",
        "SKU_DEFAULT_PADDING": "4",
        "SKU_SEPARATOR": "-",
        # Runtime directories stay under the throwaway root, whatever ``.env`` overrides say.
        "INBOX_DIR": str(_TEST_DATA_DIR / "inbox"),
        "PROCESSED_DIR": str(_TEST_DATA_DIR / "processed"),
        "DERIVED_DIR": str(_TEST_DATA_DIR / "derived"),
        "LABELS_DIR": str(_TEST_DATA_DIR / "labels"),
        "LOG_DIR": str(_TEST_DATA_DIR / "logs"),
    }
)


def alembic_config() -> Config:
    """Alembic config pointed at the temporary test database."""
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{_TEST_DB_PATH}")
    return config


@pytest.fixture(scope="session")
def alembic_cfg() -> Config:
    """Alembic config object for tests that re-run migrations."""
    return alembic_config()


@pytest.fixture(scope="session")
def migrated_db_path() -> Path:
    """Run ``alembic upgrade head`` once per test session."""
    from app.core.config import get_settings
    from app.core.paths import get_data_paths
    from app.db.base import reset_engine

    get_settings.cache_clear()
    get_data_paths.cache_clear()
    reset_engine()

    command.upgrade(alembic_config(), "head")
    return _TEST_DB_PATH


@pytest.fixture(scope="session")
def engine(migrated_db_path: Path):
    """Engine bound to the migrated test database."""
    from app.db.base import get_engine

    return get_engine()


@pytest.fixture(scope="session")
def client(migrated_db_path: Path) -> Iterator[TestClient]:
    """Test client with the real app (lifespan included)."""
    from app.main import create_app

    application = create_app()
    with TestClient(application) as test_client:
        yield test_client


@pytest.fixture
def inbox() -> Path:
    """The ingestion inbox of the throwaway test data directory."""
    from app.core.paths import get_data_paths

    return get_data_paths().inbox


@pytest.fixture
def db_session(migrated_db_path: Path) -> Iterator[Session]:
    """Function-scoped ORM session against the migrated test database."""
    from app.db.base import get_session_factory

    session = get_session_factory()()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


#: Tables Steps 2+ write to. Cleared child-first so foreign keys stay satisfied.
_MUTABLE_TABLES = (
    "backup_runs",
    "xero_documents",
    "xero_connections",
    # The Stage 2A listing bridge points at both ``products`` and ``vinted_accounts``.
    "vinted_listings",
    "vinted_invoices",
    "vinted_order_items",
    "vinted_events",
    "vinted_orders",
    "vinted_payout_adjustments",
    "vinted_payouts",
    "vinted_accounts",
    "vinted_sync_runs",
    "photos",
    # The identify / lookup caches: a verified code set must not leak into the next test, or a
    # test that expects a paid lookup would silently read its neighbour's cached answer.
    "ai_identifications",
    "ai_model_lookups",
    "ai_generations",
    "publish_items",
    "product_status_history",
    "ebay_transaction_fees",
    "ebay_finance_transactions",
    "ebay_payouts",
    "ebay_finance_sync_runs",
    "listing_sync_changes",
    "inventory_sync_runs",
    "product_listings",
    "dispatch_units",
    "ebay_notifications",
    "ebay_category_suggestions",
    "ebay_category_aspects",
    "ebay_category_conditions",
    "ebay_categories",
    "ebay_policies",
    "publish_runs",
    "ingestion_runs",
    "products",
    "skus",
    "sku_batches",
)


@pytest.fixture(autouse=True)
def reset_mutable_tables(migrated_db_path: Path) -> Iterator[None]:
    """Restore the seeded state after every test.

    SKU numbers are global, so a test that issues labels would otherwise shift the codes
    every later test sees. This keeps each test independent without a per-test database.
    """
    yield

    from app.core.paths import get_data_paths
    from app.db.base import get_engine
    from sqlalchemy import text

    with get_engine().begin() as connection:
        for table in _MUTABLE_TABLES:
            connection.execute(text(f"DELETE FROM {table}"))
        connection.execute(text("DELETE FROM sku_sequences WHERE prefix <> 'SKU'"))
        connection.execute(
            text(
                "UPDATE sku_sequences SET next_number = 1, separator = '-', padding = 4 "
                "WHERE prefix = 'SKU'"
            )
        )

    for pdf in get_data_paths().labels.glob("*.pdf"):
        pdf.unlink(missing_ok=True)

    _clear_photo_tree()


@pytest.fixture(autouse=True)
def restore_ai_settings(migrated_db_path: Path) -> Iterator[None]:
    """Put the seeded SEO rules, prompt template and eBay policy defaults back.

    Step 4's settings are global rows (one ``listing.seo_rules``, one active template) and
    Step 6's ``ebay.default_policies`` is written by the policy sync, so a test that edits any
    of them would otherwise change what later tests see.
    """
    yield

    from app.db.base import session_scope
    from app.services import (
        finances_service,
        pricing,
        prompt_service,
        settings_service,
        vinted_service,
    )
    from app.services.ebay import marketing, postage
    from app.services.ebay.mapper import DEFAULT_POLICIES_KEY
    from app.services.vision import DEFAULT_SEO_RULES
    from app.services.xero import payload as xero_payload

    with session_scope() as db:
        settings_service.set_value(
            db,
            settings_service.SEO_RULES_KEY,
            dict(DEFAULT_SEO_RULES),
            description=settings_service.SEO_RULES_DESCRIPTION,
        )
        settings_service.set_value(
            db,
            DEFAULT_POLICIES_KEY,
            {"fulfillment": "", "payment": "", "return": "", "merchant_location_key": ""},
            description="eBay policy ids used by the publisher (PLAN.md §3.3).",
        )
        # Parcel classes are global too: a test that maps a preset to a policy id must not
        # change which postage the next test publishes under.
        settings_service.set_value(
            db,
            postage.POSTAGE_PRESETS_KEY,
            postage.default_postage_presets(),
            description=postage.POSTAGE_PRESETS_DESCRIPTION,
        )
        # The margin assumptions are one global row, so a test that tunes the fee % must not
        # change what the next test's margin report says.
        settings_service.set_value(
            db,
            pricing.MARGIN_DEFAULTS_KEY,
            pricing.default_margin_defaults(),
            description=pricing.MARGIN_DEFAULTS_DESCRIPTION,
        )
        # The Promoted Listings campaign link is one global row too: a test that links a
        # campaign (or turns auto-advertise off) must not change what the next test publishes.
        settings_service.set_value(
            db,
            marketing.PROMOTED_LISTINGS_KEY,
            marketing.default_promoted_listings(),
            description=marketing.PROMOTED_LISTINGS_DESCRIPTION,
        )
        # The two-way sync policy (migration 0013) is one global row too: a test that edits
        # the grace window or auto-pull switch must not change the next test's sync.
        settings_service.set_value(
            db,
            settings_service.SYNC_POLICY_KEY,
            settings_service.default_sync_policy(),
            description=settings_service.SYNC_POLICY_DESCRIPTION,
        )
        # The UK VAT assumptions (migration 0014) are one global row too: a test that switches
        # to STANDARD or edits the flat rate must not change the next test's profit maths.
        settings_service.set_value(
            db,
            finances_service.VAT_SETTINGS_KEY,
            finances_service.default_vat_settings(),
            description=finances_service.VAT_SETTINGS_DESCRIPTION,
        )
        # The Xero LMB40-LMB49 mapping (migration 0016) is one global row too: a test that
        # verifies it, points a slot elsewhere or enables COGS must not change the next test.
        settings_service.set_value(
            db,
            xero_payload.XERO_MAPPING_KEY,
            xero_payload.default_xero_mapping(),
            description=xero_payload.XERO_MAPPING_DESCRIPTION,
        )
        # The two Vinted documents (migration 0018) are global rows too: a test that edits the
        # seller identity or the invoicing counters must not change what the next test sees.
        settings_service.set_value(
            db,
            vinted_service.SELLER_IDENTITY_KEY,
            vinted_service.default_seller_identity(),
            description=vinted_service.SELLER_IDENTITY_DESCRIPTION,
        )
        settings_service.set_value(
            db,
            vinted_service.VINTED_INVOICING_KEY,
            vinted_service.default_vinted_invoicing(),
            description=vinted_service.VINTED_INVOICING_DESCRIPTION,
        )
        # The Stage 2A listing defaults / pacing document (migration 0026) is one global row
        # too: a test that opts a selling account in or edits the publish window must not
        # change which account (or window) the next test starts from.
        settings_service.set_value(
            db,
            vinted_service.VINTED_LISTING_KEY,
            vinted_service.default_vinted_listing(),
            description=vinted_service.VINTED_LISTING_DESCRIPTION,
        )
        prompt_service.seed_default_template(db)


@pytest.fixture(autouse=True)
def reset_ebay_condition_cache(migrated_db_path: Path) -> Iterator[None]:
    """Drop the in-process Sell Metadata cache after every test.

    ``app.services.ebay.metadata`` keeps each category's allowed condition grades in memory
    (that is what lets the mapper validate with no network call). It is process-wide state, so
    the SQLite reset above would not touch it — a test that warms category ``15687`` must not
    change what the next test publishes.
    """
    yield

    from app.services.ebay import metadata

    metadata.reset_condition_cache()


@pytest.fixture(autouse=True)
def reset_vinted_taxonomy_cache(migrated_db_path: Path) -> Iterator[None]:
    """Drop the one-hour Vinted taxonomy cache after every test.

    ``app.services.vinted.taxonomy`` keeps catalogs, options, brands and colors in memory for
    an hour (that is what makes a listing form cost one call a day), so a test that warms
    country ``GB`` must not change what the next test's ``GET /vinted/taxonomy/catalogs``
    reports as ``cached``.
    """
    yield

    from app.services.vinted import taxonomy

    taxonomy.reset_taxonomy_cache()


def _clear_photo_tree() -> None:
    """Remove ingested photos, derived images and leftovers from the test inbox.

    Only the *contents* go: the directory skeleton is recreated immediately, because
    ``derived/thumbs`` and ``derived/ai`` are part of the app's required layout and the
    health check reports ``503`` when one of them is missing.
    """
    from app.core.paths import get_data_paths

    paths = get_data_paths()
    for directory in (paths.inbox, paths.processed, paths.derived):
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if entry.is_dir():
                shutil.rmtree(entry, ignore_errors=True)
            else:
                entry.unlink(missing_ok=True)
    paths.ensure()
