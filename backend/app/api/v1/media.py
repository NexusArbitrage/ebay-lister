"""Photo media endpoints — serve archived photos and thumbnails to the UI.

The browser never needs to know the on-disk layout: it asks for
``/api/v1/media/photos/{id}?size=thumb|full`` and gets bytes back. A photo's bytes
change in place when the review queue rotates or crops it (``photos.revision``), so the
response carries a revision-scoped ``ETag`` and ``Cache-Control: private, max-age=0,
must-revalidate``: the browser revalidates (cheap ``304``) instead of trusting stale bytes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request, Response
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


def _etag(photo: Photo, size: PhotoSize) -> str:
    """Revision-scoped validator: changes the moment the pixels are rewritten."""
    return f'"photo-{photo.id}-{size}-{photo.revision}"'


def _matches_if_none_match(header: str | None, etag: str) -> bool:
    """Weak comparison against ``If-None-Match`` (``*`` or a comma-separated list)."""
    if not header:
        return False
    for candidate in header.split(","):
        token = candidate.strip()
        if token == "*":
            return True
        if token.removeprefix("W/") == etag:
            return True
    return False


@router.get(
    "/photos/{photo_id}",
    response_class=FileResponse,
    summary="Serve a photo (thumbnail or full size)",
    responses={
        200: {"content": {"image/jpeg": {}}, "description": "The requested JPEG"},
        304: {"description": "The cached copy is still current"},
        404: {"description": "No such photo, or its file is missing"},
    },
)
def get_photo(
    photo_id: int,
    db: DbSession,
    request: Request,
    size: Annotated[
        PhotoSize, Query(description="thumb = derived thumbnail, full = archive copy")
    ] = "thumb",
) -> Response:
    """Stream the stored JPEG; ``404`` when the row or the file is gone, ``304`` when fresh."""
    photo = db.get(Photo, photo_id)
    if photo is None:
        raise NotFoundError(f"Photo {photo_id} does not exist.", code="PHOTO_NOT_FOUND")

    etag = _etag(photo, size)
    cache_control = "private, max-age=0, must-revalidate"
    if _matches_if_none_match(request.headers.get("if-none-match"), etag):
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": cache_control},
        )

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
        headers={"ETag": etag, "Cache-Control": cache_control},
    )
