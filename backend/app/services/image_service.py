"""Image validation, EXIF metadata and the processed/derived file layout.

Three things live here:

* **Trust** — :func:`validate_and_load_image` refuses half-written files, which matters
  because Syncthing happily exposes a ``.jpg`` before its last chunk has arrived.
* **Time** — :func:`extract_captured_at` gets the shot time from EXIF, then from the
  Pixel-style filename (``PXL_20260812_140501123``), then from the file mtime. Photo
  order inside a product depends on this, so the fallback chain is explicit.
* **Storage** — :func:`process_and_store_photo` writes the three copies the pipeline
  needs: the normalised archive (``processed/<SKU>/NN.jpg``), a grid thumbnail
  (``derived/thumbs/<id>.jpg``) and the vision-ready copy (``derived/ai/<id>.jpg``).
"""

from __future__ import annotations

import hashlib
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError

from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.core.paths import DataPaths, get_data_paths
from app.db.enums import CapturedAtSource
from app.models.photo import Photo

logger = get_logger("images")

#: Bucket for photos that arrived before their QR label was shot.
UNASSIGNED_FOLDER = "_unassigned"

#: EXIF tag ids used for the capture timestamp.
TAG_DATETIME_ORIGINAL = 0x9003
TAG_DATETIME_DIGITIZED = 0x9004
TAG_DATETIME = 0x0132
TAG_OFFSET_TIME_ORIGINAL = 0x9011
TAG_EXIF_IFD = 0x8769

#: ``PXL_20260812_140501123.jpg`` — what a Pixel writes for a camera shot.
PIXEL_FILENAME_RE = re.compile(r"(?:PXL|MVIMG|IMG)_(\d{8})_(\d{6})", re.IGNORECASE)

_EXIF_TIME_FORMAT = "%Y:%m:%d %H:%M:%S"


class ImageValidationError(Exception):
    """Raised when a file is not a complete, readable image."""


@dataclass(frozen=True, slots=True)
class ProcessedPhoto:
    """Result of :func:`process_and_store_photo` (paths relative to their roots)."""

    stored_path: str
    thumbnail_path: str
    ai_path: str
    width: int
    height: int
    file_size_bytes: int


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #
def parse_utc_offset(raw: str | None) -> timedelta:
    """Parse ``±HH:MM`` (``-05:00``) into a :class:`timedelta`; 0 on anything else."""
    if not raw:
        return timedelta(0)
    match = re.fullmatch(r"([+-])(\d{2}):?(\d{2})", raw.strip())
    if not match:
        return timedelta(0)
    sign = -1 if match.group(1) == "-" else 1
    return sign * timedelta(hours=int(match.group(2)), minutes=int(match.group(3)))


