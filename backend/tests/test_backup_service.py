"""Tests for the backup pipeline (:mod:`app.services.backup_service`).

The interesting guarantees are the ones a naive implementation gets wrong:

* the snapshot is **consistent** while the source is in WAL mode (rows that still live in
  the ``-wal`` file must be in the copy);
* the integrity check runs on the snapshot and rejects a corrupt file;
* a failed upload records ``FAILED`` with the error and leaves no archive behind;
* the run lock turns a concurrent attempt into ``409 BACKUP_IN_PROGRESS``;
* retention is age-based, deletes only old archives and never deletes the newest one.
"""

from __future__ import annotations

import gzip
import hashlib
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from app.core.exceptions import ConflictError, ExternalServiceError
from app.db.enums import BackupStatus, BackupTrigger
from app.models.backup import BackupRun
from app.services import backup_service

from backup_factory import DEFAULT_BACKUP_BUCKET, FakeBackupStore
from ebay_factory import make_settings


def _backup_settings(**overrides: object):
    """Settings with the backup bucket configured (the image bucket stays blank)."""
    values: dict[str, object] = {
        "r2_account_id": "test-account",
        "r2_backup_bucket": DEFAULT_BACKUP_BUCKET,
        "r2_access_key_id": "test-key-id",
        "r2_secret_access_key": "test-secret",
        "r2_backup_enabled": True,
    }
    values.update(overrides)
    return make_settings(**values)


def _make_wal_database(path: Path) -> None:
    """A WAL-mode database whose newest row is still in the ``-wal`` file."""
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        connection.execute("INSERT INTO items (name) VALUES ('first')")
        connection.commit()
        connection.execute("INSERT INTO items (name) VALUES ('still-in-wal')")
        connection.commit()
        assert path.with_name(path.name + "-wal").exists()
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Snapshot pipeline
# --------------------------------------------------------------------------- #
def test_snapshot_includes_rows_still_in_the_wal(tmp_path: Path) -> None:
    source = tmp_path / "live.db"
    _make_wal_database(source)
    target = tmp_path / "snapshot.sqlite3"

    backup_service.create_snapshot(source, target)

    copy = sqlite3.connect(str(target))
    try:
        names = [row[0] for row in copy.execute("SELECT name FROM items ORDER BY id")]
    finally:
        copy.close()
    assert names == ["first", "still-in-wal"]
    assert backup_service.integrity_check(target) == "ok"


def test_create_snapshot_refuses_a_missing_source(tmp_path: Path) -> None:
    with pytest.raises(backup_service.BackupError):
        backup_service.create_snapshot(tmp_path / "nope.db", tmp_path / "snapshot.sqlite3")
    assert not (tmp_path / "snapshot.sqlite3").exists()


def test_integrity_check_rejects_a_corrupt_file(tmp_path: Path) -> None:
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"this is not a sqlite database" * 100)

    with pytest.raises(backup_service.BackupError):
        backup_service.integrity_check(corrupt)


def test_object_key_uses_the_prefix_and_a_utc_stamp() -> None:
    settings = _backup_settings(r2_backup_key_prefix="db/")

    key = backup_service.backup_object_key(settings, datetime(2026, 12, 19, 3, 15, 0))

    assert key == "db/ebay-lister-20261219-031500.sqlite3.gz"
    assert settings.r2_backup_prefix == "db/"


