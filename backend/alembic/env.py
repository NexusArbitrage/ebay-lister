"""Alembic environment.

The database URL comes from (in priority order):

1. ``sqlalchemy.url`` set on the Alembic config object (tests do this),
2. the ``db_url`` ``-x`` argument (``alembic -x db_url=... upgrade head``),
3. application settings (``DATABASE_URL`` env var or ``.env``).
"""

from __future__ import annotations

import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import engine_from_config, pool

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import get_settings  # noqa: E402
from app.db.base import Base, ensure_database_parent  # noqa: E402
from app.db.models import MODEL_TABLES  # noqa: E402,F401  (registers all models)

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def get_database_url() -> str:
    """Resolve the database URL for this migration run."""
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return configured

    from_x_argument = context.get_x_argument(as_dictionary=True).get("db_url")
    if from_x_argument:
        return from_x_argument

    return get_settings().database_url


def run_migrations_offline() -> None:
    """Emit SQL to stdout without a DBAPI connection."""
    url = get_database_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        render_as_batch=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """Run migrations against a live connection."""
    url = get_database_url()
    ensure_database_parent(url)

    section = config.get_section(config.config_ini_section) or {}
    section["sqlalchemy.url"] = url

    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()

    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
