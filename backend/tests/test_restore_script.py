"""Tests for ``scripts/restore_db_from_r2.py`` — the operator's way back from a bad day.

The script is exercised through the same narrow ``BackupStore`` protocol the service uses, so
every case runs offline: latest selection, SHA-256 verification against the object metadata,
gunzip + ``PRAGMA integrity_check``, ``--force`` protection, stale ``-wal``/``-shm`` removal,
and the CLI's exit codes (0 ok, 1 failed, 2 not configured).
"""

from __future__ import annotations

import gzip
import hashlib
import io
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from app.services.storage.r2_backup import BackupObject

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts.restore_db_from_r2 import (  # noqa: E402
    RestoreError,
    main,
    restore_archive,
    select_latest,
)

from backup_factory import DEFAULT_BACKUP_BUCKET, FakeBackupStore  # noqa: E402
from ebay_factory import make_settings  # noqa: E402

KEY = "db/ebay-lister-20261219-031500.sqlite3.gz"


def _backup_settings(**overrides: object):
    values: dict[str, object] = {
        "r2_account_id": "test-account",
        "r2_backup_bucket": DEFAULT_BACKUP_BUCKET,
        "r2_access_key_id": "test-key-id",
        "r2_secret_access_key": "test-secret",
    }
    values.update(overrides)
    return make_settings(**values)


def _snapshot_bytes(tmp_path: Path, *, marker: str = "restored") -> bytes:
    path = tmp_path / f"source-{marker}.sqlite3"
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        connection.execute("INSERT INTO items (name) VALUES (?)", (marker,))
        connection.commit()
    finally:
        connection.close()
    return path.read_bytes()


def _gzip_bytes(snapshot: bytes) -> bytes:
    buffer = io.BytesIO()
    with gzip.GzipFile(fileobj=buffer, mode="wb", mtime=0) as handle:
        handle.write(snapshot)
    return buffer.getvalue()


def _seed(
    store: FakeBackupStore,
    tmp_path: Path,
    key: str = KEY,
    *,
    marker: str = "restored",
    digest: bool = True,
    metadata_sha256: str | None = None,
) -> bytes:
    archive = _gzip_bytes(_snapshot_bytes(tmp_path, marker=marker))
    metadata: dict[str, str] = {"tables": "1"}
    if digest:
        metadata["sha256"] = metadata_sha256 or hashlib.sha256(archive).hexdigest()
    store.seed(key, archive, metadata=metadata)
    return archive


def _rows(db_path: Path) -> list[str]:
    connection = sqlite3.connect(str(db_path))
    try:
        return [row[0] for row in connection.execute("SELECT name FROM items ORDER BY id")]
    finally:
        connection.close()


# --------------------------------------------------------------------------- #
# Latest selection
# --------------------------------------------------------------------------- #
def test_select_latest_prefers_last_modified_then_key() -> None:
    now = datetime(2026, 12, 19, 3, 0, 0, tzinfo=UTC)
    older = BackupObject("db/a.sqlite3.gz", 1, now - timedelta(days=1))
    newer = BackupObject("db/b.sqlite3.gz", 1, now)

    assert select_latest([]) is None
    assert select_latest([older, newer]) == newer
    # Same timestamp: the key embeds the UTC stamp, so lexical order is chronological.
    same_time = BackupObject("db/c.sqlite3.gz", 1, now)
    assert select_latest([newer, same_time]) == same_time


# --------------------------------------------------------------------------- #
# restore_archive
# --------------------------------------------------------------------------- #
def test_restore_verifies_and_writes_a_usable_database(tmp_path: Path) -> None:
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path, marker="backup-42")
    out = tmp_path / "restore" / "app.db"  # nested target: the script must create the parent

    report = restore_archive(store, key=KEY, out=out)

    assert report.key == KEY
    assert report.out == out
    assert report.sha256_verified is True
    assert report.table_count == 1
    assert report.size_bytes > 0
    assert report.compressed_bytes > 0
    assert report.removed_sidecars == ()
    assert out.is_file()
    assert _rows(out) == ["backup-42"]
    # No temp files left beside the restored database.
    assert [entry.name for entry in out.parent.iterdir()] == ["app.db"]


def test_restore_refuses_to_overwrite_out_without_force(tmp_path: Path) -> None:
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path)
    out = tmp_path / "app.db"
    out.write_bytes(b"the live database")

    with pytest.raises(RestoreError) as caught:
        restore_archive(store, key=KEY, out=out)
    assert "--force" in str(caught.value)
    assert out.read_bytes() == b"the live database"

    report = restore_archive(store, key=KEY, out=out, force=True)
    assert report.sha256_verified is True
    assert _rows(out) == ["restored"]


def test_restore_rejects_a_sha256_mismatch_and_leaves_out_untouched(tmp_path: Path) -> None:
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path, metadata_sha256="0" * 64)
    out = tmp_path / "app.db"

    with pytest.raises(RestoreError) as caught:
        restore_archive(store, key=KEY, out=out)

    assert "SHA-256 mismatch" in str(caught.value)
    assert not out.exists()
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".restore-")] == []


