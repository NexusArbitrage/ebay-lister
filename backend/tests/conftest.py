"""Pytest fixtures.

The environment is configured *before* ``app`` is imported, because settings and the
SQLAlchemy engine are process-wide caches. Every test therefore runs against a throwaway
SQLite file that was built by the real Alembic migration — never against ``data/``.
"""

from __future__ import annotations

import os
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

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
        "R2_ACCOUNT_ID": "",
        "R2_BUCKET": "",
        "R2_ACCESS_KEY_ID": "",
        "R2_SECRET_ACCESS_KEY": "",
        "R2_PUBLIC_BASE_URL": "",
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
