"""Engine / session plumbing.

* SQLite is opened with ``PRAGMA foreign_keys=ON`` (off by default in SQLite!) plus WAL
  journaling for concurrent reads while the ingestion worker writes.
* One engine and one session factory are cached per process; tests call
  :func:`reset_engine` after pointing ``DATABASE_URL`` at a temporary database.
* All timestamps are stored as naive UTC datetimes (``utcnow``) because SQLite has no
  timezone type; the API layer formats them with an explicit UTC offset.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

import sqlalchemy as sa
from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import get_settings
from app.core.logging import get_logger

logger = get_logger("db")

#: WAL + foreign keys + sane timeouts applied to every SQLite connection.
SQLITE_PRAGMAS = (
    "PRAGMA foreign_keys=ON",
    "PRAGMA journal_mode=WAL",
    "PRAGMA synchronous=NORMAL",
    "PRAGMA busy_timeout=5000",
)


def utcnow() -> datetime:
    """Current UTC time as a naive datetime (how SQLite stores timestamps)."""
    return datetime.now(UTC).replace(tzinfo=None)


class Base(DeclarativeBase):
    """Declarative base for every ORM model."""


def sqlite_path(database_url: str) -> Path | None:
    """Return the file path behind a SQLite URL, or ``None`` for other/in-memory URLs."""
    if not database_url.startswith("sqlite"):
        return None
    _, separator, tail = database_url.partition("///")
    if not separator or not tail or tail == ":memory:" or tail.startswith("file:"):
        return None
    return Path(tail)


def ensure_database_parent(database_url: str) -> None:
    """Create the parent directory of a file-backed SQLite database."""
    path = sqlite_path(database_url)
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)


def _apply_sqlite_pragmas(dbapi_connection: sqlite3.Connection, _record: object) -> None:
    cursor = dbapi_connection.cursor()
    try:
        for pragma in SQLITE_PRAGMAS:
            with suppress(sqlite3.Error):
                cursor.execute(pragma)
    finally:
        cursor.close()


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    """Process-wide engine for ``settings.database_url``."""
    database_url = get_settings().database_url
    ensure_database_parent(database_url)

    connect_args: dict[str, object] = {}
    if database_url.startswith("sqlite"):
        connect_args["check_same_thread"] = False

    engine = create_engine(
        database_url,
        future=True,
        pool_pre_ping=True,
        connect_args=connect_args,
    )
    if database_url.startswith("sqlite"):
        event.listen(engine, "connect", _apply_sqlite_pragmas)
    logger.debug("Created engine for %s", database_url)
    return engine


@lru_cache(maxsize=1)
def get_session_factory() -> sessionmaker[Session]:
    """Process-wide session factory bound to :func:`get_engine`."""
    return sessionmaker(
        bind=get_engine(),
        class_=Session,
        autoflush=False,
        expire_on_commit=False,
    )


def get_db() -> Iterator[Session]:
    """FastAPI dependency yielding a request-scoped session."""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.close()


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope for background jobs and scripts."""
    session = get_session_factory()()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def ping_database() -> tuple[bool, str | None]:
    """Return ``(ok, error_message)`` after a trivial round-trip to the database."""
    try:
        with get_engine().connect() as connection:
            connection.execute(text("SELECT 1"))
        return True, None
    except Exception as exc:  # pragma: no cover - defensive
        return False, str(exc)


def table_names(engine: Engine | None = None) -> set[str]:
    """Names of all tables currently present in the database."""
    target = engine or get_engine()
    return set(sa.inspect(target).get_table_names())


def reset_engine() -> None:
    """Dispose and forget the cached engine/session factory (used by tests)."""
    if get_engine.cache_info().currsize:
        with suppress(Exception):
            get_engine().dispose()
    get_session_factory.cache_clear()
    get_engine.cache_clear()