def test_restore_accepts_an_archive_without_digest_metadata(tmp_path: Path) -> None:
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path, digest=False)
    out = tmp_path / "app.db"

    report = restore_archive(store, key=KEY, out=out)

    assert report.sha256_verified is False
    assert _rows(out) == ["restored"]


def test_restore_removes_stale_sqlite_sidecars(tmp_path: Path) -> None:
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path)
    out = tmp_path / "app.db"
    out.write_bytes(b"old")
    sidecars = [Path(f"{out}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
    for sidecar in sidecars:
        sidecar.write_bytes(b"stale")

    report = restore_archive(store, key=KEY, out=out, force=True)

    expected_removed = {f"app.db{suffix}" for suffix in ("-wal", "-shm", "-journal")}
    assert set(report.removed_sidecars) == expected_removed
    assert not any(sidecar.exists() for sidecar in sidecars)
    assert _rows(out) == ["restored"]


def test_restore_rejects_a_corrupt_gzip_archive(tmp_path: Path) -> None:
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    body = b"this is not gzip data at all"
    store.seed(KEY, body, metadata={"sha256": hashlib.sha256(body).hexdigest()})
    out = tmp_path / "app.db"

    with pytest.raises(RestoreError) as caught:
        restore_archive(store, key=KEY, out=out)

    assert "gzip" in str(caught.value).lower()
    assert not out.exists()


def test_restore_rejects_a_gzip_of_a_non_sqlite_file(tmp_path: Path) -> None:
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    body = _gzip_bytes(b"definitely not a sqlite database" * 50)
    store.seed(KEY, body, metadata={"sha256": hashlib.sha256(body).hexdigest()})
    out = tmp_path / "app.db"

    with pytest.raises(RestoreError):
        restore_archive(store, key=KEY, out=out)

    assert not out.exists()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_cli_list_prints_newest_first(tmp_path: Path, capsys) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    now = datetime(2026, 12, 19, 3, 0, 0, tzinfo=UTC)
    store.seed("db/old.sqlite3.gz", b"a", last_modified=now - timedelta(days=2))
    store.seed(KEY, b"bb", last_modified=now)

    code = main(["--list"], store=store, settings=settings)

    assert code == 0
    out = capsys.readouterr().out.strip().splitlines()
    assert len(out) == 2
    assert out[0].endswith(KEY)
    assert out[1].endswith("db/old.sqlite3.gz")
    assert "2026-12-19 03:00:00Z" in out[0]


def test_cli_list_on_an_empty_bucket_says_so(capsys) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)

    code = main(["--list"], store=store, settings=settings)

    assert code == 0
    assert "No backups under" in capsys.readouterr().out


def test_cli_download_latest_writes_out(tmp_path: Path, capsys) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path, marker="latest-one")
    out = tmp_path / "restored" / "app.db"

    code = main(["--download", "latest", "--out", str(out)], store=store, settings=settings)

    assert code == 0
    printed = capsys.readouterr().out
    assert f"Restored {KEY}" in printed
    assert "verified against the object's metadata" in printed
    assert _rows(out) == ["latest-one"]


def test_cli_download_by_explicit_key(tmp_path: Path) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path, key="db/older.sqlite3.gz", marker="specific")
    out = tmp_path / "app.db"

    code = main(
        ["--download", "db/older.sqlite3.gz", "--out", str(out)],
        store=store,
        settings=settings,
    )

    assert code == 0
    assert _rows(out) == ["specific"]


def test_cli_returns_2_when_backups_are_not_configured(capsys) -> None:
    settings = make_settings()  # blank R2_BACKUP_BUCKET → get_backup_store returns None

    code = main(["--list"], settings=settings)

    assert code == 2
    captured = capsys.readouterr()
    assert "R2_BACKUP_BUCKET" in captured.err


def test_cli_returns_1_when_the_bucket_has_no_backups(tmp_path: Path, capsys) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)

    code = main(
        ["--download", "latest", "--out", str(tmp_path / "app.db")],
        store=store,
        settings=settings,
    )

    assert code == 1
    assert "no backups" in capsys.readouterr().err.lower()


def test_cli_returns_1_when_out_exists_without_force(tmp_path: Path, capsys) -> None:
    settings = _backup_settings()
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)
    _seed(store, tmp_path)
    out = tmp_path / "app.db"
    out.write_bytes(b"live")

    code = main(["--download", "latest", "--out", str(out)], store=store, settings=settings)

    assert code == 1
    assert "--force" in capsys.readouterr().err
    assert out.read_bytes() == b"live"


def test_cli_requires_out_for_download() -> None:
    settings = _backup_settings()
    store = FakeBackupStore(DEFAULT_BACKUP_BUCKET)

    with pytest.raises(SystemExit) as exited:
        main(["--download", "latest"], store=store, settings=settings)

    assert exited.value.code == 2
