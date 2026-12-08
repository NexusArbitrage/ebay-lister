"""Inbox watcher: turn a folder of synced photos into ingestion runs (plan §3.3).

Syncthing drops files into ``data/inbox`` one at a time, and a phone sync of thirty
photos produces a burst of filesystem events. Scanning on every event would be wasteful
(and would ingest half-written files), so the watcher only *marks the inbox dirty* and
restarts a debounce timer. When the folder has been quiet for
``WATCHER_DEBOUNCE_SECONDS`` one :func:`~app.services.ingest_service.scan_inbox` call
runs and drains the inbox.

The watcher never touches the database itself beyond that call, and the scan's
single-flight lock means a manual scan racing the timer simply wins — the timer's scan
raises :class:`~app.services.ingest_service.ScanInProgressError` and is dropped.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from watchdog.events import FileSystemEvent, FileSystemEventHandler

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.paths import DataPaths, get_data_paths
from app.db.base import utcnow
from app.db.enums import IngestionTrigger
from app.services import ingest_service
from app.services.ingest_service import ScanInProgressError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from watchdog.observers.api import BaseObserver

logger = get_logger("watcher")


@dataclass(frozen=True, slots=True)
class WatcherStatus:
    """Snapshot handed to ``GET /api/v1/ingest/status``."""

    running: bool
    inbox_dir: str
    debounce_seconds: float
    pending_events: int
    scanning: bool
    scans_completed: int
    started_at: datetime | None = None
    last_event_at: datetime | None = None
    last_scan_at: datetime | None = None
    last_error: str | None = None


class _InboxEventHandler(FileSystemEventHandler):
    """Forwards *finished* files to the debounce timer."""

    def __init__(self, watcher: InboxWatcher) -> None:
        self._watcher = watcher

    def on_created(self, event: FileSystemEvent) -> None:
        if not event.is_directory:
            self._watcher.note_event(Path(str(event.src_path)))

    def on_moved(self, event: FileSystemEvent) -> None:
        # Syncthing writes ``*.syncthing.NAME.tmp`` and renames it into place, so the
        # destination of a move is the event that matters.
        destination = getattr(event, "dest_path", None)
        if not event.is_directory and destination:
            self._watcher.note_event(Path(str(destination)))


class InboxWatcher:
    """Debounced ``data/inbox`` watcher (one per process)."""

    def __init__(self, *, paths: DataPaths | None = None, settings: Settings | None = None) -> None:
        self._paths = paths or get_data_paths()
        self._settings = settings or get_settings()
        self._observer: BaseObserver | None = None
        self._timer: threading.Timer | None = None
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._pending_events = 0
        self._scanning = False
        self._scans_completed = 0
        self._started_at: datetime | None = None
        self._last_event_at: datetime | None = None
        self._last_scan_at: datetime | None = None
        self._last_error: str | None = None

    # -- lifecycle -------------------------------------------------------- #
    @property
    def running(self) -> bool:
        return self._observer is not None

    def start(self) -> bool:
        """Begin watching. Returns ``False`` when it is already running."""
        with self._lock:
            if self._observer is not None:
                return False

        self._paths.ensure()
        from watchdog.observers import Observer

        observer = Observer()
        observer.schedule(_InboxEventHandler(self), str(self._paths.inbox), recursive=False)
        observer.start()

        with self._idle:
            self._observer = observer
            self._started_at = utcnow()
            self._last_error = None
            self._idle.notify_all()

        logger.info(
            "Inbox watcher started on %s (debounce %.1fs)",
            self._paths.inbox,
            self._settings.watcher_debounce_seconds,
        )
        return True

    def stop(self) -> bool:
        """Stop watching and cancel any pending debounce. ``True`` if it was running."""
        with self._idle:
            observer, timer = self._observer, self._timer
            self._observer = None
            self._timer = None
            self._pending_events = 0
            self._started_at = None
            self._idle.notify_all()

        if timer is not None:
            timer.cancel()
        if observer is None:
            return False

        observer.stop()
        observer.join(timeout=5)
        logger.info("Inbox watcher stopped")
        return True

    # -- events ----------------------------------------------------------- #
    def note_event(self, path: Path) -> None:
        """Record one filesystem event and (re)arm the debounce timer."""
        if ingest_service.is_ignorable_file(path, self._settings.photo_extension_list):
            return

        with self._idle:
            self._pending_events += 1
            self._last_event_at = utcnow()
            if self._timer is not None:
                self._timer.cancel()
            delay = max(0.0, float(self._settings.watcher_debounce_seconds))
            timer = threading.Timer(delay, self._fire)
            timer.daemon = True
            self._timer = timer
            timer.start()

    def _fire(self) -> None:
        """Debounce elapsed: run exactly one scan."""
        with self._idle:
            self._timer = None
            self._pending_events = 0
            self._scanning = True
            self._idle.notify_all()

        try:
            result = ingest_service.scan_inbox(
                IngestionTrigger.WATCH, paths=self._paths, settings=self._settings
            )
            logger.info(
                "Watcher scan #%s: %s processed, %s linked, %s orphaned, %s duplicates",
                result.run_id,
                result.counts.files_processed,
                result.counts.photos_linked,
                result.counts.photos_orphaned,
                result.counts.duplicates_skipped,
            )
            with self._idle:
                self._last_error = None
        except ScanInProgressError:
            logger.debug("Watcher scan skipped: another ingestion scan holds the lock")
        except Exception as exc:  # noqa: BLE001 - a worker thread must never die
            logger.warning("Watcher scan failed: %s", exc)
            with self._idle:
                self._last_error = f"{type(exc).__name__}: {exc}"
        finally:
            with self._idle:
                self._scanning = False
                self._scans_completed += 1
                self._last_scan_at = utcnow()
                self._idle.notify_all()

    # -- introspection ---------------------------------------------------- #
    def wait_until_idle(self, timeout: float = 30.0) -> bool:
        """Block until no debounce timer is armed and no scan is running."""
        deadline = time.monotonic() + timeout
        with self._idle:
            while self._timer is not None or self._scanning:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._idle.wait(min(remaining, 0.25))
        return True

    def status(self) -> WatcherStatus:
        with self._idle:
            return WatcherStatus(
                running=self._observer is not None,
                inbox_dir=str(self._paths.inbox),
                debounce_seconds=float(self._settings.watcher_debounce_seconds),
                pending_events=self._pending_events,
                scanning=self._scanning,
                scans_completed=self._scans_completed,
                started_at=self._started_at,
                last_event_at=self._last_event_at,
                last_scan_at=self._last_scan_at,
                last_error=self._last_error,
            )


# --------------------------------------------------------------------------- #
# Process-wide singleton
# --------------------------------------------------------------------------- #
_SINGLETON_LOCK = threading.Lock()
_singleton: InboxWatcher | None = None


def get_watcher(
    *, paths: DataPaths | None = None, settings: Settings | None = None
) -> InboxWatcher:
    """The process-wide watcher, created on first use."""
    global _singleton
    with _SINGLETON_LOCK:
        if _singleton is None:
            _singleton = InboxWatcher(paths=paths, settings=settings)
        return _singleton


def reset_watcher() -> None:
    """Stop and drop the singleton (tests, and a clean shutdown)."""
    global _singleton
    with _SINGLETON_LOCK:
        watcher, _singleton = _singleton, None
    if watcher is not None:
        watcher.stop()


def _under_pytest() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def start_default_watcher(
    settings: Settings | None = None, paths: DataPaths | None = None
) -> InboxWatcher | None:
    """Start the shared watcher for the running app, honouring ``WATCHER_ENABLED``.

    Returns ``None`` when watching is disabled or when the process is a pytest run, so a
    test session never spawns a real OS observer against the fixture database.
    """
    settings = settings or get_settings()
    if not settings.watcher_enabled:
        logger.info("Inbox watcher disabled (WATCHER_ENABLED=false)")
        return None
    if _under_pytest():
        logger.info("Inbox watcher not started under pytest")
        return None

    watcher = get_watcher(paths=paths or get_data_paths(), settings=settings)
    watcher.start()
    return watcher
