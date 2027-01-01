"""Nightly local backup: a WAL-safe SQLite snapshot plus an incremental photo mirror.

``POST /api/v1/backups/run`` already ships a verified copy of ``data/db/app.db`` to a private
R2 bucket, but two things stay on this Mac unless something else copies them:

* the photos under ``data/processed/`` — the only copy of every photo, because the public R2
  image host only ever receives the photos of a listing that was actually *published* (drafts,
  orphans and ``_unassigned`` shots are never uploaded anywhere);
* a second, off-vendor copy of the database, for the day the credentials, the bucket or the
  whole R2 account is what got lost.

This script is that second copy. It is deliberately boring and dependency-free (stdlib plus the
helpers :mod:`app.services.backup_service` already exposes) because it has to keep working when
the API does not, and it makes **no network calls**: the destination is a folder — Google Drive,
iCloud, an external drive — and the sync client beside it is what carries the bytes off the Mac.

What one run does:

1. **DB step** — ``create_snapshot()`` (SQLite's online backup API, safe while uvicorn writes; a
   ``shutil.copy`` could capture a torn database plus a half-applied ``-wal``),
   ``PRAGMA integrity_check``, deterministic gzip + SHA-256, one archive per day
   (``db/ebay-lister-YYYY-MM-DD.sqlite3.gz``) with a ``.sha256`` sidecar, then a **re-read of
   the written file** so a truncated sync fails here rather than on restore day.
2. **Retention** — keep the newest ``--daily`` (14) archives plus the newest archive of each of
   the last ``--weekly`` (8) ISO weeks. Age-based, like ``backup_service.prune_old_archives``:
   the newest archive is never deleted, and only files this script names are ever candidates, so
   a hand-copied file in the same folder stays put.
3. **Photo step** — an **incremental** mirror of ``data/processed/`` into ``processed/``: only
   files whose size or mtime changed are copied, nothing is deleted unless ``--delete-remote``
   is passed. Timestamps are compared with a 2-second tolerance because macOS CloudStorage
   (Google Drive / iCloud FileProvider) truncates sub-second mtimes — an exact comparison would
   re-copy every photo every night.
4. **Restore** — ``--restore-db [--force]`` puts the newest archive back after verifying its
   sidecar and its integrity, and drops stale ``-wal``/``-shm``/``-journal`` sidecars.
   **Stop the backend first**: SQLite does not know a file was replaced underneath it.

Configuration: ``--dest`` wins over ``EB_LISTER_BACKUP_DEST``. With neither set the script exits
``2`` instead of guessing — no personal paths or account names are baked into this file.

    EB_LISTER_BACKUP_DEST="/path/to/My Drive/ebay-lister-backups" \\
        .venv/bin/python scripts/backup_all.py

Run it from ``backend/`` (``DATABASE_URL`` and ``DATA_DIR`` are relative): ``make backup`` does.

Exit codes: ``0`` ok, ``1`` a step failed, ``2`` misconfigured (no destination, strict warning).
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import subprocess
import sys
import tempfile
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import Settings, get_settings  # noqa: E402
from app.db.base import sqlite_path, utcnow  # noqa: E402
from app.services import backup_service  # noqa: E402

#: Environment variable holding the backup folder (the launchd agent and ``make backup`` use it).
DEST_ENV = "EB_LISTER_BACKUP_DEST"

#: Sub-folders inside the destination: dated DB archives and the mirrored photo tree.
DB_DIR_NAME = "db"
PHOTO_DIR_NAME = "processed"

#: ``ebay-lister-2027-01-01.sqlite3.gz`` — the date makes the folder self-describing and sortable.
ARCHIVE_PREFIX = "ebay-lister-"
ARCHIVE_DATE_FORMAT = "%Y-%m-%d"

#: Companion file holding the archive's SHA-256 (``sha256sum -c`` compatible).
SIDECAR_SUFFIX = ".sha256"

#: In-flight copy name. A CloudStorage provider that syncs mid-write must never see a partial
#: file under the final name, so every write lands here first and is renamed into place.
PARTIAL_SUFFIX = ".part"

#: Retention: 14 daily archives plus one keeper per week for the last 8 weeks.
DAILY_KEEP = 14
WEEKLY_KEEP = 8

#: Optional env overrides for the two retention knobs above (``--daily``/``--weekly`` win).
DAILY_ENV = "EB_LISTER_BACKUP_DAILY"
WEEKLY_ENV = "EB_LISTER_BACKUP_WEEKLY"

#: Seconds of mtime slop that still counts as "same file" (FileProvider truncates sub-seconds).
MTIME_TOLERANCE_SECONDS = 2

#: Provider directory prefix → the process-name pattern that means "the client is running".
_PROVIDER_PATTERNS = {
    "googledrive": "GoogleDrive|Google Drive",
    "onedrive": "OneDrive",
    "dropbox": "Dropbox",
}

#: SQLite sidecars that go stale next to a restored database.
SIDECAR_FILE_SUFFIXES = ("-wal", "-shm", "-journal")


class BackupScriptError(RuntimeError):
    """A step failed for a reason the operator should see verbatim."""


@dataclass(frozen=True, slots=True)
class DbArchiveReport:
    """What one :func:`create_db_archive` call produced (or would produce)."""

    archive: Path
    sha256: str
    size_bytes: int
    compressed_bytes: int
    table_count: int
    skipped: bool
    verified: bool


@dataclass(frozen=True, slots=True)
class ArchiveCheck:
    """Result of comparing an archive against its ``.sha256`` sidecar."""

    archive: Path
    ok: bool
    digest: str
    expected: str | None


@dataclass(frozen=True, slots=True)
class PhotoSyncReport:
    """What one :func:`sync_photos` call copied, skipped or removed."""

    copied: int = 0
    skipped: int = 0
    removed: int = 0
    bytes_copied: int = 0


@dataclass(frozen=True, slots=True)
class LocalRestoreReport:
    """What one :func:`restore_db_archive` call did."""

    archive: Path
    out: Path
    size_bytes: int
    table_count: int
    sha256_verified: bool
    removed_sidecars: tuple[str, ...] = ()


# --------------------------------------------------------------------------- #
# Destination
# --------------------------------------------------------------------------- #
def resolve_dest(cli_value: str | None, *, environ: Mapping[str, str] | None = None) -> Path:
    """``--dest`` → ``EB_LISTER_BACKUP_DEST`` → a clear error (never a guessed path)."""
    env = os.environ if environ is None else environ
    raw = (cli_value or "").strip() or (env.get(DEST_ENV) or "").strip()
    if not raw:
        raise BackupScriptError(
            f"No backup destination: pass --dest PATH or set {DEST_ENV}. "
            "Nothing is written without one."
        )
    return Path(raw).expanduser()


def resolve_int(
    cli_value: int | None, name: str, *, environ: Mapping[str, str] | None = None, default: int
) -> int:
    """``--flag`` → ``$name`` → ``default`` (a bad value is an error, never a silent 0)."""
    if cli_value is not None:
        return cli_value
    env = os.environ if environ is None else environ
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise BackupScriptError(f"{name} must be a whole number, got {raw!r}") from exc


def ensure_dest_writable(dest: Path) -> Path:
    """Create ``dest`` if needed and prove it is writable before any work starts."""
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise BackupScriptError(f"Cannot create the backup destination {dest}: {exc}") from exc
    if not os.access(dest, os.W_OK):
        raise BackupScriptError(
            f"The backup destination {dest} is not writable. On macOS the root of a "
            "~/Library/CloudStorage domain is read-only — use the 'My Drive' (or equivalent) "
            "folder inside it."
        )
    return dest


def _sync_client_running(parts: tuple[str, ...]) -> bool:
    """``True`` when a plausible sync-client process is running (``True`` if we cannot tell)."""
    provider = ""
    if "CloudStorage" in parts:
        index = parts.index("CloudStorage")
        if index + 1 < len(parts):
            provider = parts[index + 1]
    if not provider:
        return True
    prefix = provider.split("-")[0].lower()
    pattern = _PROVIDER_PATTERNS.get(prefix, provider.split("-")[0])
    if shutil.which("pgrep") is None:
        return True  # No way to tell: never cry wolf on a platform without pgrep.
    try:
        done = subprocess.run(["pgrep", "-f", pattern], capture_output=True, check=False, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return True
    return done.returncode == 0


def cloud_destination_warning(dest: Path) -> str | None:
    """A warning line when ``dest`` is a CloudStorage domain with no client to sync it.

    ``~/Library/CloudStorage/<provider>`` is a FileProvider domain: without the provider app
    running, files are written to the local disk and simply never leave it. The backup is still
    a valid local copy, so this warns instead of failing — but silence would look like a
    successful off-site backup.
    """
    parts = dest.resolve().parts if dest.exists() else dest.parts
    if "CloudStorage" not in parts:
        return None
    if _sync_client_running(parts):
        return None
    return (
        f"{dest} is under ~/Library/CloudStorage but no sync client looks to be running: "
        "tonight's files stay on this Mac until it starts."
    )


# --------------------------------------------------------------------------- #
# Sidecars & verification
# --------------------------------------------------------------------------- #
def archive_name(day: date) -> str:
    """``ebay-lister-2027-01-01.sqlite3.gz``."""
    return f"{ARCHIVE_PREFIX}{day.strftime(ARCHIVE_DATE_FORMAT)}{backup_service.ARCHIVE_SUFFIX}"


def db_archive_date(name: str) -> date | None:
    """The date inside an archive name, or ``None`` for any file this script did not name."""
    if not (name.startswith(ARCHIVE_PREFIX) and name.endswith(backup_service.ARCHIVE_SUFFIX)):
        return None
    stem = name[len(ARCHIVE_PREFIX) : -len(backup_service.ARCHIVE_SUFFIX)]
    try:
        return date.fromisoformat(stem)
    except ValueError:
        return None


def sidecar_path(archive: Path) -> Path:
    """``…sqlite3.gz.sha256`` — the digest file written next to an archive."""
    return archive.with_name(archive.name + SIDECAR_SUFFIX)


def write_sidecar(archive: Path, digest: str) -> Path:
    """Write ``"<hex>  <filename>"`` (``sha256sum -c`` format) atomically."""
    sidecar = sidecar_path(archive)
    partial = sidecar.with_name(sidecar.name + PARTIAL_SUFFIX)
    partial.write_text(f"{digest}  {archive.name}\n", encoding="utf-8")
    os.replace(partial, sidecar)
    return sidecar


def read_sidecar(archive: Path) -> str | None:
    """The digest recorded beside ``archive``, or ``None`` when there is no readable sidecar."""
    sidecar = sidecar_path(archive)
    if not sidecar.is_file():
        return None
    try:
        fields = sidecar.read_text(encoding="utf-8").split()
    except OSError:
        return None
    return fields[0].strip().lower() if fields else None


def verify_archive(archive: Path) -> ArchiveCheck:
    """Re-hash ``archive`` and compare it with its sidecar (a missing sidecar is not a failure)."""
    digest = backup_service.sha256_file(archive)
    expected = read_sidecar(archive)
    return ArchiveCheck(
        archive=archive,
        ok=expected is None or expected == digest,
        digest=digest,
        expected=expected,
    )


def latest_db_archive(dest_dir: Path) -> Path | None:
    """The newest dated archive in ``dest_dir`` (by the date in its name)."""
    if not dest_dir.is_dir():
        return None
    candidates: list[tuple[date, str, Path]] = []
    for entry in dest_dir.iterdir():
        if not entry.is_file():
            continue
        parsed = db_archive_date(entry.name)
        if parsed is not None:
            candidates.append((parsed, entry.name, entry))
    if not candidates:
        return None
    return max(candidates)[2]


# --------------------------------------------------------------------------- #
# DB archive
# --------------------------------------------------------------------------- #
def create_db_archive(
    source_db: Path,
    dest_dir: Path,
    *,
    when: date | None = None,
    force: bool = False,
    verify_write: bool = True,
    dry_run: bool = False,
) -> DbArchiveReport:
    """Snapshot ``source_db`` into ``dest_dir/ebay-lister-<date>.sqlite3.gz`` (+ ``.sha256``).

    Idempotent per day: an existing archive whose sidecar still matches is left alone (that is
    what makes ``make backup`` safe to run twice), anything else is rebuilt. With
    ``verify_write`` the file is re-read from the destination and its digest compared — the only
    way to notice a sync client or a mount that truncated the write. ``dry_run`` still runs the
    whole snapshot pipeline in a temp dir (so a broken database is reported now, not tonight)
    but writes nothing to the destination.
    """
    if not source_db.is_file():
        raise BackupScriptError(f"The SQLite database {source_db} does not exist.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    archive = dest_dir / archive_name(when or utcnow().date())

    if archive.is_file() and not force:
        check = verify_archive(archive)
        if check.ok:
            return DbArchiveReport(
                archive=archive,
                sha256=check.digest,
                size_bytes=0,
                compressed_bytes=archive.stat().st_size,
                table_count=0,
                skipped=True,
                verified=check.expected is not None,
            )

    workdir = Path(tempfile.mkdtemp(prefix="ebay-lister-local-backup-"))
    try:
        snapshot = workdir / "snapshot.sqlite3"
        staged = workdir / f"archive{backup_service.ARCHIVE_SUFFIX}"
        backup_service.create_snapshot(source_db, snapshot)
        backup_service.integrity_check(snapshot)
        table_count = backup_service.count_tables(snapshot)
        size_bytes = snapshot.stat().st_size
        backup_service.gzip_snapshot(snapshot, staged)
        compressed_bytes = staged.stat().st_size
        digest = backup_service.sha256_file(staged)
        if dry_run:
            return DbArchiveReport(
                archive=archive,
                sha256=digest,
                size_bytes=size_bytes,
                compressed_bytes=compressed_bytes,
                table_count=table_count,
                skipped=True,
                verified=False,
            )
        partial = archive.with_name(archive.name + PARTIAL_SUFFIX)
        shutil.copyfile(staged, partial)
        os.replace(partial, archive)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)

    write_sidecar(archive, digest)
    verified = False
    if verify_write:
        actual = backup_service.sha256_file(archive)
        if actual != digest:
            raise BackupScriptError(
                f"The copy at {archive} does not match what was written (expected {digest}, "
                f"found {actual}). The destination may be a stale or read-only mount."
            )
        verified = True
    return DbArchiveReport(
        archive=archive,
        sha256=digest,
        size_bytes=size_bytes,
        compressed_bytes=compressed_bytes,
        table_count=table_count,
        skipped=False,
        verified=verified,
    )


def prune_db_archives(
    dest_dir: Path,
    *,
    daily: int = DAILY_KEEP,
    weekly: int = WEEKLY_KEEP,
    keep: frozenset[str] | set[str] | tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Delete archives beyond the daily/weekly window; never the newest or ``keep``.

    Retention is **age-based** (like ``backup_service.prune_old_archives``): the newest archive
    is always kept, so a long outage can never empty the folder. Only files this script names —
    ``ebay-lister-<date>.sqlite3.gz`` — are candidates, so a hand-copied archive in the same
    folder is never pruned. Returns the deleted file names.
    """
    if not dest_dir.is_dir():
        return ()
    dated: list[tuple[date, Path]] = []
    for entry in sorted(dest_dir.iterdir()):
        if not entry.is_file():
            continue
        parsed = db_archive_date(entry.name)
        if parsed is not None:
            dated.append((parsed, entry))
    if len(dated) <= 1:
        return ()
    dated.sort(key=lambda item: (item[0], item[1].name), reverse=True)

    protected = {entry.name for _, entry in dated[: max(0, daily)]}
    protected |= set(keep)
    protected.add(dated[0][1].name)  # the newest archive is never deleted

    # One keeper per ISO week (the newest in that week) for the last ``weekly`` weeks on file.
    seen_weeks: list[tuple[int, int]] = []
    for parsed, entry in dated:
        calendar = parsed.isocalendar()
        week = (calendar[0], calendar[1])
        if week in seen_weeks:
            continue
        seen_weeks.append(week)
        if len(seen_weeks) <= max(0, weekly):
            protected.add(entry.name)

    removed: list[str] = []
    for _, entry in dated:
        if entry.name in protected:
            continue
        entry.unlink(missing_ok=True)
        sidecar_path(entry).unlink(missing_ok=True)
        removed.append(entry.name)
    return tuple(removed)


