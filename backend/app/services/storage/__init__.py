"""Object storage (Cloudflare R2 in production, a local fake in tests)."""

from __future__ import annotations

from app.services.storage.base import ObjectStorage, StorageError, build_key, guess_content_type
from app.services.storage.factory import get_object_storage, reset_object_storage
from app.services.storage.fake import LocalFakeStorage
from app.services.storage.healthcheck import StorageCheckResult, test_storage
from app.services.storage.r2 import R2Storage

__all__ = [
    "LocalFakeStorage",
    "ObjectStorage",
    "R2Storage",
    "StorageCheckResult",
    "StorageError",
    "build_key",
    "get_object_storage",
    "guess_content_type",
    "reset_object_storage",
    "test_storage",
]