def _parse_exif_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip("\x00")
    for fmt in (_EXIF_TIME_FORMAT, "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text[:19], fmt)
        except ValueError:
            continue
    return None


def read_exif_captured_at(path: Path) -> tuple[datetime, timedelta | None] | None:
    """Return ``(naive local capture time, utc offset or None)`` from EXIF."""
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            try:
                exif_ifd = exif.get_ifd(TAG_EXIF_IFD)
            except Exception:  # pragma: no cover - malformed IFD
                exif_ifd = {}
            raw_offset = exif_ifd.get(TAG_OFFSET_TIME_ORIGINAL)
            for tag in (TAG_DATETIME_ORIGINAL, TAG_DATETIME_DIGITIZED):
                parsed = _parse_exif_datetime(exif_ifd.get(tag))
                if parsed is not None:
                    offset = parse_utc_offset(raw_offset) if raw_offset else None
                    return parsed, offset
            parsed = _parse_exif_datetime(exif.get(TAG_DATETIME))
            if parsed is not None:
                return parsed, None
    except (UnidentifiedImageError, OSError, ValueError, TypeError):
        return None
    return None


def extract_captured_at(
    path: Path, *, settings: Settings | None = None
) -> tuple[datetime, CapturedAtSource]:
    """Best available UTC capture time for ``path`` plus where it came from.

    EXIF carries the phone's *local* clock, so the configured
    ``EXIF_TIMEZONE_OFFSET`` is subtracted when the file has no explicit offset tag.
    """
    settings = settings or get_settings()
    fallback_offset = parse_utc_offset(settings.exif_timezone_offset)

    exif = read_exif_captured_at(path)
    if exif is not None:
        local_time, explicit_offset = exif
        offset = explicit_offset if explicit_offset is not None else fallback_offset
        return local_time - offset, CapturedAtSource.EXIF

    match = PIXEL_FILENAME_RE.search(path.name)
    if match is not None:
        try:
            local_time = datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S")
        except ValueError:
            pass
        else:
            return local_time - fallback_offset, CapturedAtSource.FILENAME

    mtime = datetime.fromtimestamp(path.stat().st_mtime, UTC).replace(tzinfo=None)
    return mtime, CapturedAtSource.MTIME


# --------------------------------------------------------------------------- #
# Loading / hashing
# --------------------------------------------------------------------------- #
def validate_and_load_image(path: Path) -> Image.Image:
    """Fully load ``path`` as an upright RGB image or raise :class:`ImageValidationError`.

    ``verify()`` catches structurally broken files and ``load()`` catches truncated
    ones, which is exactly the "Syncthing is still copying" case. ``exif_transpose``
    makes portrait Pixel shots come out upright instead of sideways.
    """
    try:
        with Image.open(path) as probe:
            probe.verify()
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as exc:
        raise ImageValidationError(f"{path.name} is not a readable image: {exc}") from exc

    try:
        with Image.open(path) as image:
            image.load()
            return ImageOps.exif_transpose(image).convert("RGB")
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ImageValidationError(f"{path.name} could not be decoded: {exc}") from exc


def compute_sha256(path: Path, chunk_size: int = 1 << 20) -> str:
    """Streaming SHA-256 of a file (the deduplication key for ``photos.sha256``)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #
def stored_filename(index: int) -> str:
    """``01.jpg`` — the position of a photo inside its product folder."""
    return f"{max(index, 1):02d}.jpg"


def orphan_filename(captured_at: datetime, sha256: str) -> str:
    """Chronologically sortable, collision-free name for an unassigned photo."""
    return f"{captured_at:%Y%m%d-%H%M%S}-{sha256[:8]}.jpg"


def thumbnail_relpath(photo_id: int) -> str:
    """Value stored in ``photos.thumbnail_path`` (relative to ``data/derived``)."""
    return f"thumbs/{photo_id}.jpg"


def ai_relpath(photo_id: int) -> str:
    """Relative path of the vision-ready copy (Step 4 reads this)."""
    return f"ai/{photo_id}.jpg"


def processed_file(paths: DataPaths, stored_path: str) -> Path:
    """Absolute path of a ``photos.stored_path`` value."""
    return paths.processed / stored_path


def thumbnail_file(paths: DataPaths, photo_id: int) -> Path:
    return paths.derived / thumbnail_relpath(photo_id)


def ai_file(paths: DataPaths, photo_id: int) -> Path:
    return paths.derived / ai_relpath(photo_id)


# --------------------------------------------------------------------------- #
# Writing
# --------------------------------------------------------------------------- #
def _fit(image: Image.Image, max_dimension: int) -> Image.Image:
    """Downscale so the longest edge is ``max_dimension`` (never upscales)."""
    if max_dimension <= 0 or max(image.size) <= max_dimension:
        return image
    resized = image.copy()
    resized.thumbnail((max_dimension, max_dimension), Image.Resampling.LANCZOS)
    return resized


def _save_jpeg(image: Image.Image, target: Path, quality: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    image.convert("RGB").save(target, format="JPEG", quality=quality, optimize=True)


def process_and_store_photo(
    photo: Photo,
    source: Path,
    *,
    move_source: bool = True,
    paths: DataPaths | None = None,
    settings: Settings | None = None,
) -> ProcessedPhoto:
    """Normalise ``source`` into ``photo.stored_path`` and write the derived copies.

    ``photo`` must already be flushed (its id names the thumbnail / AI files) and its
    ``stored_path`` must be set. With ``move_source`` the inbox file is moved into the
    archive, so a successful ingest also drains ``data/inbox`` — a rescan is therefore
    idempotent even before the SHA-256 check kicks in.
    """
    paths = paths or get_data_paths()
    settings = settings or get_settings()
    if photo.id is None:  # pragma: no cover - guarded by the ingest service
        raise ValueError("photo must be flushed before processing")
    if not photo.stored_path:  # pragma: no cover - guarded by the ingest service
        raise ValueError("photo.stored_path must be set before processing")

    # Load first: the pixels live in memory, so moving the file underneath is safe.
    image = validate_and_load_image(source)
    normalized = _fit(image, settings.photo_max_dimension)

    target = processed_file(paths, photo.stored_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if move_source and source.exists():
        shutil.move(str(source), str(target))
    _save_jpeg(normalized, target, settings.photo_jpeg_quality)

    thumbnail_rel = thumbnail_relpath(photo.id)
    _save_jpeg(
        _fit(normalized, settings.thumbnail_max_dimension),
        paths.derived / thumbnail_rel,
        settings.photo_jpeg_quality,
    )

    ai_rel = ai_relpath(photo.id)
    _save_jpeg(
        _fit(normalized, settings.ai_image_max_dimension),
        paths.derived / ai_rel,
        settings.photo_jpeg_quality,
    )

    photo.width, photo.height = normalized.size
    photo.file_size_bytes = target.stat().st_size
    photo.thumbnail_path = thumbnail_rel

    logger.debug(
        "Stored photo %s → %s (%dx%d)",
        photo.id,
        photo.stored_path,
        photo.width,
        photo.height,
    )
    return ProcessedPhoto(
        stored_path=photo.stored_path,
        thumbnail_path=thumbnail_rel,
        ai_path=ai_rel,
        width=photo.width,
        height=photo.height,
        file_size_bytes=photo.file_size_bytes,
    )


def move_stored_photo(
    photo: Photo, *, folder: str, index: int, paths: DataPaths | None = None
) -> str:
    """Move an archived photo into ``processed/<folder>/NN.jpg`` (orphan reassignment)."""
    paths = paths or get_data_paths()
    current = processed_file(paths, photo.stored_path)
    destination_rel = f"{folder}/{stored_filename(index)}"
    destination = paths.processed / destination_rel
    destination.parent.mkdir(parents=True, exist_ok=True)

    if current.resolve() != destination.resolve():
        if current.exists():
            shutil.move(str(current), str(destination))
        else:  # orphan file vanished on disk: keep the DB consistent anyway
            logger.warning("Archived file missing for photo %s: %s", photo.id, current)
        _drop_empty_parent(current, paths)

    photo.stored_path = destination_rel
    return destination_rel


def _drop_empty_parent(file: Path, paths: DataPaths) -> None:
    """Remove the ``_unassigned`` folder once its last orphan has been moved out."""
    parent = file.parent
    if parent == paths.processed:
        return
    try:
        if parent.is_dir() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:  # pragma: no cover - best effort tidy-up
        logger.debug("Could not remove empty folder %s", parent)
