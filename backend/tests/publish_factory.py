"""Approved products for the Step 6 tests, created the way production creates them.

One label sheet, one burst of photos (label first, then the item shot) and **one** ingestion
scan produces N real products with real files on disk — which is what the R2 upload stage
needs. The listing fields are then filled in and approved *through the API*, so a broken
``PATCH``/``approve`` contract shows up in the publish tests too.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.db.base import get_session_factory
from app.models.product import Product
from sqlalchemy import select

from photo_factory import write_photo
from product_factory import (
    DEFAULT_BRAND,
    DEFAULT_CATEGORY_ID,
    DEFAULT_CONDITION,
    DEFAULT_PRICE_CENTS,
    DEFAULT_TITLE,
)

PRODUCTS = "/api/v1/products"


@dataclass(frozen=True, slots=True)
class ApprovedProduct:
    """The minimum a publish assertion needs."""

    product_id: int
    sku_code: str


def _tint(code: str, index: int) -> int:
    """Per-SKU brightness shift so no two synthetic frames collide on SHA-256."""
    digits = int("".join(char for char in code if char.isdigit()) or "0")
    return -(((digits * 13 + index * 7) % 120) + 10)


def make_approved_products(
    client,
    inbox: Path,
    count: int,
    *,
    title: str = DEFAULT_TITLE,
    price_cents: int = DEFAULT_PRICE_CENTS,
    category_id: str = DEFAULT_CATEGORY_ID,
    description: str = "Soft vintage tee with a faded graphic. Measures 21in pit to pit.",
) -> list[ApprovedProduct]:
    """Create ``count`` approved products in a single ingestion run."""
    batch = client.post("/api/v1/skus/batches", json={"count": count})
    assert batch.status_code == 201, batch.text
    codes = [sku["code"] for sku in batch.json()["skus"]]

    for index, code in enumerate(codes):
        write_photo(
            inbox / f"IMG_{index * 2:04d}.jpg",
            qr_code=code,
            captured_at=f"2026:08:12 10:{index:02d}:00",
            tint=_tint(code, -1),
        )
        write_photo(
            inbox / f"IMG_{index * 2 + 1:04d}.jpg",
            captured_at=f"2026:08:12 10:{index:02d}:30",
            tint=_tint(code, 0),
        )

    scan = client.post("/api/v1/ingest/scan", json=None)
    assert scan.status_code == 200, scan.text

    with get_session_factory()() as session:
        rows = list(
            session.scalars(select(Product).where(Product.sku_code.in_(codes)).order_by(Product.id))
        )
        mapping = {product.sku_code: product.id for product in rows}
    assert len(mapping) == count, f"ingestion created {len(mapping)} of {count} products"

    approved: list[ApprovedProduct] = []
    for code in codes:
        product_id = mapping[code]
        patched = client.patch(
            f"{PRODUCTS}/{product_id}",
            json={
                "title": f"{title} {code}",
                "description": description,
                "price_cents": price_cents,
                "condition_code": DEFAULT_CONDITION,
                "category_id": category_id,
                "brand": DEFAULT_BRAND,
                "item_specifics": {"Type": "T-Shirt", "Size": "M"},
            },
        )
        assert patched.status_code == 200, patched.text
        approved_run = client.post(f"{PRODUCTS}/{product_id}/approve")
        assert approved_run.status_code == 200, approved_run.text
        approved.append(ApprovedProduct(product_id=product_id, sku_code=code))
    return approved


__all__ = ["ApprovedProduct", "make_approved_products"]
