"""Optional background Vinted sync — **off by default** (same rule as the eBay poller).

The app is built on "Dotb is read when the operator presses Sync". A poller contradicts that,
so it is opt-in:

* ``VINTED_BACKGROUND_SYNC_MINUTES=0`` (the default) → nothing is started and an idle app
  makes **zero** Dotb calls;
* any positive value → one daemon thread runs :func:`app.services.vinted.sync.sync_vinted`
  every N minutes, keeping orders, events and the delivered-hold sweep fresh on a machine
  nobody is watching.

Deliberate details (identical to :mod:`app.workers.ebay_sync`):

* **One run at a time.** A plain non-reentrant lock means a slow tick reports
  ``skipped_overlaps`` instead of stacking two walks against the 60 requests/minute budget.
* **Never raises into the thread.** A refused token or a dead network is logged and recorded
  on :class:`VintedBackgroundStatus`; the thread survives to try again next interval.
* **Waits before the first run.** Enabling polling does not spend calls at boot.
* **Read-only.** The sync only ever calls the provider's four read methods.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.db.base import session_scope, utcnow
from app.db.enums import SyncTrigger
from app.services.vinted.base import VintedProvider
from app.services.vinted.factory import get_vinted_client
from app.services.vinted.sync import SyncOutcome, sync_vinted

logger = get_logger("vinted.sync")

#: Seconds to wait for the loop thread to notice ``stop()`` before giving up on a clean join.
STOP_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class VintedBackgroundStatus:
    """Snapshot of the poller (never raises — safe to log)."""

    running: bool
    interval_seconds: float
    runs_completed: int = 0
    skipped_overlaps: int = 0
    started_at: datetime | None = None
    last_run_at: datetime | None = None
    last_orders_created: int = 0
    last_orders_cleared: int = 0
    last_dotb_calls: int = 0
    last_error: str | None = None


class VintedSyncWorker:
    """Runs ``sync_vinted`` every ``interval_seconds`` on one daemon thread."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        interval_seconds: float | None = None,
        client_factory: Callable[[], VintedProvider] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        if interval_seconds is None:
            interval_seconds = float(self._settings.vinted_background_sync_minutes) * 60.0
        # A zero or negative interval would spin the loop; ``start_default_*`` refuses to
        # build one, so this guard only covers a caller doing the arithmetic itself.
        self._interval = max(1.0, float(interval_seconds))
        self._client_factory = client_factory or (lambda: get_vinted_client(self._settings))
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        #: Non-reentrant: holding it *is* "a run is in progress".
        self._run_lock = threading.Lock()
        self._lock = threading.Lock()
        self._runs_completed = 0
        self._skipped_overlaps = 0
        self._started_at: datetime | None = None
        self._last_run_at: datetime | None = None
        self._last_orders_created = 0
        self._last_orders_cleared = 0
        self._last_dotb_calls = 0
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
                target=self._loop, name="vinted-background-sync", daemon=True
            )
            self._thread.start()
        logger.info("Background Vinted sync started (every %.0f s)", self._interval)
        return True

    def stop(self) -> bool:
        """Ask the loop to finish and wait briefly; ``False`` when it was not running."""
        with self._lock:
            thread, self._thread = self._thread, None
        self._stop.set()
        if thread is None:
            return False
        thread.join(timeout=STOP_TIMEOUT_SECONDS)
        logger.info("Background Vinted sync stopped")
        return True

    @property
    def running(self) -> bool:
        return self._thread is not None

    def _loop(self) -> None:
        # ``Event.wait`` returns ``True`` as soon as ``stop()`` fires, so shutdown is immediate.
        while not self._stop.wait(self._interval):
            self.run_once()

    # --- work ------------------------------------------------------------- #
    def run_once(self) -> SyncOutcome | None:
        """One sync; ``None`` when a previous run still holds the lock or the run failed."""
        if not self._run_lock.acquire(blocking=False):
            with self._lock:
                self._skipped_overlaps += 1
            logger.info("Background Vinted sync skipped: the previous run is still in progress")
            return None
        try:
            with session_scope() as db:
                outcome = sync_vinted(
                    db,
                    self._client_factory(),
                    settings=self._settings,
                    triggered_by=SyncTrigger.WORKER,
                )
            with self._lock:
                self._runs_completed += 1
                self._last_run_at = outcome.finished_at
                self._last_orders_created = outcome.orders_created
                self._last_orders_cleared = outcome.orders_cleared
                self._last_dotb_calls = outcome.dotb_calls
                self._last_error = outcome.errors[0] if outcome.errors else None
            logger.info(
                "Background Vinted sync: %d order(s) (%d new), %d cleared, %d Dotb call(s)",
                outcome.orders_fetched,
                outcome.orders_created,
                outcome.orders_cleared,
                outcome.dotb_calls,
            )
            return outcome
        except Exception as exc:  # noqa: BLE001 - the thread must survive to try again
            with self._lock:
                self._last_error = str(exc) or exc.__class__.__name__
            logger.warning("Background Vinted sync failed: %s", exc, exc_info=True)
            return None
        finally:
            self._run_lock.release()

    def status(self) -> VintedBackgroundStatus:
        with self._lock:
            return VintedBackgroundStatus(
                running=self._thread is not None,
                interval_seconds=self._interval,
                runs_completed=self._runs_completed,
                skipped_overlaps=self._skipped_overlaps,
                started_at=self._started_at,
                last_run_at=self._last_run_at,
                last_orders_created=self._last_orders_created,
                last_orders_cleared=self._last_orders_cleared,
                last_dotb_calls=self._last_dotb_calls,
                last_error=self._last_error,
            )


# --------------------------------------------------------------------------- #
# Process-wide singleton
# --------------------------------------------------------------------------- #
_SINGLETON_LOCK = threading.Lock()
_singleton: VintedSyncWorker | None = None


def get_vinted_sync_worker(*, settings: Settings | None = None) -> VintedSyncWorker:
    """The process-wide worker, created on first use."""
    global _singleton
    with _SINGLETON_LOCK:
        if _singleton is None:
            _singleton = VintedSyncWorker(settings=settings)
        return _singleton


def reset_vinted_sync_worker() -> None:
    """Stop and drop the singleton (tests, and a clean shutdown)."""
    global _singleton
    with _SINGLETON_LOCK:
        worker, _singleton = _singleton, None
    if worker is not None:
        worker.stop()


def _under_pytest() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def start_default_vinted_sync_worker(settings: Settings | None = None) -> VintedSyncWorker | None:
    """Start the shared poller, honouring ``VINTED_BACKGROUND_SYNC_MINUTES``.

    Returns ``None`` — the normal case — when the interval is ``0`` (the default), when
    ``DOTB_API_TOKEN`` is blank, or when the process is a pytest run.
    """
    settings = settings or get_settings()
    minutes = int(settings.vinted_background_sync_minutes)
    if minutes <= 0:
        logger.info("Background Vinted sync disabled (VINTED_BACKGROUND_SYNC_MINUTES=0)")
        return None
    if not settings.dotb_configured:
        logger.info("Background Vinted sync not started: the Dotb API token is blank")
        return None
    if _under_pytest():
        logger.info("Background Vinted sync not started under pytest")
        return None

    worker = get_vinted_sync_worker(settings=settings)
    worker.start()
    return worker


__all__ = [
    "STOP_TIMEOUT_SECONDS",
    "VintedBackgroundStatus",
    "VintedSyncWorker",
    "get_vinted_sync_worker",
    "reset_vinted_sync_worker",
    "start_default_vinted_sync_worker",
]
