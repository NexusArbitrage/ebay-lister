"""QR encode → decode round trips.

The definition of done for Step 2 is "a phone camera decodes the exact SKU string", so
every test here encodes a real code, decodes it back with the same ``zxing-cpp`` engine a
phone uses, and asserts the payload is byte-for-byte identical.
"""

from __future__ import annotations

import io

import pytest
import qrcode
from app.services import qr_service
from PIL import Image


def _open(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png))


def test_encode_produces_a_png() -> None:
    png = qr_service.encode_qr_png("SKU-0001")

    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(png) > 200
    with _open(png) as image:
        assert image.width == image.height


@pytest.mark.parametrize("payload", ["SKU-0001", "SKU-0030", "BAG-9987", "SKU_000001"])
def test_round_trip_returns_the_exact_code(payload: str) -> None:
    png = qr_service.encode_qr_png(payload)

    assert qr_service.decode_qr_image(png) == [payload]


def test_error_correction_is_level_h() -> None:
    """Level H keeps labels readable on curved bags and imperfect prints."""
    assert qr_service.ERROR_CORRECTION_LEVEL == "H"
    assert qr_service.ERROR_CORRECTION == qrcode.constants.ERROR_CORRECT_H
    assert qr_service.make_qr("SKU-0001").error_correction == qrcode.constants.ERROR_CORRECT_H


def test_decodes_an_upside_down_label() -> None:
    """Labels get stuck on bags in any orientation; 180° must still decode."""
    png = qr_service.encode_qr_png("SKU-0007")
    with _open(png) as image:
        rotated = io.BytesIO()
        image.rotate(180).save(rotated, format="PNG")

    assert qr_service.decode_qr_image(rotated.getvalue()) == ["SKU-0007"]


def test_print_border_is_used_for_labels() -> None:
    """The printed quiet zone is the spec-complete 4 modules, not the PNG default."""
    assert qr_service.PRINT_BORDER >= 4
    assert qr_service.PRINT_BORDER > qr_service.DEFAULT_BORDER


def test_decode_ignores_images_without_a_qr() -> None:
    blank = Image.new("RGB", (200, 200), "white")
    buffer = io.BytesIO()
    blank.save(buffer, format="PNG")

    assert qr_service.decode_qr_image(buffer.getvalue()) == []
    assert qr_service.decode_qr_image(b"") == []


def test_empty_payload_is_rejected() -> None:
    with pytest.raises(ValueError):
        qr_service.encode_qr_png("   ")
