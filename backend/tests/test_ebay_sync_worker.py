"""Tests for the opt-in background sync (:mod:`app.workers.ebay_sync`).

The poller is the only part of the app that spends eBay calls without a button press, so the
tests that matter are the **gates**, not the loop:

* ``EBAY_BACKGROUND_SYNC_MINUTES=0`` (the default) starts nothing;
* blank credentials, or a pytest run, also start nothing;
* when it does run, a failed tick is *recorded* rather than raised — the thread has to survive a
  dead token in order to try again an interval later.

Nothing here waits out an interval: the loop's own timing is ``Event.wait``, and the one test that
starts a thread stops it immediately.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.core.config import Settings
from app.services.ebay.client import EbayClient
from app.workers import ebay_sync
from app.workers.ebay_sync import EbaySyncWorker, start_default_sync_worker

from ebay_factory import FakeEbay, make_client, make_settings


@pytest.fixture(autouse=True)
def _no_singleton() -> Iterator[None]:
    """Drop the process-wide worker around every test (it is module state, not DB state)."""
    ebay_sync.reset_sync_worker()
    yield
    ebay_sync.reset_sync_worker()


# --------------------------------------------------------------------------- #
# The gates (this is why an idle app costs nothing)
# --------------------------------------------------------------------------- #
def test_the_default_is_off_and_starts_no_thread() -> None:
    settings = make_settings(ebay_background_sync_minutes=0)

    assert settings.ebay_background_sync_enabled is False
    assert start_default_sync_worker(settings) is None
    assert ebay_sync.get_sync_worker(settings=settings).status().running is False


def test_enabled_without_credentials_starts_nothing() -> None:
    settings = make_settings(ebay_background_sync_minutes=15, ebay_client_id="")

    assert settings.ebay_background_sync_minutes == 15
    assert settings.ebay_configured is False
    # Polling with blank credentials would only fill the log with failures.
    assert start_default_sync_worker(settings) is None


def test_a_pytest_run_never_starts_the_poller() -> None:
    settings = make_settings(ebay_background_sync_minutes=1)

    assert settings.ebay_background_sync_enabled is True
    assert ebay_sync._under_pytest() is True
    assert start_default_sync_worker(settings) is None


# --------------------------------------------------------------------------- #
# The worker itself
# --------------------------------------------------------------------------- #
def _worker(settings: Settings, fake: FakeEbay) -> EbaySyncWorker:
    """A worker whose eBay client is the fake transport (no network, no token exchange)."""
    return EbaySyncWorker(settings=settings, client_factory=lambda: make_client(fake, settings))


def test_the_interval_comes_from_the_settings() -> None:
    worker = EbaySyncWorker(settings=make_settings(ebay_background_sync_minutes=15))

    status = worker.status()
    assert status.interval_seconds == 900.0
    assert status.runs_completed == 0
    assert status.running is False


def test_an_explicit_interval_cannot_spin_the_loop() -> None:
    # A caller doing its own arithmetic gets one second, not a busy loop.
    worker = EbaySyncWorker(settings=make_settings(), interval_seconds=0)

    assert worker.status().interval_seconds == 1.0


def test_run_once_records_what_the_sync_did() -> None:
    settings = make_settings()
    worker = _worker(settings, FakeEbay())

    outcome = worker.run_once()

    assert outcome is not None
    status = worker.status()
    assert status.runs_completed == 1
    assert status.skipped_overlaps == 0
    assert status.last_run_at is not None
    assert status.last_ebay_calls == outcome.ebay_calls
    assert status.last_dispatch_units == outcome.dispatch_units == 0
    assert status.last_error is None
    # An empty catalogue costs nothing: the run stops before the first eBay call.
    assert outcome.ebay_calls == 0


def test_a_failed_run_is_recorded_and_the_worker_stays_usable() -> None:
    settings = make_settings()

    def expired_token() -> EbayClient:
        raise RuntimeError("the refresh token expired")

    worker = EbaySyncWorker(settings=settings, client_factory=expired_token)

    assert worker.run_once() is None
    failed = worker.status()
    # Recorded, not raised: the thread has to survive to try again.
    assert failed.runs_completed == 0
    assert failed.last_error == "the refresh token expired"

    # The run lock was released, so the next tick still syncs — and a clean run clears the error.
    worker._client_factory = lambda: make_client(FakeEbay(), settings)
    assert worker.run_once() is not None
    assert worker.status().runs_completed == 1
    assert worker.status().last_error is None


def test_start_and_stop_are_one_per_worker_and_clean() -> None:
    worker = EbaySyncWorker(settings=make_settings(), interval_seconds=600)

    assert worker.start() is True
    assert worker.status().running is True
    # A second start would mean two loops on one rate limit.
    assert worker.start() is False

    assert worker.stop() is True
    assert worker.status().running is False
    assert worker.stop() is False


def test_the_singleton_is_shared_and_reset_stops_it() -> None:
    settings = make_settings(ebay_background_sync_minutes=10)

    first = ebay_sync.get_sync_worker(settings=settings)
    assert ebay_sync.get_sync_worker(settings=settings) is first
    assert first.status().interval_seconds == 600.0

    first.start()
    ebay_sync.reset_sync_worker()

    assert first.status().running is False
    # The next caller gets a fresh worker rather than a stopped one.
    assert ebay_sync.get_sync_worker(settings=settings) is not first
