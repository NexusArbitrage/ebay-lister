"""Tests for ``scripts/backup_all.py`` — the nightly off-Mac copy of the DB and the photos.

Everything runs offline against temporary directories: the destination is just a folder, so no
sync client, no R2 bucket and no network is involved. The cases that matter are the ones that
would silently produce an unrestorable backup:

* a WAL-mode database whose newest rows are still only in ``app.db-wal`` must be captured whole
  (that is why the snapshot goes through SQLite's backup API and never ``shutil.copy``);
* a second run on the same day must skip the database *and* the photos (CloudStorage truncates
  sub-second mtimes, so a 1-second drift must not trigger a re-copy of 293 photos);
* retention must never delete the archive just written, nor a file the script did not name;
* a restore must refuse to overwrite a live database without ``--force`` and must drop stale
  ``-wal``/``-shm`` sidecars that would otherwise corrupt it.
"""

from __future__ import annotations

import os
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest
from app.core.config import Settings

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from scripts import backup_all  # noqa: E402
from scripts.backup_all import (  # noqa: E402
    DEST_ENV,
    BackupScriptError,
    archive_name,
    cloud_destination_warning,
    create_db_archive,
    db_archive_date,
    gunzip_archive,
    latest_db_archive,
    main,
    prune_db_archives,
    resolve_dest,
    resolve_int,
    restore_db_archive,
    sidecar_path,
    sync_photos,
    verify_archive,
    verify_latest,
)

from ebay_factory import make_settings  # noqa: E402


def _rows(db_path: Path) -> list[str]:
    connection = sqlite3.connect(str(db_path))
    try:
        return [row[0] for row in connection.execute("SELECT name FROM items ORDER BY id")]
    finally:
        connection.close()


def _make_db(path: Path, *, marker: str = "backup") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        connection.execute("INSERT INTO items (name) VALUES (?)", (marker,))
        connection.commit()
    finally:
        connection.close()
    return path


def _settings(tmp_path: Path, **overrides: object) -> tuple[Settings, Path]:
    """Settings pointing at a throwaway ``data/`` tree with one row in ``app.db``."""
    data_dir = tmp_path / "data"
    db_path = _make_db(data_dir / "db" / "app.db")
    values: dict[str, object] = {
        "database_url": f"sqlite:///{db_path}",
        "data_dir": data_dir,
        "processed_dir": None,
    }
    values.update(overrides)
    return make_settings(**values), db_path


def _processed(data_dir: Path, files: dict[str, str]) -> Path:
    root = data_dir / "processed"
    for relative, body in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")
    return root


