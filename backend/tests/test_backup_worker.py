"""Tests for the daily backup worker (:mod:`app.workers.db_backup`).

Same shape as the eBay poller's tests: the **gates** matter most.

* ``R2_BACKUP_ENABLED=false`` starts nothing (but the manual route still works — see
  ``test_backup_api.py``);
* blank ``R2_BACKUP_*`` starts nothing;
* a pytest run starts nothing.

Then the worker itself: a due tick runs one backup tagged ``SCHEDULED``, a second tick
before the interval elapses is a local no-op, and a failure is recorded rather than raised
so the thread survives to try again.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.core.exceptions import ExternalServiceError
from app.db.base import session_scope
from app.db.enums import BackupStatus, BackupTrigger
from app.models.backup import BackupRun
from app.services import backup_service
from app.workers import db_backup
from app.workers.db_backup import DbBackupWorker, start_default_backup_worker

from backup_factory import DEFAULT_BACKUP_BUCKET, FakeBackupStore
from ebay_factory import make_settings


def _backup_settings(**overrides: object):
    values: dict[str, object] = {
        "r2_account_id": "test-account",
        "r2_backup_bucket": DEFAULT_BACKUP_BUCKET,
        "r2_access_key_id": "test-key-id",
        "r2_secret_access_key": "test-secret",
        "r2_backup_enabled": True,
    }
    values.update(overrides)
    return make_settings(**values)


@pytest.fixture(autouse=True)
def _no_singleton() -> Iterator[None]:
    """Drop the process-wide worker around every test (module state, not DB state)."""
    db_backup.reset_backup_worker()
    yield
    db_backup.reset_backup_worker()


# --------------------------------------------------------------------------- #
# Gates
# --------------------------------------------------------------------------- #
def test_the_schedule_can_be_paused_with_the_flag() -> None:
    settings = _backup_settings(r2_backup_enabled=False)

    assert settings.r2_backup_configured is True
    assert start_default_backup_worker(settings) is None
    assert db_backup.get_backup_worker(settings=settings).status().running is False


def test_unconfigured_backups_start_nothing() -> None:
    settings = make_settings(r2_backup_enabled=True)  # blank R2_BACKUP_BUCKET

    assert settings.r2_backup_configured is False
    assert start_default_backup_worker(settings) is None


def test_a_pytest_run_never_starts_the_worker() -> None:
    settings = _backup_settings()

    assert settings.r2_backup_configured is True
    assert db_backup._under_pytest() is True
    assert start_default_backup_worker(settings) is None


# --------------------------------------------------------------------------- #
# The worker itself
# --------------------------------------------------------------------------- #
def _worker(settings, store: FakeBackupStore) -> DbBackupWorker:
    return DbBackupWorker(settings=settings, tick_seconds=60, store_factory=lambda: store)


def test_the_tick_comes_from_the_default_and_cannot_spin() -> None:
    default = DbBackupWorker(settings=_backup_settings())
    spun = DbBackupWorker(settings=_backup_settings(), tick_seconds=0)

    assert default.status().tick_seconds == db_backup.CHECK_INTERVAL_SECONDS
    assert default.status().interval_hours == 24
    assert spun.status().tick_seconds == 1.0
    assert default.status().running is False


def test_a_due_tick_runs_one_scheduled_backup() -> None:
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)
    worker = _worker(settings, store)

    result = worker.run_once()

    assert result is not None
    assert len(store.uploaded) == 1
    assert store.metadata(result.object_key)["trigger"] == "SCHEDULED"
    status = worker.status()
    assert status.runs_completed == 1
    assert status.skipped_not_due == 0
    assert status.skipped_overlaps == 0
    assert status.last_object_key == result.object_key
    assert status.last_run_at is not None
    assert status.last_error is None
    with session_scope() as db:
        run = db.get(BackupRun, result.run_id)
        assert run is not None
        assert run.trigger == BackupTrigger.SCHEDULED
        assert run.status == BackupStatus.SUCCEEDED


def test_a_tick_before_the_interval_is_a_local_no_op() -> None:
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)
    worker = _worker(settings, store)

    assert worker.run_once() is not None
    assert len(store.uploaded) == 1

    # The second tick is inside the 24-hour window: one local query, no upload.
    assert worker.run_once() is None
    assert len(store.uploaded) == 1
    status = worker.status()
    assert status.runs_completed == 1
    assert status.skipped_not_due == 1


def test_a_failed_tick_is_recorded_and_the_worker_stays_usable() -> None:
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)
    store.fail_upload = ExternalServiceError("bucket gone", code="BACKUP_UPLOAD_FAILED")
    worker = _worker(settings, store)

    assert worker.run_once() is None
    failed = worker.status()
    # Recorded, not raised: the thread has to survive to try again.
    assert failed.runs_completed == 0
    assert failed.last_error == "bucket gone"

    # A failed backup does not count as success, so the next tick is due again.
    store.fail_upload = None
    assert worker.run_once() is not None
    assert worker.status().runs_completed == 1
    assert worker.status().last_error is None


def test_a_tick_is_skipped_while_another_backup_holds_the_lock() -> None:
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)
    worker = _worker(settings, store)

    assert backup_service._RUN_LOCK.acquire(blocking=False)
    try:
        assert worker.run_once() is None
    finally:
        backup_service._RUN_LOCK.release()

    assert worker.status().skipped_overlaps == 1
    assert store.uploaded == []


def test_start_and_stop_are_one_per_worker_and_clean(monkeypatch) -> None:
    # The loop runs a tick immediately on start; a ``None`` store keeps that tick off the DB.
    monkeypatch.setattr(db_backup, "get_backup_store", lambda settings=None: None)
    worker = DbBackupWorker(settings=_backup_settings(), tick_seconds=600)

    assert worker.start() is True
    assert worker.status().running is True
    # A second start would mean two loops racing the same backup lock.
    assert worker.start() is False

    assert worker.stop() is True
    assert worker.status().running is False
    assert worker.stop() is False


def test_the_singleton_is_shared_and_reset_stops_it(monkeypatch) -> None:
    monkeypatch.setattr(db_backup, "get_backup_store", lambda settings=None: None)
    settings = _backup_settings(r2_backup_interval_hours=12)

    first = db_backup.get_backup_worker(settings=settings)
    assert db_backup.get_backup_worker(settings=settings) is first
    assert first.status().interval_hours == 12

    first.start()
    db_backup.reset_backup_worker()

    assert first.status().running is False
    # The next caller gets a fresh worker rather than a stopped one.
    assert db_backup.get_backup_worker(settings=settings) is not first


def test_a_worker_without_a_store_is_a_no_op() -> None:
    settings = _backup_settings()
    worker = DbBackupWorker(settings=settings, store_factory=lambda: None)

    assert worker.run_once() is None
    assert worker.status().runs_completed == 0
    assert worker.status().last_error is None


def test_unconfigured_worker_does_nothing_even_if_a_store_is_injected() -> None:
    settings = make_settings()  # blank backup bucket
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    worker = _worker(settings, store)

    assert worker.run_once() is None
    assert store.uploaded == []
    assert worker.status().runs_completed == 0
