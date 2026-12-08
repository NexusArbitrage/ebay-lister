"""``POST /api/v1/settings/storage/test`` — prove R2 credentials work right now.

A round trip of ``put`` → ``head`` → ``delete`` on ``_healthcheck/ping.txt``. Doing all three
instead of a bare ``head`` catches the three failure modes the owner actually hits:
wrong keys (403), wrong bucket (404) and a public base URL that does not match the bucket.
The object is deleted afterwards, so the bucket stays clean.
"""

from __future__ import annotations

import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

from app.core.logging import get_logger
from app.services.storage.base import ObjectStorage, StorageError

logger = get_logger("storage.healthcheck")

#: Fixed key so a leaked object from a crashed check is easy to spot and overwrite.
HEALTHCHECK_KEY = "_healthcheck/ping.txt"
HEALTHCHECK_CONTENT = b"ebay-lister storage healthcheck\n"


@dataclass(frozen=True, slots=True)
class StorageCheckResult:
    """Outcome of one health check, shaped exactly like the API response."""

    ok: bool
    backend: str
    key: str = HEALTHCHECK_KEY
    url: str | None = None
    error: str | None = None
    error_code: str | None = None
    latency_ms: int = 0


def test_storage(storage: ObjectStorage) -> StorageCheckResult:
    """Upload, verify and delete a tiny object. Never raises."""
    started = time.perf_counter()
    with tempfile.NamedTemporaryFile(suffix=".txt", delete=False) as handle:
        handle.write(HEALTHCHECK_CONTENT)
        temp_path = Path(handle.name)

    try:
        url = storage.upload(temp_path, HEALTHCHECK_KEY, "text/plain")
        if not storage.exists(HEALTHCHECK_KEY):
            return StorageCheckResult(
                ok=False,
                backend=storage.name,
                url=url,
                error="The object uploaded but could not be found afterwards.",
                error_code="STORAGE_VERIFY_FAILED",
                latency_ms=_elapsed_ms(started),
            )
        storage.delete(HEALTHCHECK_KEY)
    except StorageError as exc:
        logger.warning("Storage health check failed: %s", exc.message)
        return StorageCheckResult(
            ok=False,
            backend=storage.name,
            error=exc.message,
            error_code=exc.code,
            latency_ms=_elapsed_ms(started),
        )
    except Exception as exc:  # noqa: BLE001 - the endpoint must answer, not 500
        logger.warning("Storage health check crashed: %s", exc)
        return StorageCheckResult(
            ok=False,
            backend=storage.name,
            error=str(exc)[:500],
            error_code="STORAGE_ERROR",
            latency_ms=_elapsed_ms(started),
        )
    finally:
        temp_path.unlink(missing_ok=True)

    logger.info("Storage health check passed for backend %s", storage.name)
    return StorageCheckResult(
        ok=True,
        backend=storage.name,
        url=url,
        latency_ms=_elapsed_ms(started),
    )


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)


__all__ = ["HEALTHCHECK_CONTENT", "HEALTHCHECK_KEY", "StorageCheckResult", "test_storage"]
