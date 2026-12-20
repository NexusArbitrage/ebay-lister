"""Daily SQLite → private Cloudflare R2 backups (roadmap P2-11).

One backup is a straight pipeline, and each step exists for a reason:

1. **Online snapshot** — ``sqlite3.Connection.backup()`` copies a *consistent* database through
   SQLite's own pager, so a WAL-mode app can keep writing while the copy runs
   (``shutil.copy`` could capture a torn database plus a half-applied ``-wal``).
2. **Integrity check** — ``PRAGMA integrity_check`` on the *snapshot* (not the live file)
   proves the copy is readable before it is shipped anywhere.
3. **Gzip + SHA-256** — a small deterministic archive and the digest the restore CLI verifies
   against the object's ``sha256`` metadata.
4. **Upload** — into a **private** bucket, addressed with the same R2 credentials the image
   host uses. Nothing here ever hands out a public URL.
5. **Retention** — age-based pruning of archives older than ``R2_BACKUP_RETENTION_DAYS``; the
   archive just uploaded and the newest object in the bucket are never deleted.

Locking and transactions:

* A process-wide non-reentrant lock means one backup at a time; a second caller gets
  ``409 BACKUP_IN_PROGRESS`` instead of stacking two snapshots and two uploads.
* The ``RUNNING`` audit row is committed **before** any file or network work, and the terminal
  state is written in its own short transaction afterwards. No SQLite write lock is held
  while a multi-megabyte snapshot is gzipped and uploaded.
"""

from __future__ import annotations

import gzip
import hashlib
import shutil
import sqlite3
import tempfile
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError
from app.core.logging import get_logger
from app.db.base import sqlite_path, utcnow
from app.db.enums import BackupStatus, BackupTrigger
from app.models.backup import BackupRun
from app.services.storage.r2_backup import BackupStore

logger = get_logger("backups")

#: File name of the gzipped snapshot inside the bucket (and of ``--out`` suggestions).
ARCHIVE_SUFFIX = ".sqlite3.gz"

#: Process-wide guard: holding it *is* "a backup is in progress".
_RUN_LOCK = threading.Lock()

#: Cap on a stored error message; a stack-trace-sized string stays readable in the UI.
_ERROR_MAX_CHARS = 4000


class BackupError(RuntimeError):
    """A backup step failed for a reason the caller should see verbatim."""


@dataclass(frozen=True, slots=True)
class BackupResult:
    """What one successful :func:`run_backup` produced."""

    run_id: int
    bucket: str
    object_key: str
    size_bytes: int
    compressed_bytes: int
    sha256: str
    table_count: int
    duration_ms: int
    pruned: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BackupOverview:
    """Everything ``GET /api/v1/backups/status`` reports (0 network calls)."""

    configured: bool
    enabled: bool
    bucket: str
    prefix: str
    interval_hours: int
    retention_days: int
    running: bool
    due_now: bool
    next_due_at: datetime | None
    latest: BackupRun | None
    last_success: BackupRun | None
    recent: tuple[BackupRun, ...]


def backup_is_running() -> bool:
    """``True`` while this process holds the backup lock."""
    return _RUN_LOCK.locked()


