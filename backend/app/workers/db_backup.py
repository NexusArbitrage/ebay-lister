"""Automatic daily SQLite backups (roadmap P2-11).

Runs on one daemon thread next to the API process. Unlike the eBay poller this costs **no
metered calls** — it only touches local disk and the private R2 backup bucket — so the
"wait one interval before the first run" rule of :mod:`app.workers.ebay_sync` does not apply:
the loop checks right away (whether a backup is *due* is decided by ``backup_runs``, not by
uptime) and then every :data:`CHECK_INTERVAL_SECONDS`.

Gates, all of which leave the process untouched:

* ``R2_BACKUP_ENABLED=false`` — the operator paused the automatic schedule. Manual backups
  from the Settings page still work, because that gate lives in the API route.
* ``R2_BACKUP_*`` not configured.
* a pytest run — the suite must never upload an archive.

A tick that is not due is a single local query and a no-op. A tick that *is* due runs the
same :func:`app.services.backup_service.run_backup` the button calls; the shared process-wide
lock in that service means a button press and a tick can never overlap (the second one is
skipped, or gets ``409`` on the API).
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.core.config import Settings, get_settings
from app.core.exceptions import ConflictError
from app.core.logging import get_logger
from app.db.base import session_scope, utcnow
from app.db.enums import BackupTrigger
from app.services.backup_service import BackupResult, backup_is_running, is_due, run_backup
from app.services.storage.r2_backup import BackupStore, get_backup_store

logger = get_logger("backups.worker")

#: How often the loop asks "is a backup due?". Due-ness is a local SQLite query, so a short
#: tick costs nothing and means a fresh install (or a restart after an outage) backs up
#: within minutes rather than waiting out a whole 24-hour interval.
CHECK_INTERVAL_SECONDS = 300.0

#: Seconds to wait for the loop thread to notice ``stop()`` before giving up on a clean join.
STOP_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class BackupWorkerStatus:
    """Snapshot of the backup worker (never raises — safe to log)."""

    running: bool
    tick_seconds: float
    interval_hours: int
    runs_completed: int = 0
    skipped_not_due: int = 0
    skipped_overlaps: int = 0
    started_at: datetime | None = None
    last_run_at: datetime | None = None
    last_object_key: str | None = None
    last_error: str | None = None


class DbBackupWorker:
    """Runs ``run_backup`` whenever one is due, checking every ``tick_seconds``."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        tick_seconds: float | None = None,
        store_factory: Callable[[], BackupStore | None] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        tick = tick_seconds if tick_seconds is not None else CHECK_INTERVAL_SECONDS
        self._tick = max(1.0, float(tick))
        self._store_factory = store_factory or (lambda: get_backup_store(self._settings))
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._runs_completed = 0
        self._skipped_not_due = 0
        self._skipped_overlaps = 0
        self._started_at: datetime | None = None
        self._last_run_at: datetime | None = None
        self._last_object_key: str | None = None
        self._last_error: str | None = None

    # --- lifecycle -------------------------------------------------------- #
    def start(self) -> bool:
        """Start the loop; ``False`` when it is already running."""
        with self._lock:
            if self._thread is not None:
                return False
            self._stop.clear()
            self._started_at = utcnow()
            self._thread = threading.Thread(
                target=self._loop, name="db-backup-worker", daemon=True
            )
            self._thread.start()
        logger.info(
            "Database backup worker started (checking every %.0f s, interval %d h)",
            self._tick,
            int(self._settings.r2_backup_interval_hours),
        )
        return True

    def stop(self) -> bool:
        """Ask the loop to finish and wait briefly; ``False`` when it was not running."""
        with self._lock:
            thread, self._thread = self._thread, None
        self._stop.set()
        if thread is None:
            return False
        thread.join(timeout=STOP_TIMEOUT_SECONDS)
        logger.info("Database backup worker stopped")
        return True

    @property
    def running(self) -> bool:
        return self._thread is not None

    def _loop(self) -> None:
        # Check first, then wait: a due backup should not wait out a full tick after boot.
        while not self._stop.is_set():
            self.run_once()
            if self._stop.wait(self._tick):
                break

    # --- work ------------------------------------------------------------- #
    def run_once(self) -> BackupResult | None:
        """One due-check; returns the backup result when one ran, else ``None``."""
        if not self._settings.r2_backup_configured:
            return None
        if backup_is_running():
            with self._lock:
                self._skipped_overlaps += 1
            logger.info("Scheduled backup skipped: another backup is still in progress")
            return None
        store = self._store_factory()
        if store is None:
            return None
        try:
            with session_scope() as db:
                if not is_due(db, self._settings):
                    with self._lock:
                        self._skipped_not_due += 1
                    return None
                result = run_backup(
                    db,
                    store=store,
                    settings=self._settings,
                    trigger=BackupTrigger.SCHEDULED,
                )
        except ConflictError:
            # A manual backup won the lock between the check above and the insert.
            with self._lock:
                self._skipped_overlaps += 1
            return None
        except Exception as exc:  # noqa: BLE001 - the thread must survive to try again
            with self._lock:
                self._last_error = str(exc) or exc.__class__.__name__
            logger.warning("Scheduled backup failed: %s", exc, exc_info=True)
            return None
        with self._lock:
            self._runs_completed += 1
            self._last_run_at = utcnow()
            self._last_object_key = result.object_key
            self._last_error = None
        logger.info(
            "Scheduled backup %s uploaded (%d → %d bytes)",
            result.object_key,
            result.size_bytes,
            result.compressed_bytes,
        )
        return result

    def status(self) -> BackupWorkerStatus:
        with self._lock:
            return BackupWorkerStatus(
                running=self._thread is not None,
                tick_seconds=self._tick,
                interval_hours=int(self._settings.r2_backup_interval_hours),
                runs_completed=self._runs_completed,
                skipped_not_due=self._skipped_not_due,
                skipped_overlaps=self._skipped_overlaps,
                started_at=self._started_at,
                last_run_at=self._last_run_at,
                last_object_key=self._last_object_key,
                last_error=self._last_error,
            )


