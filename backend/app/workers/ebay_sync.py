"""Optional background inventory sync — **off by default** (roadmap P2, option B).

The whole call budget of this app is built on "eBay is read when the operator asks". A poller
contradicts that, so it is a decision the operator makes, not a default:

* ``EBAY_BACKGROUND_SYNC_MINUTES=0`` (the default) → nothing is started. The only eBay reads are
  the ones a button press triggers, and an idle app spends **zero** metered calls.
* any positive value → one daemon thread runs :func:`app.services.inventory_sync.sync_inventory`
  every N minutes, which is what keeps ``quantity_sold`` and the dispatch pick list fresh on a
  warehouse machine nobody is watching.

Deliberate details:

* **One run at a time.** A sync of a slow account can outlast the interval; a plain
  non-reentrant lock means the timer's next tick reports ``skipped_overlaps`` instead of stacking
  two overlapping walks against the same rate limits.
* **Never raises into the thread.** A refused order feed or a dead token is logged and recorded on
  :class:`BackgroundSyncStatus`; the thread has to survive to try again next interval.
* **Waits before the first run.** Enabling polling does not spend calls at boot — the first sync
  lands one interval after startup, so a crash-looping dev server cannot empty the call budget.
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
from app.services.ebay.client import EbayClient
from app.services.ebay.factory import get_ebay_client
from app.services.inventory_sync import SyncOutcome, sync_inventory

logger = get_logger("ebay.sync")

#: Seconds to wait for the loop thread to notice ``stop()`` before giving up on a clean join.
STOP_TIMEOUT_SECONDS = 5.0


@dataclass(frozen=True, slots=True)
class BackgroundSyncStatus:
    """Snapshot of the poller (never raises — safe to log)."""

    running: bool
    interval_seconds: float
    runs_completed: int = 0
    skipped_overlaps: int = 0
    started_at: datetime | None = None
    last_run_at: datetime | None = None
    last_dispatch_units: int = 0
    last_ebay_calls: int = 0
    last_error: str | None = None


class EbaySyncWorker:
    """Runs ``sync_inventory`` every ``interval_seconds`` on one daemon thread."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        interval_seconds: float | None = None,
        client_factory: Callable[[], EbayClient] | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        if interval_seconds is None:
            interval_seconds = float(self._settings.ebay_background_sync_minutes) * 60.0
        # A zero or negative interval would spin the loop; ``start_default_sync_worker`` refuses
        # to build one, so this guard only covers a caller doing the arithmetic itself.
        self._interval = max(1.0, float(interval_seconds))
        self._client_factory = client_factory or (lambda: get_ebay_client(self._settings))
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        #: Non-reentrant: holding it *is* "a run is in progress".
        self._run_lock = threading.Lock()
        self._lock = threading.Lock()
        self._runs_completed = 0
        self._skipped_overlaps = 0
        self._started_at: datetime | None = None
        self._last_run_at: datetime | None = None
        self._last_dispatch_units = 0
        self._last_ebay_calls = 0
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
                target=self._loop, name="ebay-background-sync", daemon=True
            )
            self._thread.start()
        logger.info("Background eBay sync started (every %.0f s)", self._interval)
        return True

    def stop(self) -> bool:
        """Ask the loop to finish and wait briefly; ``False`` when it was not running."""
        with self._lock:
            thread, self._thread = self._thread, None
        self._stop.set()
        if thread is None:
            return False
        thread.join(timeout=STOP_TIMEOUT_SECONDS)
        logger.info("Background eBay sync stopped")
        return True

    @property
    def running(self) -> bool:
        return self._thread is not None

    def _loop(self) -> None:
        # ``Event.wait`` returns ``True`` as soon as ``stop()`` fires, so shutdown is immediate
        # instead of waiting out a fifteen-minute nap.
        while not self._stop.wait(self._interval):
            self.run_once()

    # --- work ------------------------------------------------------------- #
    def run_once(self) -> SyncOutcome | None:
        """One sync; ``None`` when a previous run still holds the lock or the run failed."""
        if not self._run_lock.acquire(blocking=False):
            with self._lock:
                self._skipped_overlaps += 1
            logger.info("Background sync skipped: the previous run is still in progress")
            return None
        try:
            with session_scope() as db:
                outcome = sync_inventory(
                    db,
                    self._client_factory(),
                    settings=self._settings,
                    triggered_by=SyncTrigger.WORKER,
                )
            with self._lock:
                self._runs_completed += 1
                self._last_run_at = outcome.finished_at
                self._last_dispatch_units = outcome.dispatch_units
                self._last_ebay_calls = outcome.ebay_calls
                self._last_error = outcome.orders_error
            logger.info(
                "Background sync: %d product(s) updated, %d pick row(s), %d eBay call(s)",
                outcome.products_updated,
                outcome.dispatch_units,
                outcome.ebay_calls,
            )
            return outcome
        except Exception as exc:  # noqa: BLE001 - the thread must survive to try again
            with self._lock:
                self._last_error = str(exc) or exc.__class__.__name__
            logger.warning("Background sync failed: %s", exc, exc_info=True)
            return None
        finally:
            self._run_lock.release()

    def status(self) -> BackgroundSyncStatus:
        with self._lock:
            return BackgroundSyncStatus(
                running=self._thread is not None,
                interval_seconds=self._interval,
                runs_completed=self._runs_completed,
                skipped_overlaps=self._skipped_overlaps,
                started_at=self._started_at,
                last_run_at=self._last_run_at,
                last_dispatch_units=self._last_dispatch_units,
                last_ebay_calls=self._last_ebay_calls,
                last_error=self._last_error,
            )


# --------------------------------------------------------------------------- #
# Process-wide singleton
# --------------------------------------------------------------------------- #
_SINGLETON_LOCK = threading.Lock()
_singleton: EbaySyncWorker | None = None


def get_sync_worker(*, settings: Settings | None = None) -> EbaySyncWorker:
    """The process-wide worker, created on first use."""
    global _singleton
    with _SINGLETON_LOCK:
        if _singleton is None:
            _singleton = EbaySyncWorker(settings=settings)
        return _singleton


def reset_sync_worker() -> None:
    """Stop and drop the singleton (tests, and a clean shutdown)."""
    global _singleton
    with _SINGLETON_LOCK:
        worker, _singleton = _singleton, None
    if worker is not None:
        worker.stop()


def _under_pytest() -> bool:
    return "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ


def start_default_sync_worker(settings: Settings | None = None) -> EbaySyncWorker | None:
    """Start the shared poller, honouring ``EBAY_BACKGROUND_SYNC_MINUTES``.

    Returns ``None`` — the normal case — when ``EBAY_BACKGROUND_SYNC_MINUTES`` is ``0`` (the
    default), when the eBay credentials are blank, or when the process is a pytest run. Polling is
    opt-in because every tick spends metered calls the operator did not ask for.
    """
    settings = settings or get_settings()
    minutes = int(settings.ebay_background_sync_minutes)
    if minutes <= 0:
        logger.info("Background eBay sync disabled (EBAY_BACKGROUND_SYNC_MINUTES=0)")
        return None
    if not settings.ebay_configured:
        logger.info("Background eBay sync not started: the eBay credentials are blank")
        return None
    if _under_pytest():
        logger.info("Background eBay sync not started under pytest")
        return None

    worker = get_sync_worker(settings=settings)
    worker.start()
    return worker


__all__ = [
    "BackgroundSyncStatus",
    "EbaySyncWorker",
    "STOP_TIMEOUT_SECONDS",
    "get_sync_worker",
    "reset_sync_worker",
    "start_default_sync_worker",
]