# --------------------------------------------------------------------------- #
# Photo mirror
# --------------------------------------------------------------------------- #
def _mirror_files(root: Path) -> list[Path]:
    """Every file worth mirroring under ``root`` (no ``.DS_Store``, resource forks or partials)."""
    if not root.is_dir():
        return []
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        name = path.name
        if name == ".DS_Store" or name.startswith("._") or name.endswith(PARTIAL_SUFFIX):
            continue
        files.append(path)
    return files


def _same_file(source: Path, target: Path, tolerance: int) -> bool:
    """Size match plus mtime within ``tolerance`` seconds (FileProvider truncates sub-seconds)."""
    source_stat = source.stat()
    target_stat = target.stat()
    if source_stat.st_size != target_stat.st_size:
        return False
    return abs(int(source_stat.st_mtime) - int(target_stat.st_mtime)) <= tolerance


def sync_photos(
    source_dir: Path,
    dest_dir: Path,
    *,
    delete_remote: bool = False,
    verify_hash: bool = False,
    dry_run: bool = False,
    tolerance: int = MTIME_TOLERANCE_SECONDS,
) -> PhotoSyncReport:
    """Incrementally mirror ``source_dir`` into ``dest_dir``; returns what it did.

    Copy-only by default: a photo that no longer exists locally stays in the mirror until
    ``delete_remote`` is passed, because the mirror may be the only surviving copy. Copies land
    on a ``.part`` name and are renamed into place, so a sync client never uploads a half file.
    ``verify_hash`` re-hashes same-size files whose mtime drifted and, when the bytes match,
    stamps the source mtime onto the mirror so the next run is a no-op again.
    """
    copied = skipped = removed = bytes_copied = 0
    wanted: set[Path] = set()
    for source in _mirror_files(source_dir):
        relative = source.relative_to(source_dir)
        wanted.add(relative)
        target = dest_dir / relative
        if target.is_file() and _same_file(source, target, tolerance):
            skipped += 1
            continue
        if verify_hash and target.is_file() and target.stat().st_size == source.stat().st_size:
            if backup_service.sha256_file(source) == backup_service.sha256_file(target):
                if not dry_run:
                    os.utime(target, (target.stat().st_atime, source.stat().st_mtime))
                skipped += 1
                continue
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            partial = target.with_name(target.name + PARTIAL_SUFFIX)
            shutil.copy2(source, partial)
            os.replace(partial, target)
        copied += 1
        bytes_copied += source.stat().st_size

    if delete_remote:
        for remote in _mirror_files(dest_dir):
            if remote.relative_to(dest_dir) in wanted:
                continue
            if not dry_run:
                remote.unlink(missing_ok=True)
            removed += 1

    return PhotoSyncReport(
        copied=copied,
        skipped=skipped,
        removed=removed,
        bytes_copied=bytes_copied,
    )


