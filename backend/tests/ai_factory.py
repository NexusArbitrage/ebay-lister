"""Real products for the Step 4 tests.

The AI tests need exactly what production hands them: a ``products`` row whose photos were
ingested by the real pipeline (so the ``ai/`` copies ``build_images`` looks for actually
exist). Driving ``POST /api/v1/ingest/scan`` is the shortest honest way to get there — the
alternative would be hand-built ORM rows with fake paths, which is precisely what would hide
a broken ``image_input`` lookup.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.db.base import get_session_factory
from app.models.photo import Photo
from app.models.product import Product
from sqlalchemy import select

from photo_factory import write_photo


@dataclass(frozen=True, slots=True)
class SeededProduct:
    """A product the vision engine can actually work on."""

    product_id: int
    sku_code: str
    photo_ids: list[int]


def _tint(code: str, index: int) -> int:
    """A per-SKU brightness shift.

    Ingestion dedups on SHA-256, so two products shot with identical synthetic frames would
    collapse into one photo row and the second product would look photo-less. Deriving the
    tint from the SKU code keeps every product's frames unique without any shared state.
    """
    digits = int("".join(char for char in code if char.isdigit()) or "0")
    return -(((digits * 13 + index * 7) % 120) + 10)


def seed_product(
    client,
    inbox: Path,
    *,
    extra_photos: int = 1,
    notes: str | None = None,
    product_code: str | None = None,
) -> SeededProduct:
    """Issue a SKU label, shoot a labelled item into ``inbox`` and ingest it.

    ``extra_photos`` non-label shots follow the label shot, which is the capture order the
    watcher relies on to group photos into one product.
    """
    response = client.post("/api/v1/skus/batches", json={"count": 1})
    assert response.status_code == 201, response.text
    code = response.json()["skus"][0]["code"]

    write_photo(
        inbox / "IMG_0001.jpg",
        qr_code=code,
        captured_at="2026:08:12 10:00:00",
        tint=_tint(code, -1),
    )
    for index in range(extra_photos):
        write_photo(
            inbox / f"IMG_{index + 2:04d}.jpg",
            captured_at=f"2026:08:12 10:00:{4 * (index + 1):02d}",
            tint=_tint(code, index),
        )

    scan = client.post("/api/v1/ingest/scan", json=None)
    assert scan.status_code == 200, scan.text

    with get_session_factory()() as session:
        product = session.scalar(select(Product).where(Product.sku_code == code))
        assert product is not None, "ingestion did not create the product"
        if notes is not None or product_code is not None:
            if notes is not None:
                product.notes = notes
            if product_code is not None:
                product.product_code = product_code
            session.commit()
        photo_ids = list(
            session.scalars(
                select(Photo.id).where(Photo.product_id == product.id).order_by(Photo.id)
            )
        )
        return SeededProduct(product_id=product.id, sku_code=code, photo_ids=photo_ids)


__all__ = ["SeededProduct", "seed_product"]