# --------------------------------------------------------------------------- #
# Process-wide singleton
# --------------------------------------------------------------------------- #
_SINGLETON_LOCK = threading.Lock()
_singleton: DbBackupWorker | None = None


def get_backup_worker(*, settings: Settings | None = None) -> DbBackupWorker:
    """The process-wide worker, created on first use."""
    global _singleton
    with _SINGLETON_LOCK:
        if _singleton is None:
            _singleton = DbBackupWorker(settings=settings)
        return _singleton


def reset_backup_worker() -> None:
    """Stop and drop the singleton (tests, and a clean shutdown)."""
    global _singleton
    with _SINGLETON_LOCK:
        worker, _singleton = _singleton, None
    if worker is not None:
        worker.stop()


def _under_pytest() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def start_default_backup_worker(settings: Settings | None = None) -> DbBackupWorker | None:
    """Start the shared worker, honouring ``R2_BACKUP_ENABLED`` and the R2 backup config.

    Returns ``None`` when the schedule is switched off, when ``R2_BACKUP_*`` is not
    configured, or under pytest. ``R2_BACKUP_ENABLED=false`` only pauses this timer: the
    manual ``POST /api/v1/backups/run`` route keeps working.
    """
    settings = settings or get_settings()
    if not settings.r2_backup_enabled:
        logger.info("Automatic database backups disabled (R2_BACKUP_ENABLED=false)")
        return None
    if not settings.r2_backup_configured:
        logger.info("Automatic database backups not started: R2 backup settings are blank")
        return None
    if _under_pytest():
        logger.info("Automatic database backups not started under pytest")
        return None

    worker = get_backup_worker(settings=settings)
    worker.start()
    return worker


__all__ = [
    "CHECK_INTERVAL_SECONDS",
    "DbBackupWorker",
    "BackupWorkerStatus",
    "STOP_TIMEOUT_SECONDS",
    "get_backup_worker",
    "reset_backup_worker",
    "start_default_backup_worker",
]