# --------------------------------------------------------------------------- #
# run_backup
# --------------------------------------------------------------------------- #
def test_run_backup_uploads_a_verifiable_archive_and_records_success(db_session, tmp_path) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)
    when = datetime(2026, 12, 19, 3, 15, 0)

    result = backup_service.run_backup(
        db_session,
        store=store,
        settings=settings,
        trigger=BackupTrigger.MANUAL,
        now=when,
    )

    key = "db/ebay-lister-20261219-031500.sqlite3.gz"
    assert result.object_key == key
    assert result.bucket == settings.r2_backup_bucket
    assert store.uploaded == [key]
    assert store.metadata(key)["sha256"] == result.sha256
    assert store.metadata(key)["tables"] == str(result.table_count)
    assert store.metadata(key)["trigger"] == "MANUAL"
    # 39 tables before 0026 added ``vinted_listings``.
    assert result.table_count == 40
    assert result.size_bytes > 0
    assert result.compressed_bytes == len(store.read_bytes(key))
    assert result.sha256 == hashlib.sha256(store.read_bytes(key)).hexdigest()

    # The uploaded bytes decompress to a healthy SQLite database with the seeded rows in it.
    unpacked = tmp_path / "restored.sqlite3"
    unpacked.write_bytes(gzip.decompress(store.read_bytes(key)))
    assert backup_service.integrity_check(unpacked) == "ok"
    restored = sqlite3.connect(str(unpacked))
    try:
        settings_rows = restored.execute("SELECT COUNT(*) FROM app_settings").fetchone()[0]
    finally:
        restored.close()
    assert settings_rows > 0

    db_session.expire_all()
    run = db_session.get(BackupRun, result.run_id)
    assert run is not None
    assert run.status == BackupStatus.SUCCEEDED
    assert run.trigger == BackupTrigger.MANUAL
    assert run.bucket == settings.r2_backup_bucket
    assert run.object_key == key
    assert run.sha256 == result.sha256
    assert run.size_bytes == result.size_bytes
    assert run.compressed_bytes == result.compressed_bytes
    assert run.table_count == 40
    assert run.duration_ms is not None and run.duration_ms >= 0
    assert run.error is None
    assert run.finished_at is not None


def test_run_backup_records_failure_and_reraises_when_the_upload_fails(db_session) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)
    store.fail_upload = ExternalServiceError("the bucket is read-only", code="BACKUP_UPLOAD_FAILED")

    with pytest.raises(ExternalServiceError):
        backup_service.run_backup(db_session, store=store, settings=settings)

    assert store.uploaded == []
    db_session.expire_all()
    run = backup_service.latest_run(db_session)
    assert run is not None
    assert run.status == BackupStatus.FAILED
    assert run.error is not None and "read-only" in run.error
    assert run.object_key is not None and run.object_key.endswith(".sqlite3.gz")
    assert run.finished_at is not None


def test_a_second_backup_while_one_is_running_is_a_conflict(db_session) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(settings.r2_backup_bucket)

    assert backup_service._RUN_LOCK.acquire(blocking=False)
    try:
        assert backup_service.backup_is_running() is True
        with pytest.raises(ConflictError) as caught:
            backup_service.run_backup(db_session, store=store, settings=settings)
    finally:
        backup_service._RUN_LOCK.release()

    assert caught.value.code == "BACKUP_IN_PROGRESS"
    assert store.uploaded == []
    db_session.expire_all()
    assert backup_service.latest_run(db_session) is None


# --------------------------------------------------------------------------- #
# Retention
# --------------------------------------------------------------------------- #
def test_retention_deletes_only_archives_older_than_the_window() -> None:
    now = datetime(2026, 12, 19, 3, 0, 0)
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET, now=now)
    store.seed("db/old-1.sqlite3.gz", b"a", last_modified=now - timedelta(days=45))
    store.seed("db/old-2.sqlite3.gz", b"b", last_modified=now - timedelta(days=31))
    store.seed("db/recent.sqlite3.gz", b"c", last_modified=now - timedelta(days=3))

    pruned = backup_service.prune_old_archives(store, prefix="db/", retention_days=30, now=now)

    assert pruned == ["db/old-1.sqlite3.gz", "db/old-2.sqlite3.gz"]
    assert store.keys == ["db/recent.sqlite3.gz"]


def test_retention_never_deletes_the_newest_archive_even_when_it_is_old() -> None:
    now = datetime(2026, 12, 19, 3, 0, 0)
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET, now=now)
    store.seed("db/old-1.sqlite3.gz", b"a", last_modified=now - timedelta(days=90))
    store.seed("db/old-2.sqlite3.gz", b"b", last_modified=now - timedelta(days=60))

    pruned = backup_service.prune_old_archives(store, prefix="db/", retention_days=30, now=now)

    # Both are past the window, but the newest object is the only backup left: keep it.
    assert pruned == ["db/old-1.sqlite3.gz"]
    assert store.keys == ["db/old-2.sqlite3.gz"]


