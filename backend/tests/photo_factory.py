"""Synthetic camera output for ingestion tests.

Nothing here is a stub: each file is a genuine JPEG carrying a genuine level-H QR symbol
encoded by the production encoder and real EXIF timestamp tags. The ingestion pipeline
therefore runs its actual decode and EXIF paths in every test.
"""

from __future__ import annotations

import io
from pathlib import Path

from app.services import qr_service
from PIL import Image

#: Canvas big enough that a printed label survives 4:2:0 chroma subsampling.
CANVAS_SIZE = (900, 700)

#: Module size for the pasted symbol; anything >= 4 px/module decodes reliably.
QR_BOX_SIZE = 8

BASE_COLOUR = (206, 200, 190)


def _exif(datetime_original: str, utc_offset: str | None) -> Image.Exif:
    """Build the EXIF block a phone camera writes (``DateTimeOriginal`` + offset)."""
    exif = Image.Exif()
    ifd = exif.get_ifd(0x8769)
    ifd[0x9003] = datetime_original
    if utc_offset is not None:
        ifd[0x9011] = utc_offset
    exif[0x8769] = ifd
    return exif


def write_photo(
    path: Path,
    *,
    captured_at: str = "2026:08:12 10:00:00",
    qr_code: str | None = None,
    utc_offset: str | None = None,
    tint: int = 0,
) -> Path:
    """Write one JPEG to ``path``.

    ``qr_code`` turns the file into a *label shot*: the symbol is pasted in the middle of
    an otherwise blank frame, so a boundary photo looks nothing like a product shot.
    ``tint`` shifts the background brightness, which keeps otherwise identical frames
    from colliding on SHA-256 (the dedup key).
    """
    colour = tuple(max(0, min(255, channel + tint)) for channel in BASE_COLOUR)
    image = Image.new("RGB", CANVAS_SIZE, colour)

    if qr_code is not None:
        png = qr_service.encode_qr_png(qr_code, box_size=QR_BOX_SIZE, border=4)
        with Image.open(io.BytesIO(png)) as symbol:
            label = symbol.convert("RGB")
        image.paste(
            label,
            (
                (CANVAS_SIZE[0] - label.width) // 2,
                (CANVAS_SIZE[1] - label.height) // 2,
            ),
        )

    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path, format="JPEG", quality=85, exif=_exif(captured_at, utc_offset))
    return path
