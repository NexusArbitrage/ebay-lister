"""Photo media endpoints — serve archived photos and thumbnails to the UI.

The browser never needs to know the on-disk layout: it asks for
``/api/v1/media/photos/{id}?size=thumb|full`` and gets bytes back. Files are immutable
for a given photo id (re-ingesting creates a new id), so they are cacheable.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from fastapi.responses import FileResponse

from app.api.deps import DbSession
from app.core.exceptions import NotFoundError
from app.core.paths import get_data_paths
from app.models.photo import Photo
from app.services import image_service

router = APIRouter(prefix="/media", tags=["media"])

PhotoSize = Literal["thumb", "full"]


def _photo_file(photo: Photo, size: PhotoSize) -> Path:
    paths = get_data_paths()
    if size == "thumb":
        candidate = image_service.thumbnail_file(paths, photo.id)
        if not candidate.exists():
            # Older rows (or a failed derivation) still serve the processed copy.
            candidate = image_service.processed_file(paths, photo.stored_path)
    else:
        candidate = image_service.processed_file(paths, photo.stored_path)
    return candidate


@router.get(
    "/photos/{photo_id}",
    response_class=FileResponse,
    summary="Serve a photo (thumbnail or full size)",
    responses={
        200: {"content": {"image/jpeg": {}}, "description": "The requested JPEG"},
        404: {"description": "No such photo, or its file is missing"},
    },
)
def get_photo(
    photo_id: int,
    db: DbSession,
    size: Annotated[
        PhotoSize, Query(description="thumb = derived thumbnail, full = archive copy")
    ] = "thumb",
) -> FileResponse:
    """Stream the stored JPEG; ``404`` when the row or the file is gone."""
    photo = db.get(Photo, photo_id)
    if photo is None:
        raise NotFoundError(f"Photo {photo_id} does not exist.", code="PHOTO_NOT_FOUND")

    path = _photo_file(photo, size)
    if not path.is_file():
        raise NotFoundError(
            f"Image file for photo {photo_id} is missing on disk.", code="PHOTO_FILE_MISSING"
        )

    return FileResponse(
        path,
        media_type="image/jpeg",
        filename=path.name,
        # Inline, so clicking a thumbnail opens the photo instead of downloading it —
        # the label-sheet endpoints stay ``attachment`` because those are files to save.
        content_disposition_type="inline",
        headers={"Cache-Control": "private, max-age=86400, immutable"},
    )