def test_retention_never_deletes_the_archive_just_uploaded() -> None:
    now = datetime(2026, 12, 19, 3, 0, 0)
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET, now=now)
    old = "db/old.sqlite3.gz"
    fresh = "db/fresh.sqlite3.gz"
    # The "fresh" key is dated older on purpose; ``keep`` must protect it regardless.
    store.seed(old, b"a", last_modified=now)
    store.seed(fresh, b"b", last_modified=now - timedelta(days=100))

    pruned = backup_service.prune_old_archives(
        store, prefix="db/", retention_days=30, keep={fresh}, now=now
    )

    assert pruned == []
    assert store.keys == [fresh, old]


def test_retention_is_a_no_op_when_switched_off_or_listing_fails() -> None:
    now = datetime(2026, 12, 19, 3, 0, 0)
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET, now=now)
    store.seed("db/a.sqlite3.gz", b"a", last_modified=now - timedelta(days=99))
    store.seed("db/b.sqlite3.gz", b"b", last_modified=now - timedelta(days=98))

    assert backup_service.prune_old_archives(store, prefix="db/", retention_days=0, now=now) == []

    store.fail_list = RuntimeError("r2 is unreachable")
    assert (
        backup_service.prune_old_archives(store, prefix="db/", retention_days=30, now=now) == []
    )
    assert "db/a.sqlite3.gz" in store.keys


# --------------------------------------------------------------------------- #
# Schedule and overview
# --------------------------------------------------------------------------- #
def test_is_due_uses_the_last_successful_run(db_session) -> None:
    settings = _backup_settings(r2_backup_interval_hours=24)
    now = datetime(2026, 12, 19, 12, 0, 0)

    assert backup_service.is_due(db_session, settings, now=now) is True

    # A failed attempt does not reset the schedule.
    db_session.add(
        BackupRun(
            trigger=BackupTrigger.MANUAL,
            status=BackupStatus.FAILED,
            bucket="b",
            started_at=now - timedelta(hours=1),
            finished_at=now - timedelta(hours=1),
        )
    )
    db_session.commit()
    assert backup_service.is_due(db_session, settings, now=now) is True

    # A recent success pushes the next backup out by the interval.
    db_session.add(
        BackupRun(
            trigger=BackupTrigger.MANUAL,
            status=BackupStatus.SUCCEEDED,
            bucket="b",
            started_at=now - timedelta(hours=2),
            finished_at=now - timedelta(hours=2),
        )
    )
    db_session.commit()
    assert backup_service.is_due(db_session, settings, now=now) is False
    assert backup_service.is_due(db_session, settings, now=now + timedelta(hours=23)) is True

    # A zero interval disables the automatic schedule entirely.
    disabled = _backup_settings(r2_backup_interval_hours=0)
    assert backup_service.is_due(db_session, disabled, now=now + timedelta(days=5)) is False


def test_overview_reports_configuration_and_due_state(db_session) -> None:
    settings = _backup_settings()

    view = backup_service.overview(db_session, settings, now=datetime(2026, 12, 19, 12, 0, 0))

    assert view.configured is True
    assert view.enabled is True
    assert view.bucket == DEFAULT_BACKUP_BUCKET
    assert view.prefix == "db/"
    assert view.interval_hours == 24
    assert view.retention_days == 30
    assert view.running is False
    assert view.due_now is True
    assert view.next_due_at is None
    assert view.latest is None
    assert view.last_success is None
    assert view.recent == ()


def test_overview_is_not_due_when_backups_are_unconfigured(db_session) -> None:
    settings = make_settings()  # blank R2_BACKUP_BUCKET

    view = backup_service.overview(db_session, settings)

    assert view.configured is False
    assert view.due_now is False
    assert view.next_due_at is None
