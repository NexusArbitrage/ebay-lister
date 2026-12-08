"""Cloudflare R2 backend (S3-compatible, ``boto3``).

The client is built lazily and cached on the instance: constructing :class:`R2Storage` is
free, which keeps module import cheap and lets the app boot with blank credentials (the
factory falls back to :class:`~app.services.storage.fake.LocalFakeStorage`).

``upload`` is a single ``put_object`` with an immutable ``Cache-Control`` (``R2_CACHE_CONTROL``):
eBay fetches each image once per listing render and CDN caching keeps that cheap.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.storage.base import StorageError

if TYPE_CHECKING:  # pragma: no cover - typing only, boto3 is imported lazily
    from mypy_boto3_s3.client import S3Client

logger = get_logger("storage.r2")

#: boto3 error codes that simply mean "there is no such object".
_NOT_FOUND_CODES = frozenset({"404", "NoSuchKey", "NotFound", "NoSuchBucket"})


class R2Storage:
    """``ObjectStorage`` implemented on top of R2's S3 API."""

    name = "r2"

    def __init__(self, settings: Settings | None = None) -> None:
        self._settings = settings or get_settings()
        if not self._settings.r2_configured:
            raise StorageError(
                "R2 is not configured: set R2_ACCOUNT_ID, R2_BUCKET, R2_ACCESS_KEY_ID, "
                "R2_SECRET_ACCESS_KEY and R2_PUBLIC_BASE_URL.",
                code="R2_NOT_CONFIGURED",
            )
        self._client: S3Client | None = None

    # -- client ---------------------------------------------------------- #
    @property
    def bucket(self) -> str:
        return self._settings.r2_bucket

    def _client_or_raise(self) -> S3Client:
        if self._client is None:
            import boto3
            from botocore.config import Config

            self._client = boto3.client(
                "s3",
                endpoint_url=self._settings.r2_endpoint,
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

    # -- ObjectStorage --------------------------------------------------- #
    def upload(self, local_path: Path, key: str, content_type: str) -> str:
        """PUT one file and return its public URL (overwrites an existing key)."""
        client = self._client_or_raise()
        try:
            with local_path.open("rb") as handle:
                client.put_object(
                    Bucket=self.bucket,
                    Key=key,
                    Body=handle,
                    ContentType=content_type,
                    CacheControl=self._settings.r2_cache_control,
                )
        except Exception as exc:  # noqa: BLE001 - every boto3 failure becomes a StorageError
            logger.warning("R2 upload of %s failed: %s", key, exc)
            raise StorageError(f"R2 upload of {key!r} failed: {exc}") from exc
        logger.info("Uploaded %s (%s) to R2 bucket %s", key, content_type, self.bucket)
        return self.public_url(key)

    def exists(self, key: str) -> bool:
        """``head_object`` — one cheap request instead of downloading the object."""
        from botocore.exceptions import BotoCoreError, ClientError

        client = self._client_or_raise()
        try:
            client.head_object(Bucket=self.bucket, Key=key)
        except ClientError as exc:
            code = str(exc.response.get("Error", {}).get("Code", ""))
            if code in _NOT_FOUND_CODES:
                return False
            raise StorageError(f"R2 lookup of {key!r} failed: {exc}") from exc
        except BotoCoreError as exc:
            raise StorageError(f"R2 lookup of {key!r} failed: {exc}") from exc
        return True

    def delete(self, key: str) -> None:
        """Remove one object; S3 semantics make deleting a missing key a success."""
        client = self._client_or_raise()
        try:
            client.delete_object(Bucket=self.bucket, Key=key)
        except Exception as exc:  # noqa: BLE001
            raise StorageError(f"R2 delete of {key!r} failed: {exc}") from exc

    def public_url(self, key: str) -> str:
        return f"{self._settings.r2_public_base}/{key.lstrip('/')}"


__all__ = ["R2Storage"]