def _fake_archive(dest_dir: Path, day: date) -> Path:
    """A stand-in archive file (pruning never looks inside)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive = dest_dir / archive_name(day)
    archive.write_bytes(b"archive")
    sidecar_path(archive).write_text("0" * 64 + f"  {archive.name}\n", encoding="utf-8")
    return archive


# --------------------------------------------------------------------------- #
# Destination & knobs
# --------------------------------------------------------------------------- #
def test_resolve_dest_prefers_the_flag_then_the_environment() -> None:
    assert resolve_dest("/tmp/flag", environ={DEST_ENV: "/tmp/env"}) == Path("/tmp/flag")
    assert resolve_dest(None, environ={DEST_ENV: "/tmp/env"}) == Path("/tmp/env")
    # A blank flag and a blank variable are the same as neither being set: never guess a path.
    with pytest.raises(BackupScriptError):
        resolve_dest("  ", environ={DEST_ENV: "  "})


def test_resolve_dest_without_a_flag_or_variable_is_an_error() -> None:
    with pytest.raises(BackupScriptError) as caught:
        resolve_dest(None, environ={})
    message = str(caught.value)
    assert "--dest" in message
    assert DEST_ENV in message


def test_resolve_int_reads_the_flag_then_the_variable_then_the_default() -> None:
    assert resolve_int(3, "EB_TEST", environ={"EB_TEST": "9"}, default=14) == 3
    assert resolve_int(None, "EB_TEST", environ={"EB_TEST": "9"}, default=14) == 9
    assert resolve_int(None, "EB_TEST", environ={}, default=14) == 14
    with pytest.raises(BackupScriptError) as caught:
        resolve_int(None, "EB_TEST", environ={"EB_TEST": "lots"}, default=14)
    assert "whole number" in str(caught.value)


# --------------------------------------------------------------------------- #
# Archive naming & sidecars
# --------------------------------------------------------------------------- #
def test_archive_names_round_trip_and_foreign_files_are_not_dated() -> None:
    day = date(2027, 1, 1)
    name = archive_name(day)
    assert name == "ebay-lister-2027-01-01.sqlite3.gz"
    assert db_archive_date(name) == day
    # Anything the script did not name is invisible to retention.
    assert db_archive_date("ebay-lister-manual.sqlite3.gz") is None
    assert db_archive_date("app.db") is None
    assert db_archive_date("ebay-lister-2027-01-01.sqlite3.gz.sha256") is None


def test_verify_archive_compares_the_sidecar_digest(tmp_path: Path) -> None:
    archive = tmp_path / "ebay-lister-2027-01-01.sqlite3.gz"
    archive.write_bytes(b"bytes")
    without_sidecar = verify_archive(archive)
    assert without_sidecar.ok is True  # no sidecar yet: nothing to contradict
    assert without_sidecar.expected is None

    sidecar_path(archive).write_text("f" * 64 + f"  {archive.name}\n", encoding="utf-8")
    check = verify_archive(archive)
    assert check.ok is False
    assert check.expected == "f" * 64


# --------------------------------------------------------------------------- #
# DB archive
# --------------------------------------------------------------------------- #
def test_create_db_archive_writes_a_verified_archive_and_sidecar(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path / "app.db")
    dest = tmp_path / "dest" / "db"

    report = create_db_archive(db_path, dest, when=date(2027, 1, 1))

    assert report.archive == dest / "ebay-lister-2027-01-01.sqlite3.gz"
    assert report.skipped is False
    assert report.verified is True  # the file was re-read from the destination
    assert report.table_count == 1
    assert report.size_bytes > 0 and report.compressed_bytes > 0
    assert report.sha256 == backup_all.backup_service.sha256_file(report.archive)
    assert sidecar_path(report.archive).read_text(encoding="utf-8").split() == [
        report.sha256,
        report.archive.name,
    ]
    assert verify_archive(report.archive).ok is True

    restored = tmp_path / "restored.sqlite3"
    gunzip_archive(report.archive, restored)
    assert _rows(restored) == ["backup"]
    assert latest_db_archive(dest) == report.archive
    # Nothing but the archive and its digest: no .part left behind.
    assert sorted(entry.name for entry in dest.iterdir()) == [
        "ebay-lister-2027-01-01.sqlite3.gz",
        "ebay-lister-2027-01-01.sqlite3.gz.sha256",
    ]


def test_create_db_archive_skips_a_same_day_archive_that_still_verifies(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path / "app.db")
    dest = tmp_path / "dest" / "db"
    first = create_db_archive(db_path, dest, when=date(2027, 1, 1))

    second = create_db_archive(db_path, dest, when=date(2027, 1, 1))

    assert second.skipped is True
    assert second.verified is True
    assert second.sha256 == first.sha256
    assert second.size_bytes == 0  # nothing was snapshotted this time
    assert second.compressed_bytes == first.compressed_bytes


def test_create_db_archive_rebuilds_when_the_sidecar_no_longer_matches(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path / "app.db")
    dest = tmp_path / "dest" / "db"
    create_db_archive(db_path, dest, when=date(2027, 1, 1))
    archive = dest / "ebay-lister-2027-01-01.sqlite3.gz"
    archive.write_bytes(b"truncated by a bad sync")

    report = create_db_archive(db_path, dest, when=date(2027, 1, 1))

    assert report.skipped is False
    assert report.verified is True
    assert verify_archive(archive).ok is True


def test_create_db_archive_captures_rows_still_only_in_the_wal(tmp_path: Path) -> None:
    db_path = tmp_path / "app.db"
    writer = sqlite3.connect(str(db_path))
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        writer.execute("INSERT INTO items (name) VALUES ('in-the-wal')")
        writer.commit()
        # While the writer is open the row lives in app.db-wal only: a plain file copy of
        # app.db would hand back a database that no longer has it.
        wal = Path(f"{db_path}-wal")
        assert wal.is_file() and wal.stat().st_size > 0

        report = create_db_archive(db_path, tmp_path / "dest", when=date(2027, 1, 1))
    finally:
        writer.close()

    restored = tmp_path / "restored.sqlite3"
    gunzip_archive(report.archive, restored)
    assert _rows(restored) == ["in-the-wal"]


def test_create_db_archive_dry_run_writes_nothing(tmp_path: Path) -> None:
    db_path = _make_db(tmp_path / "app.db")
    dest = tmp_path / "dest" / "db"

    report = create_db_archive(db_path, dest, when=date(2027, 1, 1), dry_run=True)

    assert report.skipped is True
    assert report.table_count == 1
    assert len(report.sha256) == 64
    assert list(dest.iterdir()) == []


def test_create_db_archive_rejects_a_missing_database(tmp_path: Path) -> None:
    with pytest.raises(BackupScriptError) as caught:
        create_db_archive(tmp_path / "app.db", tmp_path / "dest")
    assert "does not exist" in str(caught.value)


# --------------------------------------------------------------------------- #
# Retention
# --------------------------------------------------------------------------- #
def _kept_days(dest_dir: Path) -> set[date]:
    days: set[date] = set()
    for entry in dest_dir.iterdir():
        parsed = db_archive_date(entry.name)
        if parsed is not None:
            days.add(parsed)
    return days


def test_prune_keeps_the_daily_window_plus_one_keeper_per_week(tmp_path: Path) -> None:
    dest = tmp_path / "db"
    today = date(2027, 3, 31)
    for offset in range(60):
        _fake_archive(dest, today - timedelta(days=offset))

    removed = prune_db_archives(dest, daily=14, weekly=8)

    kept = _kept_days(dest)
    assert today in kept  # the archive just written always survives
    assert {today - timedelta(days=offset) for offset in range(14)} <= kept
    # One keeper per ISO week for the last 8 weeks. The newest archive of the three newest weeks
    # (Mar 31, Mar 28, Mar 21) is already inside the 14-day window, so 5 older weekly keepers
    # (Mar 14, Mar 7, Feb 28, Feb 21, Feb 14) survive beyond it.
    assert len({day.isocalendar()[:2] for day in kept}) == 8
    assert len(kept) == 14 + 5
    assert {
        date(2027, 3, 14),
        date(2027, 3, 7),
        date(2027, 2, 28),
        date(2027, 2, 21),
        date(2027, 2, 14),
    } <= kept
    assert len(removed) == 60 - len(kept)
    for name in removed:
        assert not (dest / name).exists()
        assert not sidecar_path(dest / name).exists()
    for day in kept:
        assert sidecar_path(dest / archive_name(day)).is_file()


def test_prune_never_deletes_the_newest_archive_or_foreign_files(tmp_path: Path) -> None:
    dest = tmp_path / "db"
    today = date(2027, 3, 31)
    _fake_archive(dest, today - timedelta(days=400))
    _fake_archive(dest, today)
    hand_copied = dest / "app-before-the-migration.db"
    hand_copied.write_bytes(b"mine")

    removed = prune_db_archives(dest, daily=0, weekly=0)

    assert removed == ("ebay-lister-2026-02-24.sqlite3.gz",)
    assert _kept_days(dest) == {today}
    assert hand_copied.is_file()


def test_prune_is_a_no_op_for_a_missing_or_single_archive_folder(tmp_path: Path) -> None:
    assert prune_db_archives(tmp_path / "nope") == ()
    dest = tmp_path / "db"
    _fake_archive(dest, date(2027, 3, 31))
    assert prune_db_archives(dest, daily=0, weekly=0) == ()
    assert _kept_days(dest) == {date(2027, 3, 31)}


# --------------------------------------------------------------------------- #
# Photo mirror
# --------------------------------------------------------------------------- #
PHOTOS = {
    "listing-1/a.jpg": "photo-a",
    "listing-1/b.jpg": "photo-bb",
    "_unassigned/c.jpg": "photo-c",
}


def _mirrored(dest_dir: Path) -> list[str]:
    return sorted(str(path.relative_to(dest_dir)) for path in dest_dir.rglob("*") if path.is_file())


def test_sync_photos_copies_new_files_and_then_skips_them(tmp_path: Path) -> None:
    source = _processed(tmp_path / "data", PHOTOS)
    dest = tmp_path / "dest" / "processed"

    first = sync_photos(source, dest)

    assert (first.copied, first.skipped, first.removed) == (3, 0, 0)
    assert first.bytes_copied == len("photo-a") + len("photo-bb") + len("photo-c")
    assert _mirrored(dest) == ["_unassigned/c.jpg", "listing-1/a.jpg", "listing-1/b.jpg"]
    assert (dest / "listing-1" / "b.jpg").read_text(encoding="utf-8") == "photo-bb"

    second = sync_photos(source, dest)

    assert (second.copied, second.skipped, second.removed) == (0, 3, 0)
    assert second.bytes_copied == 0
    # Nothing in flight is left in the mirror.
    assert [entry.name for entry in dest.rglob("*.part")] == []


def test_sync_photos_tolerates_the_sub_second_truncation_a_fileprovider_does(
    tmp_path: Path,
) -> None:
    # macOS CloudStorage drops sub-second timestamps, so a mirrored photo can come back with an
    # mtime up to a second off. Re-copying 293 photos every night would be the alternative.
    source = _processed(tmp_path / "data", {"listing-1/a.jpg": "photo-a"})
    dest = tmp_path / "dest" / "processed"
    sync_photos(source, dest)
    src_mtime = (source / "listing-1" / "a.jpg").stat().st_mtime
    os.utime(dest / "listing-1" / "a.jpg", (src_mtime, src_mtime + 1))

    report = sync_photos(source, dest)

    assert (report.copied, report.skipped) == (0, 1)

    # Two days of drift is a different file, not a rounding difference.
    os.utime(dest / "listing-1" / "a.jpg", (src_mtime, src_mtime + 48 * 3600))
    again = sync_photos(source, dest)

    assert (again.copied, again.skipped) == (1, 0)


def test_sync_photos_recopies_a_file_whose_size_changed(tmp_path: Path) -> None:
    source = _processed(tmp_path / "data", {"listing-1/a.jpg": "photo-a"})
    dest = tmp_path / "dest" / "processed"
    sync_photos(source, dest)
    (source / "listing-1" / "a.jpg").write_text("photo-a-reprocessed", encoding="utf-8")
    src_mtime = (source / "listing-1" / "a.jpg").stat().st_mtime
    os.utime(dest / "listing-1" / "a.jpg", (src_mtime, src_mtime))

    report = sync_photos(source, dest)

    assert report.copied == 1
    assert (dest / "listing-1" / "a.jpg").read_text(encoding="utf-8") == "photo-a-reprocessed"


def test_sync_photos_verify_hash_stamps_the_mtime_instead_of_recopying(tmp_path: Path) -> None:
    source = _processed(tmp_path / "data", {"listing-1/a.jpg": "photo-a"})
    dest = tmp_path / "dest" / "processed"
    sync_photos(source, dest)
    src_mtime = (source / "listing-1" / "a.jpg").stat().st_mtime
    os.utime(dest / "listing-1" / "a.jpg", (src_mtime, src_mtime + 48 * 3600))

    report = sync_photos(source, dest, verify_hash=True)

    assert (report.copied, report.skipped) == (0, 1)
    assert int((dest / "listing-1" / "a.jpg").stat().st_mtime) == int(src_mtime)
    # The stamped mirror is a plain skip on the next run.
    assert sync_photos(source, dest).skipped == 1


def test_sync_photos_ignores_mac_metadata_and_never_touches_unlisted_files(tmp_path: Path) -> None:
    source = _processed(
        tmp_path / "data",
        {
            "listing-1/a.jpg": "photo-a",
            ".DS_Store": "junk",
            "listing-1/._a.jpg": "resource fork",
        },
    )
    dest = tmp_path / "dest" / "processed"

    report = sync_photos(source, dest)

    assert report.copied == 1
    assert _mirrored(dest) == ["listing-1/a.jpg"]


def test_sync_photos_keeps_orphans_unless_delete_remote_is_passed(tmp_path: Path) -> None:
    source = _processed(tmp_path / "data", PHOTOS)
    dest = tmp_path / "dest" / "processed"
    sync_photos(source, dest)
    (source / "_unassigned" / "c.jpg").unlink()

    kept = sync_photos(source, dest)

    assert (kept.copied, kept.skipped, kept.removed) == (0, 2, 0)
    assert (dest / "_unassigned" / "c.jpg").is_file()  # the mirror may be the only copy left

    pruned = sync_photos(source, dest, delete_remote=True)

    assert (pruned.copied, pruned.removed) == (0, 1)
    assert _mirrored(dest) == ["listing-1/a.jpg", "listing-1/b.jpg"]


def test_sync_photos_dry_run_reports_without_writing(tmp_path: Path) -> None:
    source = _processed(tmp_path / "data", PHOTOS)
    dest = tmp_path / "dest" / "processed"

    report = sync_photos(source, dest, dry_run=True)

    assert report.copied == 3
    assert not dest.exists()


# --------------------------------------------------------------------------- #
# Restore
# --------------------------------------------------------------------------- #
def _archive(tmp_path: Path, *, marker: str = "restored") -> Path:
    db_path = _make_db(tmp_path / f"source-{marker}.sqlite3", marker=marker)
    return create_db_archive(db_path, tmp_path / "dest", when=date(2027, 1, 1)).archive


def test_restore_writes_a_usable_database(tmp_path: Path) -> None:
    archive = _archive(tmp_path, marker="from-tuesday")
    out = tmp_path / "restore" / "app.db"  # nested: the script must create the parent

    report = restore_db_archive(archive, out)

    assert report.out == out
    assert report.sha256_verified is True
    assert report.table_count == 1
    assert report.size_bytes > 0
    assert report.removed_sidecars == ()
    assert _rows(out) == ["from-tuesday"]
    # No temp files left beside the restored database.
    assert [entry.name for entry in out.parent.iterdir()] == ["app.db"]


def test_restore_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    out = tmp_path / "app.db"
    out.write_bytes(b"the live database")

    with pytest.raises(BackupScriptError) as caught:
        restore_db_archive(archive, out)
    assert "--force" in str(caught.value)
    assert out.read_bytes() == b"the live database"

    report = restore_db_archive(archive, out, force=True)

    assert report.sha256_verified is True
    assert _rows(out) == ["restored"]


def test_restore_rejects_a_sha256_mismatch_and_leaves_out_untouched(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    sidecar_path(archive).write_text("0" * 64 + f"  {archive.name}\n", encoding="utf-8")
    out = tmp_path / "app.db"
    out.write_bytes(b"the live database")

    with pytest.raises(BackupScriptError) as caught:
        restore_db_archive(archive, out, force=True)

    assert "SHA-256 mismatch" in str(caught.value)
    assert out.read_bytes() == b"the live database"
    assert [entry.name for entry in tmp_path.iterdir() if entry.name.startswith(".restore-")] == []


def test_restore_removes_stale_sqlite_sidecars(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    out = tmp_path / "app.db"
    out.write_bytes(b"old")
    sidecars = [Path(f"{out}{suffix}") for suffix in ("-wal", "-shm", "-journal")]
    for sidecar in sidecars:
        sidecar.write_bytes(b"stale")

    report = restore_db_archive(archive, out, force=True)

    assert set(report.removed_sidecars) == {
        f"app.db{suffix}" for suffix in ("-wal", "-shm", "-journal")
    }
    assert not any(sidecar.exists() for sidecar in sidecars)
    assert _rows(out) == ["restored"]


def test_restore_accepts_an_archive_without_a_sidecar(tmp_path: Path) -> None:
    archive = _archive(tmp_path)
    sidecar_path(archive).unlink()
    out = tmp_path / "app.db"

    report = restore_db_archive(archive, out)

    assert report.sha256_verified is False
    assert _rows(out) == ["restored"]


def test_restore_rejects_a_corrupt_archive(tmp_path: Path) -> None:
    archive = tmp_path / "ebay-lister-2027-01-01.sqlite3.gz"
    archive.write_bytes(b"this is not gzip data at all")
    out = tmp_path / "app.db"

    with pytest.raises(BackupScriptError) as caught:
        restore_db_archive(archive, out)

    assert "gzip" in str(caught.value).lower()
    assert not out.exists()


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def test_main_backs_up_once_and_then_skips_everything_on_a_second_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, _ = _settings(tmp_path)
    _processed(tmp_path / "data", PHOTOS)
    dest = tmp_path / "drive" / "ebay-lister-backups"

    first = main(["--dest", str(dest)], settings=settings, environ={})
    output = capsys.readouterr().out
    assert first == 0
    assert "database: wrote ebay-lister-" in output
    assert "re-read verified" in output
    assert "photos: copied 3 file(s)" in output
    assert "Backup complete." in output
    archives = list((dest / "db").glob("*.sqlite3.gz"))
    assert len(archives) == 1
    assert (dest / "processed" / "listing-1" / "a.jpg").is_file()

    second = main(["--dest", str(dest)], settings=settings, environ={})
    output = capsys.readouterr().out
    assert second == 0
    assert "database: skipped ebay-lister-" in output
    assert "already present and verified" in output
    assert "photos: copied 0 file(s) (0 B), unchanged 3, removed 0" in output
    assert list((dest / "db").glob("*.sqlite3.gz")) == archives


def test_main_reads_the_destination_from_the_environment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, _ = _settings(tmp_path)
    _processed(tmp_path / "data", {"listing-1/a.jpg": "photo-a"})
    dest = tmp_path / "env-dest"

    assert main([], settings=settings, environ={DEST_ENV: str(dest)}) == 0

    assert f"Backup destination: {dest}" in capsys.readouterr().out
    assert (dest / "processed" / "listing-1" / "a.jpg").is_file()


def test_main_without_a_destination_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, _ = _settings(tmp_path)

    assert main([], settings=settings, environ={}) == 2

    captured = capsys.readouterr()
    assert "No backup destination" in captured.err
    assert captured.out == ""


def test_main_fails_the_run_when_a_source_is_missing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, _ = _settings(tmp_path)  # no data/processed in this tree
    dest = tmp_path / "dest"

    assert main(["--dest", str(dest), "--skip-db"], settings=settings, environ={}) == 1

    captured = capsys.readouterr()
    assert "photos: FAILED" in captured.out
    assert "Backup FAILED: photos" in captured.err


def test_main_dry_run_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings, _ = _settings(tmp_path)
    _processed(tmp_path / "data", PHOTOS)
    dest = tmp_path / "dest"

    assert main(["--dest", str(dest), "--dry-run"], settings=settings, environ={}) == 0

    assert "would write ebay-lister-" in capsys.readouterr().out
    assert [path for path in dest.rglob("*") if path.is_file()] == []


def test_main_verify_then_restore_round_trip(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, db_path = _settings(
        tmp_path,
    )
    dest = tmp_path / "dest"
    assert main(["--dest", str(dest), "--skip-photos"], settings=settings, environ={}) == 0
    capsys.readouterr()

    assert main(["--dest", str(dest), "--verify"], settings=settings, environ={}) == 0
    assert "integrity_check passed" in capsys.readouterr().out

    restored = tmp_path / "elsewhere" / "app.db"
    options = ["--dest", str(dest), "--restore-db", "--out", str(restored)]
    assert main(options, settings=settings, environ={}) == 0
    output = capsys.readouterr().out
    assert "Stop the backend before restoring" in output
    assert _rows(restored) == ["backup"]

    # The real app.db is untouched, and a second restore onto the same file needs --force.
    assert _rows(db_path) == ["backup"]
    assert main(options, settings=settings, environ={}) == 1
    assert "--force" in capsys.readouterr().err


def test_main_verify_without_an_archive_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, _ = _settings(tmp_path)
    dest = tmp_path / "empty-dest"

    assert verify_latest(dest) == 1
    assert latest_db_archive(dest / "db") is None
    assert "no database archive" in capsys.readouterr().err


def test_strict_turns_the_cloudstorage_warning_into_a_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    settings, _ = _settings(tmp_path)
    dest = (
        tmp_path
        / "Library"
        / "CloudStorage"
        / "GoogleDrive-someone@example.com"
        / "My Drive"
        / "ebay-lister-backups"
    )
    dest.mkdir(parents=True)
    monkeypatch.setattr(backup_all, "_sync_client_running", lambda _parts: False)

    warning = cloud_destination_warning(dest)
    assert warning is not None and "CloudStorage" in warning

    assert main(["--dest", str(dest), "--strict"], settings=settings, environ={}) == 2
    assert "WARNING:" in capsys.readouterr().out

    # Without --strict the run still completes: a local-only copy beats no copy.
    assert main(["--dest", str(dest), "--skip-photos"], settings=settings, environ={}) == 0
    output = capsys.readouterr().out
    assert "WARNING:" in output
    assert "Backup complete." in output


def test_cloud_destination_warning_is_silent_outside_cloudstorage(tmp_path: Path) -> None:
    assert cloud_destination_warning(tmp_path / "plain-folder") is None
