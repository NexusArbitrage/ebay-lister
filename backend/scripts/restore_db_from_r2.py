"""Restore a SQLite backup from the private R2 bucket.

    python scripts/restore_db_from_r2.py --list
    python scripts/restore_db_from_r2.py --download latest --out data/db/app.db
    python scripts/restore_db_from_r2.py --download db/ebay-lister-20261219-031500.sqlite3.gz \\
        --out data/db/app.db --force

**Stop the backend first.** SQLite does not know a file was replaced underneath it, and a
stale ``-wal`` / ``-shm`` sidecar next to the restored database would replay old pages — so
the script removes those after the swap and tells you to restart the API.

What it checks before touching ``--out``:

1. the archive's **SHA-256** against the object's ``sha256`` metadata (when present — every
   archive written by :mod:`app.services.backup_service` carries it);
2. the gunzipped snapshot passes ``PRAGMA integrity_check``.

Work happens in temp files inside ``--out``'s own directory, so ``--out`` may be on a
different mount than the current directory or temp dir (``shutil.move`` finishes the swap),
and a failed restore never leaves a half-written database at ``--out``.
"""

from __future__ import annotations

import argparse
import gzip
import os
import shutil
import sys
import tempfile
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.core.config import Settings, get_settings  # noqa: E402
from app.core.exceptions import ExternalServiceError  # noqa: E402
from app.services import backup_service  # noqa: E402
from app.services.storage.r2_backup import (  # noqa: E402
    BackupObject,
    BackupStore,
    get_backup_store,
)

#: Sidecar files SQLite may leave next to a live database; dropped after a restore.
SIDECAR_SUFFIXES = ("-wal", "-shm", "-journal")


class RestoreError(RuntimeError):
    """A restore could not be completed; ``--out`` was left untouched."""


@dataclass(frozen=True, slots=True)
class RestoreReport:
    """What :func:`restore_archive` did, for printing and for tests."""

    key: str
    out: Path
    compressed_bytes: int
    size_bytes: int
    table_count: int
    sha256_verified: bool
    removed_sidecars: tuple[str, ...] = ()


def _naive_utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.min
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def select_latest(objects: Sequence[BackupObject]) -> BackupObject | None:
    """The newest archive: by ``LastModified`` first, then by key (the key embeds the time)."""
    if not objects:
        return None
    return max(objects, key=lambda entry: (_naive_utc(entry.last_modified), entry.key))


def verify_sha256(archive: Path, metadata: Mapping[str, str]) -> bool:
    """Check ``archive`` against the object's ``sha256`` metadata when it is present.

    Returns ``True`` when a digest was present and matched, ``False`` when the object carried
    no ``sha256`` metadata (older uploads, manual copies), and raises :class:`RestoreError`
    on a mismatch — a corrupted download must never be restored.
    """
    expected = (metadata.get("sha256") or "").strip().lower()
    if not expected:
        return False
    actual = backup_service.sha256_file(archive)
    if actual != expected:
        raise RestoreError(
            f"SHA-256 mismatch for {archive.name}: metadata says {expected}, download is {actual}."
        )
    return True


def gunzip_archive(archive: Path, target: Path) -> int:
    """Decompress ``archive`` into ``target`` and return the uncompressed byte count."""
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
        raise RestoreError(f"The archive is not a readable gzip file: {exc}") from exc
    return written


def remove_sidecars(out: Path) -> tuple[str, ...]:
    """Delete stale ``-wal`` / ``-shm`` / ``-journal`` files next to a restored database."""
    removed: list[str] = []
    for suffix in SIDECAR_SUFFIXES:
        candidate = Path(f"{out}{suffix}")
        if candidate.exists():
            candidate.unlink(missing_ok=True)
            removed.append(candidate.name)
    return tuple(removed)