def _as_naive_utc(value: datetime | None) -> datetime | None:
    """Timestamps come back naive from SQLite and aware from R2; compare in naive UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _elapsed_ms(started: datetime) -> int:
    return max(0, int((utcnow() - started).total_seconds() * 1000))


# --------------------------------------------------------------------------- #
# File pipeline
# --------------------------------------------------------------------------- #
def backup_object_key(settings: Settings, when: datetime) -> str:
    """``db/ebay-lister-20261219-031500.sqlite3.gz`` — the time is UTC and sorts lexically."""
    stamp = _as_naive_utc(when) or utcnow()
    return f"{settings.r2_backup_prefix}ebay-lister-{stamp:%Y%m%d-%H%M%S}{ARCHIVE_SUFFIX}"


def create_snapshot(source_db: Path, target: Path) -> None:
    """Copy ``source_db`` into ``target`` with SQLite's online backup API.

    A normal read-write connection (not a ``?mode=ro`` URI) is used on purpose: reading a
    WAL-mode database may need SQLite to map ``-shm``, which a read-only open can fail on.
    The application's own writers are not blocked — ``backup()`` reads through the pager.
    """
    if not source_db.is_file():
        raise BackupError(f"The SQLite database {source_db} does not exist.")
    target.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(str(source_db), timeout=30.0)
    try:
        destination = sqlite3.connect(str(target))
        try:
            source.backup(destination)
        finally:
            destination.close()
    finally:
        source.close()


def integrity_check(db_path: Path) -> str:
    """Run ``PRAGMA integrity_check`` and raise :class:`BackupError` unless it says ``ok``."""
    connection = sqlite3.connect(str(db_path))
    try:
        rows = connection.execute("PRAGMA integrity_check").fetchall()
    except sqlite3.DatabaseError as exc:
        raise BackupError(f"Snapshot {db_path.name} is not a readable SQLite file: {exc}") from exc
    finally:
        connection.close()
    result = "; ".join(str(row[0]) for row in rows) if rows else ""
    if result.strip().lower() != "ok":
        raise BackupError(
            f"PRAGMA integrity_check failed on {db_path.name}: {result or 'no result'}"
        )
    return result


def count_tables(db_path: Path) -> int:
    """Application tables in a snapshot (``sqlite_%`` and ``alembic_version`` excluded)."""
    connection = sqlite3.connect(str(db_path))
    try:
        row = connection.execute(
            "SELECT COUNT(*) FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version'"
        ).fetchone()
    finally:
        connection.close()
    return int(row[0]) if row else 0


def gzip_snapshot(snapshot: Path, archive: Path) -> None:
    """Gzip ``snapshot`` into ``archive`` (``mtime=0`` keeps the header deterministic)."""
    with snapshot.open("rb") as raw, archive.open("wb") as out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=out, mtime=0) as compressed:
            shutil.copyfileobj(raw, compressed, length=1024 * 1024)


def sha256_file(path: Path) -> str:
    """Hex SHA-256 of a file, streamed so a large archive never sits in memory."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# Retention
# --------------------------------------------------------------------------- #
def prune_old_archives(
    store: BackupStore,
    *,
    prefix: str,
    retention_days: int,
    keep: frozenset[str] | set[str] | tuple[str, ...] = (),
    now: datetime | None = None,
) -> list[str]:
    """Delete archives older than ``retention_days``; never the newest or ``keep``.

    Retention is **age-based**: a bucket that was offline for longer than the window keeps
    its newest archive regardless, so pruning can never empty the bucket. Listing or delete
    failures are logged rather than raised — the upload already succeeded, and a failed
    cleanup must not turn a good backup into a ``FAILED`` row.
    """
    days = int(retention_days)
    if days <= 0:
        return []
    current = _as_naive_utc(now) or utcnow()
    cutoff = current - timedelta(days=days)
    try:
        archives = store.list_archives(prefix)
    except Exception as exc:  # noqa: BLE001 - retention never fails the backup
        logger.warning("Backup retention listing failed: %s", exc)
        return []
    if len(archives) <= 1:
        return []
    newest = max(
        archives,
        key=lambda entry: (_as_naive_utc(entry.last_modified) or datetime.min, entry.key),
    )
    protected = set(keep) | {newest.key}
    pruned: list[str] = []
    for entry in archives:
        if entry.key in protected:
            continue
        modified = _as_naive_utc(entry.last_modified)
        if modified is None or modified >= cutoff:
            continue
        try:
            store.delete_archive(entry.key)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not prune backup %s: %s", entry.key, exc)
            continue
        pruned.append(entry.key)
    if pruned:
        logger.info("Pruned %d backup archive(s) older than %d days", len(pruned), days)
    return pruned


