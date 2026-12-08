"""Backend selection: real R2 when credentials exist, the local fake otherwise.

Mirrors :mod:`app.services.vision.factory` — one cached instance per resolved backend, and a
``reset`` hook so tests can force a rebuild after flipping settings.
"""

from __future__ import annotations

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.services.storage.base import ObjectStorage
from app.services.storage.fake import LocalFakeStorage
from app.services.storage.r2 import R2Storage

logger = get_logger("storage.factory")

#: Backends this build knows how to construct.
SUPPORTED_BACKENDS = ("r2", "local_fake")

_INSTANCE: ObjectStorage | None = None


def get_object_storage(settings: Settings | None = None) -> ObjectStorage:
    """Return the configured backend, building it once and reusing it afterwards."""
    global _INSTANCE
    resolved = settings or get_settings()
    backend = "r2" if resolved.r2_configured else "local_fake"

    current = _INSTANCE
    if current is not None and current.name == backend:
        return current

    if backend == "r2":
        _INSTANCE = R2Storage(resolved)
    else:
        _INSTANCE = LocalFakeStorage()
        logger.info("R2 is not configured: using the local fake storage backend")
    return _INSTANCE


def reset_object_storage() -> None:
    """Drop the cached backend (tests, and after changing R2 settings at runtime)."""
    global _INSTANCE
    _INSTANCE = None


__all__ = ["SUPPORTED_BACKENDS", "get_object_storage", "reset_object_storage"]
