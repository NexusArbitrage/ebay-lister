"""Storage boundary — the only thing the publisher knows about image hosting.

PLAN.md §5 / decision D16: image hosting sits behind a two-method protocol so R2 can be
swapped for S3 (or a local fake in tests) without touching a service. D8 is the reason this
exists at all: photos get public CDN URLs *here*, so the eBay publish path never crosses into
the Trading API's image-upload endpoints.

Keys are always ``{R2_KEY_PREFIX}{sku_code}/{filename}`` so one SKU's photos live together
and a re-upload of the same filename overwrites in place (idempotent PUT).
"""

from __future__ import annotations

import mimetypes
from pathlib import Path
from typing import Protocol, runtime_checkable


class StorageError(RuntimeError):
    """A storage backend refused an operation (bad credentials, missing bucket, …).

    ``code`` mirrors the API error taxonomy so the settings page can render the reason
    without parsing a boto3 traceback.
    """

    code = "STORAGE_ERROR"

    def __init__(self, message: str, *, code: str | None = None) -> None:
        self.message = message
        if code is not None:
            self.code = code
        super().__init__(message)


@runtime_checkable
class ObjectStorage(Protocol):
    """Upload locally-produced files and hand back a public URL.

    Deliberately narrow: the publisher needs ``upload`` for every photo, ``exists`` to make
    re-runs cheap (PLAN.md §4.6 step 2) and ``delete`` for the settings health check.
    """

    #: ``"r2"`` or ``"local_fake"`` — surfaced by ``POST /api/v1/settings/storage/test``.
    name: str

    def upload(self, local_path: Path, key: str, content_type: str) -> str:
        """Store ``local_path`` under ``key``; return the public URL."""

    def exists(self, key: str) -> bool:
        """``True`` when ``key`` is already stored."""

    def delete(self, key: str) -> None:
        """Remove ``key`` (a no-op when it is already gone)."""

    def public_url(self, key: str) -> str:
        """The public URL a stored key is served from."""


def build_key(sku_code: str, filename: str, *, prefix: str = "") -> str:
    """``{prefix}{sku}/{filename}`` with the SKU and filename sanitised.

    eBay echoes these URLs back in listings, so they must stay stable and free of spaces.
    """
    safe_sku = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in sku_code).strip("-")
    safe_name = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in filename).strip("-")
    return f"{prefix}{safe_sku or 'unknown'}/{safe_name or 'image.jpg'}"


def guess_content_type(path: Path) -> str:
    """Best-effort MIME type; JPEG is the right default for camera output."""
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and guessed.startswith("image/"):
        return guessed
    return "image/jpeg"


__all__ = ["ObjectStorage", "StorageError", "build_key", "guess_content_type"]