# --------------------------------------------------------------------------- #
# Run
# --------------------------------------------------------------------------- #
def _record_outcome(
    db: Session,
    run_id: int,
    *,
    status: BackupStatus,
    duration_ms: int,
    object_key: str | None = None,
    size_bytes: int | None = None,
    compressed_bytes: int | None = None,
    sha256: str | None = None,
    table_count: int | None = None,
    error: str | None = None,
) -> None:
    """Write the terminal state of a backup run in its own short transaction."""
    try:
        db.rollback()
    except Exception:  # noqa: BLE001 - a broken session must not mask the outcome
        logger.debug("Could not roll back before recording backup outcome", exc_info=True)
    try:
        run = db.get(BackupRun, run_id)
        if run is None:
            logger.error("Backup run %s disappeared before its outcome was recorded", run_id)
            return
        run.status = status
        run.finished_at = utcnow()
        run.duration_ms = max(0, int(duration_ms))
        run.object_key = object_key
        run.size_bytes = size_bytes
        run.compressed_bytes = compressed_bytes
        run.sha256 = sha256
        run.table_count = table_count
        run.error = error[:_ERROR_MAX_CHARS] if error else None
        db.commit()
    except Exception:  # noqa: BLE001 - the archive is uploaded; a log line is enough
        logger.exception("Could not record the outcome of backup run %s", run_id)
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            pass


def run_backup(
    db: Session,
    *,
    store: BackupStore,
    settings: Settings | None = None,
    trigger: BackupTrigger = BackupTrigger.MANUAL,
    now: datetime | None = None,
) -> BackupResult:
    """Snapshot → integrity check → gzip → upload → prune, recording a ``backup_runs`` row.

    Two short transactions surround the work: the ``RUNNING`` row is committed (and the
    caller's session released) **before** the snapshot is taken and the archive uploaded, so
    no SQLite write lock is held across file and network I/O; the ``SUCCEEDED`` / ``FAILED``
    outcome is committed afterwards. Raises :class:`~app.core.exceptions.ConflictError` when
    another backup in this process already holds the lock.
    """
    resolved = settings or get_settings()
    source_db = sqlite_path(resolved.database_url)
    if source_db is None:
        raise BackupError(
            "DATABASE_URL is not a file-backed SQLite database; there is nothing to snapshot."
        )
    if not _RUN_LOCK.acquire(blocking=False):
        raise ConflictError("A database backup is already running.", code="BACKUP_IN_PROGRESS")
    try:
        started = utcnow()
        # Transaction 1: record the attempt and commit immediately — the commit returns the
        # session's SQLite connection to the pool before any slow work starts.
        run = BackupRun(
            trigger=trigger,
            status=BackupStatus.RUNNING,
            bucket=store.bucket,
            started_at=started,
        )
        db.add(run)
        db.commit()
        run_id = int(run.id)

        stamp = _as_naive_utc(now) or started
        object_key = backup_object_key(resolved, stamp)
        workdir = Path(tempfile.mkdtemp(prefix="ebay-lister-backup-"))
        snapshot = workdir / "snapshot.sqlite3"
        archive = workdir / f"archive{ARCHIVE_SUFFIX}"
        try:
            create_snapshot(source_db, snapshot)
            integrity_check(snapshot)
            table_count = count_tables(snapshot)
            size_bytes = snapshot.stat().st_size
            gzip_snapshot(snapshot, archive)
            compressed_bytes = archive.stat().st_size
            sha256 = sha256_file(archive)
            store.upload_archive(
                archive,
                object_key,
                metadata={
                    "sha256": sha256,
                    "tables": str(table_count),
                    "size_bytes": str(size_bytes),
                    "compressed_bytes": str(compressed_bytes),
                    "created_at": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "trigger": trigger.value,
                },
            )
        except Exception as exc:  # noqa: BLE001 - recorded as FAILED, then re-raised
            duration_ms = _elapsed_ms(started)
            _record_outcome(
                db,
                run_id,
                status=BackupStatus.FAILED,
                duration_ms=duration_ms,
                object_key=object_key,
                error=str(exc) or exc.__class__.__name__,
            )
            logger.warning("Backup run %d failed: %s", run_id, exc)
            raise
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

        duration_ms = _elapsed_ms(started)
        # Transaction 2: record success, after the network work has finished.
        _record_outcome(
            db,
            run_id,
            status=BackupStatus.SUCCEEDED,
            duration_ms=duration_ms,
            object_key=object_key,
            size_bytes=size_bytes,
            compressed_bytes=compressed_bytes,
            sha256=sha256,
            table_count=table_count,
        )
        logger.info(
            "Backup run %d uploaded %s (%d → %d bytes, %d tables, %d ms)",
            run_id,
            object_key,
            size_bytes,
            compressed_bytes,
            table_count,
            duration_ms,
        )
        pruned = prune_old_archives(
            store,
            prefix=resolved.r2_backup_prefix,
            retention_days=resolved.r2_backup_retention_days,
            keep={object_key},
            now=stamp,
        )
        return BackupResult(
            run_id=run_id,
            bucket=store.bucket,
            object_key=object_key,
            size_bytes=size_bytes,
            compressed_bytes=compressed_bytes,
            sha256=sha256,
            table_count=table_count,
            duration_ms=duration_ms,
            pruned=tuple(pruned),
        )
    finally:
        _RUN_LOCK.release()


