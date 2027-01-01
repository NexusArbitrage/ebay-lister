"""Photo schemas — the shape of a photo as the UI sees it (API surface §4.3)."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app import API_PREFIX
from app.db.enums import CapturedAtSource, PhotoStatus
from app.models.photo import Photo
from app.schemas.common import UtcDatetime

#: Base path of the media endpoints; photo URLs are built client-side from ``id``.
MEDIA_PHOTOS_URL = f"{API_PREFIX}/media/photos"


class PhotoRead(BaseModel):
    """One photo with ready-to-use URLs for the thumbnail and full-size copy."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    product_id: int | None = None
    status: PhotoStatus
    filename: str
    stored_path: str
    thumbnail_url: str
    image_url: str
    width: int | None = None
    height: int | None = None
    file_size_bytes: int
    captured_at: UtcDatetime | None = None
    captured_at_source: CapturedAtSource | None = None
    sort_index: int
    is_primary: bool
    is_qr_boundary: bool
    qr_code: str | None = None
    revision: int = 0
    ingested_at: UtcDatetime
    updated_at: UtcDatetime | None = None
    r2_url: str | None = None

    @classmethod
    def from_photo(cls, photo: Photo) -> PhotoRead:
        """Build the response model, deriving the two media URLs.

        Both URLs carry ``&v={media_version}`` — ``{revision}-{sha256[:12]}`` — so a browser
        that cached the old bytes requests a new URL after a rotate/crop *and* after a
        recycled photo id: hard-deleting a draft frees its ids, so the next ingest can
        re-create ``id`` at ``revision = 0`` with completely different pixels.
        """
        base = f"{MEDIA_PHOTOS_URL}/{photo.id}"
        suffix = f"&v={photo.media_version}"
        return cls(
            id=photo.id,
            product_id=photo.product_id,
            status=photo.status,
            filename=photo.filename,
            stored_path=photo.stored_path,
            thumbnail_url=f"{base}?size=thumb{suffix}",
            image_url=f"{base}?size=full{suffix}",
            width=photo.width,
            height=photo.height,
            file_size_bytes=photo.file_size_bytes,
            captured_at=photo.captured_at,
            captured_at_source=photo.captured_at_source,
            sort_index=photo.sort_index,
            is_primary=photo.is_primary,
            is_qr_boundary=photo.is_qr_boundary,
            qr_code=photo.qr_code,
            revision=photo.revision,
            ingested_at=photo.ingested_at,
            updated_at=photo.updated_at,
            r2_url=photo.r2_url,
        )


class PhotoPage(BaseModel):
    """Paged photo list (used by the orphan tray)."""

    items: list[PhotoRead]
    total: int
    limit: int
    orphans: int = Field(0, description="Total photos still waiting in _unassigned")
