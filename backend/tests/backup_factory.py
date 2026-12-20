"""An in-memory private backup bucket for the backup tests.

Implements the same :class:`~app.services.storage.r2_backup.BackupStore` protocol as
``R2BackupStore`` without a single network call, and records what was uploaded/deleted so
the tests can assert on the archives rather than trusting the code under test.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.core.exceptions import ExternalServiceError
from app.services.storage.r2_backup import BackupDownload, BackupObject

DEFAULT_BACKUP_BUCKET = "ebay-lister-backups"


class FakeBackupStore:
    """In-memory ``BackupStore`` with an ageing knob for retention tests."""

    name = "fake_r2"

    def __init__(
        self,
        bucket: str = DEFAULT_BACKUP_BUCKET,
        *,
        now: datetime | None = None,
    ) -> None:
        self.bucket = bucket
        self._now = (now or datetime.now(UTC)).astimezone(UTC)
        self._objects: dict[str, dict[str, Any]] = {}
        #: Every key written, in order.
        self.uploaded: list[str] = []
        #: Every key removed, in order.
        self.deleted: list[str] = []
        #: Set to make the next/following upload fail with this error.
        self.fail_upload: Exception | None = None
        #: Set to make ``list_archives`` fail with this error (retention must tolerate it).
        self.fail_list: Exception | None = None

    # -- inspection ------------------------------------------------------ #
    @property
    def keys(self) -> list[str]:
        return sorted(self._objects)

    def read_bytes(self, key: str) -> bytes:
        return self._objects[key]["body"]

    def metadata(self, key: str) -> dict[str, str]:
        return dict(self._objects[key]["metadata"])

    def age(self, key: str, *, days: float) -> None:
        """Pretend ``key`` was uploaded ``days`` ago (so retention sees an old archive)."""
        self._objects[key]["last_modified"] -= timedelta(days=days)

    def seed(
        self,
        key: str,
        body: bytes,
        *,
        metadata: dict[str, str] | None = None,
        last_modified: datetime | None = None,
    ) -> None:
        """Insert a pre-built object (for restore/retention tests without a backup run)."""
        self._objects[key] = {
            "body": body,
            "metadata": {str(k).lower(): str(v) for k, v in (metadata or {}).items()},
            "last_modified": last_modified or self._now,
        }

    # -- BackupStore ----------------------------------------------------- #
    def upload_archive(
        self,
        local_path: Path,
        key: str,
        *,
        metadata: dict[str, str],
        content_type: str = "application/gzip",
    ) -> None:
        if self.fail_upload is not None:
            raise self.fail_upload
        body = Path(local_path).read_bytes()
        self._objects[key] = {
            "body": body,
            "metadata": {str(k).lower(): str(v) for k, v in metadata.items()},
            "last_modified": self._now,
        }
        self.uploaded.append(key)

    def list_archives(self, prefix: str) -> list[BackupObject]:
        if self.fail_list is not None:
            raise self.fail_list
        return [
            BackupObject(
                key=key,
                size=len(entry["body"]),
                last_modified=entry["last_modified"],
            )
            for key, entry in sorted(self._objects.items())
            if key.startswith(prefix)
        ]

    def delete_archive(self, key: str) -> None:
        self._objects.pop(key, None)
        self.deleted.append(key)

    def download_archive(self, key: str, destination: Path) -> BackupDownload:
        entry = self._objects.get(key)
        if entry is None:
            raise ExternalServiceError(
                f"Backup {key!r} does not exist in bucket {self.bucket!r}.",
                code="BACKUP_NOT_FOUND",
                status_code=404,
            )
        destination.write_bytes(entry["body"])
        return BackupDownload(
            path=destination,
            size=len(entry["body"]),
            metadata=dict(entry["metadata"]),
        )


def make_backup_store(*, bucket: str = DEFAULT_BACKUP_BUCKET) -> FakeBackupStore:
    """A fresh fake backup bucket (per test, so ``uploaded``/``deleted`` start empty)."""
    return FakeBackupStore(bucket)


__all__ = ["DEFAULT_BACKUP_BUCKET", "FakeBackupStore", "make_backup_store"]
