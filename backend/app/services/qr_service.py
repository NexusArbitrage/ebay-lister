"""QR encoding and decoding for SKU labels.

Encoding always uses **error correction level H** (~30 % of the symbol can be damaged and
still decode). Labels get stuck on curved bag surfaces, printed slightly off-register or
scuffed in storage, so the extra redundancy is worth the denser symbol.

Decoding is delegated to ``zxing-cpp``: it ships prebuilt wheels (no system ``zbar``
dependency) and is reused by the Step 3 ingestion pipeline to read label photos.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from pathlib import Path

import qrcode
import zxingcpp
from PIL import Image, ImageOps

from app.core.logging import get_logger

logger = get_logger("qr")

#: Highest recovery level — see module docstring.
ERROR_CORRECTION = qrcode.constants.ERROR_CORRECT_H
ERROR_CORRECTION_LEVEL = "H"

#: Pixel size of one QR module and the quiet zone (in modules) for PNG renders.
DEFAULT_BOX_SIZE = 10
DEFAULT_BORDER = 2

#: Quiet zone used on printed labels (the QR spec asks for 4 modules).
PRINT_BORDER = 4


def make_qr(
    payload: str, *, box_size: int = DEFAULT_BOX_SIZE, border: int = DEFAULT_BORDER
) -> qrcode.QRCode:
    """Build a fitted :class:`qrcode.QRCode` object for ``payload``."""
    if not payload or not payload.strip():
        raise ValueError("QR payload must be a non-empty string")
    if box_size < 1:
        raise ValueError("box_size must be >= 1")
    if border < 0:
        raise ValueError("border must be >= 0")

    qr = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECTION,
        box_size=box_size,
        border=border,
    )
    qr.add_data(payload)
    qr.make(fit=True)
    return qr


def encode_qr_png(
    payload: str, box_size: int = DEFAULT_BOX_SIZE, border: int = DEFAULT_BORDER
) -> bytes:
    """Encode ``payload`` as a black-on-white PNG QR code (ECC level H)."""
    qr = make_qr(payload, box_size=box_size, border=border)
    image = qr.make_image(fill_color="black", back_color="white")
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def decode_qr_image(image_bytes: bytes) -> list[str]:
    """Return every QR payload found in ``image_bytes`` (empty list when none).

    Only QR symbols are considered, so a stray Code-128 barcode on a label cannot be
    mistaken for a SKU.
    """
    if not image_bytes:
        return []

    with Image.open(io.BytesIO(image_bytes)) as image:
        image.load()
        results = zxingcpp.read_barcodes(image)

    payloads = [
        result.text
        for result in results
        if result.text and result.format == zxingcpp.BarcodeFormat.QRCode
    ]
    if payloads:
        logger.debug("Decoded %d QR payload(s)", len(payloads))
    return payloads


def _decode_pil(image: Image.Image) -> list[str]:
    """Decode QR payloads from an in-memory PIL image (no logging noise)."""
    results = zxingcpp.read_barcodes(image)
    return [
        result.text
        for result in results
        if result.text and result.format == zxingcpp.BarcodeFormat.QRCode
    ]


def _preprocess_variants(image: Image.Image) -> Iterator[Image.Image]:
    """Yield enhanced variants of ``image`` that help zxing on real phone photos.

    Glossy thermal labels on polymailers wash out, get shot at an angle or sit in the
    corner of a wide shot as a small sticker. Four cheap OpenCV passes cover that:

    1. plain grayscale (removes JPEG chroma noise),
    2. CLAHE (local contrast — rescues glare and low-light),
    3. adaptive threshold on the CLAHE image (hard black/white edges),
    4. 2x Lanczos upscale of the CLAHE image (small stickers in wide shots).
    """
    import cv2  # imported lazily: only the decoder fallback needs OpenCV
    import numpy as np

    rgb = np.asarray(image.convert("RGB"))
    gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

    yield Image.fromarray(gray)

    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    yield Image.fromarray(clahe)

    block_size = max(11, (min(clahe.shape) // 24) | 1)  # odd, scales with the image
    thresholded = cv2.adaptiveThreshold(
        clahe,
        maxValue=255,
        adaptiveMethod=cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        thresholdType=cv2.THRESH_BINARY,
        blockSize=block_size,
        C=2,
    )
    yield Image.fromarray(thresholded)

    if max(clahe.shape) <= 2400:  # cap memory on already-large camera frames
        upscaled = cv2.resize(
            clahe,
            None,
            fx=2.0,
            fy=2.0,
            interpolation=cv2.INTER_CUBIC,
        )
        yield Image.fromarray(upscaled)


def decode_qr_from_file(path: Path, preprocess: bool = True) -> list[str]:
    """Decode QR payloads from a photo on disk, retrying with preprocessing.

    The raw (EXIF-uprighted) image is tried first because it is by far the common case:
    a dedicated label shot decodes instantly and costs nothing. Only when zxing finds
    nothing *and* ``preprocess`` is true does the OpenCV ladder run, so the extra CPU is
    paid only on shots where the label is small, angled or glare-damaged.

    Returns unique payloads in discovery order (may be empty).
    """
    payloads: list[str] = []
    seen: set[str] = set()

    def _collect(found: list[str]) -> None:
        for text in found:
            if text not in seen:
                seen.add(text)
                payloads.append(text)

    try:
        with Image.open(path) as image:
            image.load()
            oriented = ImageOps.exif_transpose(image)
            _collect(_decode_pil(oriented))
            if payloads or not preprocess:
                return payloads

            for variant in _preprocess_variants(oriented):
                _collect(_decode_pil(variant))
                if payloads:
                    break
    except Exception as exc:  # unreadable/partial file: caller decides what to do
        logger.warning("QR decode failed for %s: %s", path.name, exc)
        return payloads

    if payloads:
        logger.info("Decoded QR %s from %s via preprocessing", payloads[0], path.name)
    else:
        logger.debug("No QR payload found in %s", path.name)
    return payloads