# --------------------------------------------------------------------------- #
# Restore
# --------------------------------------------------------------------------- #
def gunzip_archive(archive: Path, target: Path) -> int:
    """Decompress ``archive`` into ``target`` and return the uncompressed byte count.

    Deliberately duplicated from ``scripts/restore_db_from_r2.py``: that module imports the R2
    storage stack, and a restore must not depend on the thing it is recovering from.
    """
    written = 0
    try:
        with gzip.open(archive, "rb") as source, target.open("wb") as sink:
            while True:
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                sink.write(chunk)
                written += len(chunk)
    except (OSError, EOFError, zlib.error) as exc:
        raise BackupScriptError(f"{archive.name} is not a readable gzip file: {exc}") from exc
    return written


def remove_sidecars(db_path: Path) -> tuple[str, ...]:
    """Delete ``-wal``/``-shm``/``-journal`` files left beside a database that was replaced."""
    removed: list[str] = []
    for suffix in SIDECAR_FILE_SUFFIXES:
        sidecar = Path(f"{db_path}{suffix}")
        if sidecar.exists():
            sidecar.unlink(missing_ok=True)
            removed.append(sidecar.name)
    return tuple(removed)


def restore_db_archive(archive: Path, out: Path, *, force: bool = False) -> LocalRestoreReport:
    """Put ``archive`` back at ``out`` after checking its sidecar, its gzip and its integrity.

    The live database must not be replaced underneath a running backend: stop it first. The
    decompressed copy is verified *before* anything is moved into place, so a bad archive
    leaves the existing database exactly as it was.
    """
    if not archive.is_file():
        raise BackupScriptError(f"The archive {archive} does not exist.")
    if out.exists() and not force:
        raise BackupScriptError(f"{out} already exists; pass --force to overwrite it.")
    check = verify_archive(archive)
    if not check.ok:
        raise BackupScriptError(
            f"SHA-256 mismatch for {archive.name}: the sidecar says {check.expected}, the file "
            f"is {check.digest}. Refusing to restore a corrupt archive."
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    handle, temp_name = tempfile.mkstemp(prefix=".restore-", suffix=".sqlite3", dir=out.parent)
    os.close(handle)
    temp_db = Path(temp_name)
    try:
        size_bytes = gunzip_archive(archive, temp_db)
        try:
            backup_service.integrity_check(temp_db)
        except backup_service.BackupError as exc:
            raise BackupScriptError(str(exc)) from exc
        table_count = backup_service.count_tables(temp_db)
        out.unlink(missing_ok=True)
        shutil.move(str(temp_db), str(out))
        removed = remove_sidecars(out)
    finally:
        temp_db.unlink(missing_ok=True)
    return LocalRestoreReport(
        archive=archive,
        out=out,
        size_bytes=size_bytes,
        table_count=table_count,
        sha256_verified=check.expected is not None,
        removed_sidecars=removed,
    )


# --------------------------------------------------------------------------- #
# Sources
# --------------------------------------------------------------------------- #
def resolve_source_db(settings: Settings) -> Path:
    """The file behind ``DATABASE_URL`` (the same path the API writes)."""
    path = sqlite_path(settings.database_url)
    if path is None:
        raise BackupScriptError(
            f"DATABASE_URL is not a file-backed SQLite URL: {settings.database_url!r}"
        )
    return path


def resolve_processed_dir(settings: Settings) -> Path:
    """``data/processed`` as the API resolves it, without the cached ``get_data_paths()``."""
    if settings.processed_dir is not None:
        return Path(settings.processed_dir).expanduser()
    return Path(settings.data_dir).expanduser() / "processed"


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _human_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


def _describe_db(report: DbArchiveReport, *, dry_run: bool) -> str:
    name = report.archive.name
    if dry_run:
        return (
            f"database: would write {name} ({_human_bytes(report.size_bytes)} → "
            f"{_human_bytes(report.compressed_bytes)}, {report.table_count} tables, "
            f"sha256 {report.sha256[:12]}…)"
        )
    if report.skipped:
        state = "already present and verified" if report.verified else "already present"
        return f"database: skipped {name} ({state}, {_human_bytes(report.compressed_bytes)})"
    state = "re-read verified" if report.verified else "not re-read"
    return (
        f"database: wrote {name} ({_human_bytes(report.size_bytes)} → "
        f"{_human_bytes(report.compressed_bytes)}, {report.table_count} tables, "
        f"sha256 {report.sha256[:12]}…, {state})"
    )


def build_parser() -> argparse.ArgumentParser:
    """Arguments for one backup run, a verification pass, or a restore."""
    parser = argparse.ArgumentParser(
        prog="backup_all.py",
        description=(
            "WAL-safe SQLite snapshot + incremental mirror of data/processed into a backup "
            "folder (Google Drive, iCloud, an external drive)."
        ),
    )
    parser.add_argument(
        "--dest",
        metavar="PATH",
        help=f"backup folder; defaults to ${DEST_ENV} (required if the variable is unset)",
    )
    parser.add_argument(
        "--daily",
        type=int,
        default=None,
        metavar="N",
        help=f"daily DB archives to keep (default ${DAILY_ENV} or {DAILY_KEEP})",
    )
    parser.add_argument(
        "--weekly",
        type=int,
        default=None,
        metavar="N",
        help=f"weekly DB keepers to keep (default ${WEEKLY_ENV} or {WEEKLY_KEEP})",
    )
    parser.add_argument("--skip-db", action="store_true", help="do not archive the database")
    parser.add_argument("--skip-photos", action="store_true", help="do not mirror the photos")
    parser.add_argument(
        "--delete-remote",
        action="store_true",
        help="also delete mirrored photos that no longer exist locally (off by default)",
    )
    parser.add_argument(
        "--verify-photos",
        action="store_true",
        help="re-hash same-size photos whose timestamp drifted instead of re-copying them",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="rebuild today's archive / allow --restore-db to overwrite the database",
    )
    parser.add_argument(
        "--verify",
        action="store_true",
        help="verify the newest DB archive (sidecar, gzip, integrity_check) and exit",
    )
    parser.add_argument(
        "--restore-db",
        action="store_true",
        help="restore the newest DB archive; stop the backend first",
    )
    parser.add_argument(
        "--out",
        metavar="PATH",
        help="--restore-db target (defaults to the DATABASE_URL file)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="report what would be copied without writing to the destination",
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="treat the 'CloudStorage folder with no running sync client' warning as fatal",
    )
    return parser


def verify_latest(dest: Path) -> int:
    """Check the newest archive in ``dest/db``: sidecar, gzip readability and integrity."""
    archive = latest_db_archive(dest / DB_DIR_NAME)
    if archive is None:
        print(f"error: no database archive under {dest / DB_DIR_NAME}", file=sys.stderr)
        return 1
    check = verify_archive(archive)
    if not check.ok:
        print(
            f"error: {archive.name} does not match its sidecar (sidecar says {check.expected}, "
            f"the file is {check.digest})",
            file=sys.stderr,
        )
        return 1
    workdir = Path(tempfile.mkdtemp(prefix="ebay-lister-verify-"))
    try:
        temp_db = workdir / "verify.sqlite3"
        try:
            size_bytes = gunzip_archive(archive, temp_db)
            backup_service.integrity_check(temp_db)
        except (BackupScriptError, backup_service.BackupError) as exc:
            print(f"error: {archive.name} failed verification — {exc}", file=sys.stderr)
            return 1
        tables = backup_service.count_tables(temp_db)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    digest_note = "sidecar matched" if check.expected else "no sidecar to compare"
    print(
        f"database: {archive.name} ok ({_human_bytes(size_bytes)} decompressed, {tables} tables, "
        f"{digest_note}, integrity_check passed)"
    )
    return 0


def restore_latest(args: argparse.Namespace, dest: Path, settings: Settings) -> int:
    """``--restore-db``: put the newest archive back where ``DATABASE_URL`` points."""
    archive = latest_db_archive(dest / DB_DIR_NAME)
    if archive is None:
        print(f"error: no database archive under {dest / DB_DIR_NAME}", file=sys.stderr)
        return 1
    if args.out:
        out = Path(args.out).expanduser()
    else:
        source_db = sqlite_path(settings.database_url)
        if source_db is None:
            print("error: pass --out (DATABASE_URL is not a file path)", file=sys.stderr)
            return 2
        out = source_db
    print(f"Restore target: {out}")
    print(
        "Stop the backend before restoring: SQLite must not have this database open while it "
        "is replaced."
    )
    try:
        report = restore_db_archive(archive, out, force=args.force)
    except BackupScriptError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    digest_note = "sidecar verified" if report.sha256_verified else "no sidecar to compare"
    print(
        f"database: restored {report.archive.name} → {report.out} "
        f"({_human_bytes(report.size_bytes)}, {report.table_count} tables, {digest_note})"
    )
    if report.removed_sidecars:
        print(f"database: removed stale sidecars {', '.join(report.removed_sidecars)}")
    print("Start the backend again and confirm the dashboard loads.")
    return 0


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """One run of the backup script; returns the process exit code."""
    args = build_parser().parse_args(argv)
    env = os.environ if environ is None else environ
    resolved = settings or get_settings()

    try:
        dest = ensure_dest_writable(resolve_dest(args.dest, environ=env))
        daily = resolve_int(args.daily, DAILY_ENV, environ=env, default=DAILY_KEEP)
        weekly = resolve_int(args.weekly, WEEKLY_ENV, environ=env, default=WEEKLY_KEEP)
    except BackupScriptError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.restore_db:
        return restore_latest(args, dest, resolved)
    if args.verify:
        return verify_latest(dest)

    print(f"Backup destination: {dest}")
    warning = cloud_destination_warning(dest)
    if warning:
        print(f"WARNING: {warning}")
        if args.strict:
            print("error: --strict turns that warning into a failure", file=sys.stderr)
            return 2

    failures: list[str] = []
    if not args.skip_db:
        try:
            source_db = resolve_source_db(resolved)
            report = create_db_archive(
                source_db,
                dest / DB_DIR_NAME,
                force=args.force,
                dry_run=args.dry_run,
            )
        except (BackupScriptError, backup_service.BackupError) as exc:
            print(f"database: FAILED — {exc}")
            failures.append("database")
        else:
            print(_describe_db(report, dry_run=args.dry_run))
            if not args.dry_run:
                pruned = prune_db_archives(
                    dest / DB_DIR_NAME,
                    daily=daily,
                    weekly=weekly,
                    keep=(report.archive.name,),
                )
                print(
                    f"database: retention {daily} daily + {weekly} weekly, "
                    f"pruned {len(pruned)} archive(s)"
                    + (f": {', '.join(pruned)}" if pruned else "")
                )

    if not args.skip_photos:
        source_dir = resolve_processed_dir(resolved)
        if not source_dir.is_dir():
            print(f"photos: FAILED — {source_dir} does not exist")
            failures.append("photos")
        else:
            try:
                photos = sync_photos(
                    source_dir,
                    dest / PHOTO_DIR_NAME,
                    delete_remote=args.delete_remote,
                    verify_hash=args.verify_photos,
                    dry_run=args.dry_run,
                )
            except OSError as exc:
                print(f"photos: FAILED — {exc}")
                failures.append("photos")
            else:
                verb = "would copy" if args.dry_run else "copied"
                print(
                    f"photos: {verb} {photos.copied} file(s) "
                    f"({_human_bytes(photos.bytes_copied)}), unchanged {photos.skipped}, "
                    f"removed {photos.removed}"
                )

    if failures:
        print(f"Backup FAILED: {', '.join(failures)}", file=sys.stderr)
        return 1
    print("Backup complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