# --------------------------------------------------------------------------- #
# Queries used by the status endpoint and the worker
# --------------------------------------------------------------------------- #
def latest_run(db: Session) -> BackupRun | None:
    """The most recent backup attempt, whatever its status."""
    return db.scalar(
        select(BackupRun).order_by(BackupRun.started_at.desc(), BackupRun.id.desc()).limit(1)
    )


def last_successful_run(db: Session) -> BackupRun | None:
    """The most recent ``SUCCEEDED`` backup (what ``is_due`` and the card's next-run use)."""
    return db.scalar(
        select(BackupRun)
        .where(BackupRun.status == BackupStatus.SUCCEEDED)
        .order_by(BackupRun.started_at.desc(), BackupRun.id.desc())
        .limit(1)
    )


def recent_runs(db: Session, *, limit: int = 10) -> list[BackupRun]:
    """The last ``limit`` attempts, newest first."""
    return list(
        db.scalars(
            select(BackupRun)
            .order_by(BackupRun.started_at.desc(), BackupRun.id.desc())
            .limit(limit)
        )
    )


def is_due(db: Session, settings: Settings, *, now: datetime | None = None) -> bool:
    """``True`` when no backup has succeeded yet or the interval has elapsed since the last."""
    interval_hours = max(0, int(settings.r2_backup_interval_hours))
    if interval_hours == 0:
        return False
    last = last_successful_run(db)
    if last is None:
        return True
    finished = _as_naive_utc(last.finished_at or last.started_at)
    if finished is None:
        return True
    current = _as_naive_utc(now) or utcnow()
    return current - finished >= timedelta(hours=interval_hours)


def overview(db: Session, settings: Settings, *, now: datetime | None = None) -> BackupOverview:
    """Snapshot of the backup subsystem for ``GET /api/v1/backups/status`` (0 calls)."""
    recent = recent_runs(db, limit=10)
    last_success = last_successful_run(db)
    due_now = settings.r2_backup_configured and is_due(db, settings, now=now)
    next_due: datetime | None = None
    if settings.r2_backup_configured and last_success is not None and not due_now:
        finished = _as_naive_utc(last_success.finished_at or last_success.started_at)
        if finished is not None:
            next_due = finished + timedelta(hours=max(0, int(settings.r2_backup_interval_hours)))
    return BackupOverview(
        configured=settings.r2_backup_configured,
        enabled=bool(settings.r2_backup_enabled),
        bucket=settings.r2_backup_bucket,
        prefix=settings.r2_backup_prefix,
        interval_hours=int(settings.r2_backup_interval_hours),
        retention_days=int(settings.r2_backup_retention_days),
        running=backup_is_running(),
        due_now=due_now,
        next_due_at=next_due,
        latest=recent[0] if recent else None,
        last_success=last_success,
        recent=tuple(recent),
    )


__all__ = [
    "ARCHIVE_SUFFIX",
    "BackupError",
    "BackupOverview",
    "BackupResult",
    "backup_is_running",
    "backup_object_key",
    "count_tables",
    "create_snapshot",
    "gzip_snapshot",
    "integrity_check",
    "is_due",
    "last_successful_run",
    "latest_run",
    "overview",
    "prune_old_archives",
    "recent_runs",
    "run_backup",
    "sha256_file",
]