def restore_archive(
    store: BackupStore,
    *,
    key: str,
    out: Path,
    force: bool = False,
) -> RestoreReport:
    """Download ``key``, verify it, and atomically replace ``out`` with the snapshot."""
    target = out.expanduser()
    if target.exists() and not force:
        raise RestoreError(f"{target} already exists; pass --force to overwrite it.")
    target.parent.mkdir(parents=True, exist_ok=True)
    archive_fd, archive_name = tempfile.mkstemp(
        prefix=".restore-", suffix=".sqlite3.gz", dir=target.parent
    )
    os.close(archive_fd)
    db_fd, db_name = tempfile.mkstemp(prefix=".restore-", suffix=".sqlite3", dir=target.parent)
    os.close(db_fd)
    tmp_archive = Path(archive_name)
    tmp_db = Path(db_name)
    try:
        download = store.download_archive(key, tmp_archive)
        sha_verified = verify_sha256(tmp_archive, download.metadata)
        size_bytes = gunzip_archive(tmp_archive, tmp_db)
        try:
            backup_service.integrity_check(tmp_db)
        except backup_service.BackupError as exc:
            raise RestoreError(str(exc)) from exc
        table_count = backup_service.count_tables(tmp_db)
        compressed_bytes = tmp_archive.stat().st_size
        # Everything checked out: swap the verified file into place. The temp file lives in
        # ``target.parent``, so this rename stays on one filesystem and is atomic there.
        if target.exists():
            target.unlink()
        shutil.move(str(tmp_db), str(target))
        removed = remove_sidecars(target)
        return RestoreReport(
            key=key,
            out=target,
            compressed_bytes=compressed_bytes,
            size_bytes=size_bytes,
            table_count=table_count,
            sha256_verified=sha_verified,
            removed_sidecars=removed,
        )
    finally:
        tmp_archive.unlink(missing_ok=True)
        tmp_db.unlink(missing_ok=True)


def _print_listing(objects: Sequence[BackupObject], *, bucket: str, prefix: str) -> None:
    if not objects:
        print(f"No backups under {bucket}/{prefix}")
        return
    ordered = sorted(
        objects, key=lambda entry: (_naive_utc(entry.last_modified), entry.key), reverse=True
    )
    for entry in ordered:
        modified = _naive_utc(entry.last_modified)
        stamp = "unknown" if modified == datetime.min else modified.strftime("%Y-%m-%d %H:%M:%SZ")
        print(f"{stamp}  {entry.size:>12}  {entry.key}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="List or restore a gzipped SQLite backup from the private R2 bucket."
    )
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--list", action="store_true", help="list the archives in the bucket")
    action.add_argument(
        "--download", metavar="latest|KEY", help="archive key to restore, or 'latest'"
    )
    parser.add_argument(
        "--out",
        type=Path,
        help="where to write the restored database (required with --download)",
    )
    parser.add_argument(
        "--force", action="store_true", help="overwrite --out when it already exists"
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    store: BackupStore | None = None,
    settings: Settings | None = None,
) -> int:
    """CLI entry point; returns the process exit code (0 ok, 1 failed, 2 not configured)."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.list and args.out is None:
        parser.error("--download needs --out")

    resolved = settings or get_settings()
    active_store = store if store is not None else get_backup_store(resolved)
    if active_store is None:
        print(
            "error: R2 backups are not configured: set R2_ACCOUNT_ID, R2_BACKUP_BUCKET, "
            "R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY.",
            file=sys.stderr,
        )
        return 2

    try:
        if args.list:
            objects = active_store.list_archives(resolved.r2_backup_prefix)
            _print_listing(
                objects, bucket=active_store.bucket, prefix=resolved.r2_backup_prefix
            )
            return 0
        key = str(args.download)
        if key.strip().lower() == "latest":
            latest = select_latest(active_store.list_archives(resolved.r2_backup_prefix))
            if latest is None:
                print(
                    f"error: no backups under {active_store.bucket}/{resolved.r2_backup_prefix}",
                    file=sys.stderr,
                )
                return 1
            key = latest.key
        report = restore_archive(active_store, key=key, out=Path(args.out), force=bool(args.force))
    except (RestoreError, ExternalServiceError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"Restored {report.key} -> {report.out}")
    print(
        f"  snapshot: {report.size_bytes} bytes ({report.table_count} tables), "
        f"archive: {report.compressed_bytes} bytes"
    )
    print(
        "  sha256: "
        + (
            "verified against the object's metadata"
            if report.sha256_verified
            else "no metadata digest found (not verified)"
        )
    )
    if report.removed_sidecars:
        print(f"  removed stale sidecars: {', '.join(report.removed_sidecars)}")
    print("Restart the backend now (it must have been stopped before restoring).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
