"""Photo media endpoints — serve archived photos and thumbnails to the UI.

The browser never needs to know the on-disk layout: it asks for
``/api/v1/media/photos/{id}?size=thumb|full`` and gets bytes back. A photo's bytes
change in place when the review queue rotates or crops it (``photos.revision``) and the id
itself is recycled after a draft is hard-deleted, so the response carries a
*content-scoped* ``ETag`` — id, size, revision, content hash and file size — plus
``Cache-Control: private, max-age=0, must-revalidate``: the browser revalidates (cheap
``304``) instead of trusting stale bytes, and an old validator can never match a different
photo that happens to sit at the same id.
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


def _etag(photo: Photo, size: PhotoSize, path: Path) -> str:
    """Content-scoped validator: ``id + size + revision + content hash + file size``.

    ``revision`` alone is not a safe validator. ``photos.id`` is a plain SQLite rowid alias
    (no ``AUTOINCREMENT``), so hard-deleting a draft frees its ids and the next ingest
    re-creates the same id at ``revision = 0`` with entirely different pixels — an
    ``If-None-Match`` from the deleted photo would still match and get a false ``304``
    carrying the old bytes. The content hash plus the on-disk size make the validator
    specific to the file actually being served.
    """
    digest = photo.sha256[:16] if photo.sha256 else "nohash"
    return f'"photo-{photo.id}-{size}-{photo.revision}-{digest}-{path.stat().st_size}"'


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

    # Resolve the file *before* revalidating: the validator is built from the bytes on disk,
    # and a missing file is a 404 whether or not the browser thinks it has a copy.
    path = _photo_file(photo, size)
    if not path.is_file():
        raise NotFoundError(
            f"Image file for photo {photo_id} is missing on disk.", code="PHOTO_FILE_MISSING"
        )

    etag = _etag(photo, size, path)
    cache_control = "private, max-age=0, must-revalidate"
    if _matches_if_none_match(request.headers.get("if-none-match"), etag):
        return Response(
            status_code=304,
            headers={"ETag": etag, "Cache-Control": cache_control},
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
