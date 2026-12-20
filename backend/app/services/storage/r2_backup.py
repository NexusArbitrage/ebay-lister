"""Private R2 bucket client for database backups.

Deliberately **not** an :class:`~app.services.storage.base.ObjectStorage`: the image protocol
returns public CDN URLs, and a database snapshot must never have one. Backups live in a
separate private bucket (``R2_BACKUP_BUCKET``) addressed with the same R2 account and API
token the image host uses.

The narrow :class:`BackupStore` protocol is what the backup service and the restore CLI talk
to, so tests inject an in-memory store and the suite makes zero network calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from app.core.config import Settings, get_settings
from app.core.exceptions import ExternalServiceError
from app.core.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover - typing only, boto3 is imported lazily
    from mypy_boto3_s3.client import S3Client

logger = get_logger("storage.r2_backup")

#: boto3 error codes that simply mean "there is no such object".
_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound", "NoSuchBucket"})


@dataclass(frozen=True, slots=True)
class BackupObject:
    """One archive in the backup bucket, as ``list_objects_v2`` reports it."""

    key: str
    size: int = 0
    last_modified: datetime | None = None


@dataclass(frozen=True, slots=True)
class BackupDownload:
    """A downloaded archive plus the metadata stored alongside the object."""

    path: Path
    size: int = 0
    metadata: dict[str, str] = field(default_factory=dict)


@runtime_checkable
class BackupStore(Protocol):
    """The handful of bucket operations the backup service and restore CLI need."""

    name: str

    @property
    def bucket(self) -> str:  # pragma: no cover - protocol declaration
        ...

    def upload_archive(
        self,
        local_path: Path,
        key: str,
        *,
        metadata: dict[str, str],
        content_type: str = "application/gzip",
    ) -> None:
        """PUT one archive with its metadata (``sha256``, ``tables``, …)."""
        ...  # pragma: no cover - protocol declaration

    def list_archives(self, prefix: str) -> list[BackupObject]:
        """Every archive under ``prefix`` (empty list when the bucket is empty)."""
        ...  # pragma: no cover - protocol declaration

    def delete_archive(self, key: str) -> None:
        """Remove one archive (deleting a missing key is a success, as S3 defines it)."""
        ...  # pragma: no cover - protocol declaration

    def download_archive(self, key: str, destination: Path) -> BackupDownload:
        """Stream one archive to ``destination`` and return its metadata."""
        ...  # pragma: no cover - protocol declaration


class R2BackupStore:
    """``BackupStore`` backed by R2's S3 API via ``boto3`` (client built lazily)."""

    name = "r2"

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        if not self._settings.r2_backup_configured:
            raise ExternalServiceError(
                "R2 backups are not configured: set R2_ACCOUNT_ID, R2_BACKUP_BUCKET, "
                "R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY.",
                code="BACKUP_NOT_CONFIGURED",
                status_code=422,
            )
        self._client: S3Client | None = None

    @property
    def bucket(self) -> str:
        return self._settings.r2_backup_bucket

    def _client_or_raise(self) -> S3Client:
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self._settings.r2_backup_endpoint,
                aws_access_key_id=self._settings.r2_access_key_id,
                aws_secret_access_key=self._settings.r2_secret_access_key,
                region_name=self._settings.r2_region,
                config=Config(
                    signature_version="s3v4",
                    retries={"max_attempts": 3, "mode": "standard"},
                    connect_timeout=10,
                    read_timeout=self._settings.ebay_request_timeout_seconds,
                ),
            )
        return self._client

    # -- BackupStore ------------------------------------------------------ #
    def upload_archive(
        self,
        local_path: Path,
        key: str,
        *,
        metadata: dict[str, str],
        content_type: str = "application/gzip",
    ) -> None:
        """PUT one archive with its metadata; the bucket is private (no public URL)."""
        client = self._client_or_raise()
        try:
            with local_path.open("rb") as handle:
                client.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=handle,
                    ContentType=content_type,
                    Metadata={str(name): str(value) for name, value in metadata.items()},
                )
        except Exception as exc:  # noqa: BLE001 - every boto3 failure becomes one error
            logger.warning("R2 backup upload of %s failed: %s", key, exc)
            raise ExternalServiceError(
                f"R2 backup upload of {key!r} failed: {exc}",
                code="BACKUP_UPLOAD_FAILED",
            ) from exc
        logger.info("Uploaded backup %s to R2 bucket %s", key, self.bucket)

    def list_archives(self, prefix: str) -> list[BackupObject]:
        """Every object under ``prefix`` (paged), in the bucket's key order."""
        from botocore.exceptions import BotoCoreError, ClientError

        client = self._client_or_raise()
        objects: list[BackupObject] = []
        token: str | None = None
        try:
            while True:
                params: dict[str, object] = {"Bucket": self.bucket, "Prefix": prefix}
                if token:
                    params["ContinuationToken"] = token
                response = client.list_objects_v2(**params)  # type: ignore[arg-type]
                for row in response.get("Contents", []) or []:
                    modified = row.get("LastModified")
                    objects.append(
                        BackupObject(
                            key=str(row.get("Key") or ""),
                            size=int(row.get("Size") or 0),
                            last_modified=(
                                modified.astimezone(UTC)
                                if isinstance(modified, datetime)
                                else None
                            ),
                        )
                    )
                if not response.get("IsTruncated"):
                    break
                token = str(response.get("NextContinuationToken") or "") or None
                if token is None:
                    break
        except (ClientError, BotoCoreError) as exc:
            raise ExternalServiceError(
                f"R2 backup listing of {prefix!r} failed: {exc}", code="BACKUP_LIST_FAILED"
            ) from exc
        return [entry for entry in objects if entry.key]

    def delete_archive(self, key: str) -> None:
        """Remove one archive; deleting a missing key is a success."""
        client = self._client_or_raise()
        try:
            client.delete_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            raise ExternalServiceError(
                f"R2 backup delete of {key!r} failed: {exc}", code="BACKUP_DELETE_FAILED"
            ) from exc

    def download_archive(self, key: str, destination: Path) -> BackupDownload:
        """Stream ``key`` into ``destination`` and return its metadata."""
        from botocore.exceptions import BotoCoreError, ClientError

        client = self._client_or_raise()
        try:
            response = client.get_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in _NOT_FOUND_CODES:
                raise ExternalServiceError(
                    f"Backup {key!r} does not exist in bucket {self.bucket!r}.",
                    code="BACKUP_NOT_FOUND",
                    status_code=404,
                ) from exc
            raise ExternalServiceError(
                f"R2 backup download of {key!r} failed: {exc}", code="BACKUP_DOWNLOAD_FAILED"
            ) from exc
        except BotoCoreError as exc:
            raise ExternalServiceError(
                f"R2 backup download of {key!r} failed: {exc}", code="BACKUP_DOWNLOAD_FAILED"
            ) from exc

        body = response.get("Body")
        written = 0
        try:
            with destination.open("wb") as handle:
                if body is not None:
                    while True:
                        chunk = body.read(1024 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        written += len(chunk)
        except Exception as exc:  # noqa: BLE001 - a mid-stream failure is still a download error
            destination.unlink(missing_ok=True)
            raise ExternalServiceError(
                f"R2 backup download of {key!r} failed while streaming: {exc}",
                code="BACKUP_DOWNLOAD_FAILED",
            ) from exc
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        raw_metadata = response.get("Metadata") or {}
        metadata = {str(name).lower(): str(value) for name, value in raw_metadata.items()}
        return BackupDownload(
            path=destination,
            size=written or int(response.get("ContentLength") or 0),
            metadata=metadata,
        )


def get_backup_store(settings: Settings | None = None) -> BackupStore | None:
    """The R2 backup store, or ``None`` when ``R2_BACKUP_*`` is not configured."""
    resolved = settings or get_settings()
    if not resolved.r2_backup_configured:
        return None
    return R2BackupStore(resolved)


__all__ = [
    "BackupDownload",
    "BackupObject",
    "BackupStore",
    "R2BackupStore",
    "get_backup_store",
]
