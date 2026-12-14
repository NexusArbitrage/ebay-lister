"""Products for the Step 5 (review queue) tests.

Every product here arrives the same way production creates one — a SKU label, real JPEGs in
the inbox, and a genuine ``POST /api/v1/ingest/scan``. That matters more in Step 5 than
anywhere else, because the tests assert on the *photo* fields ingestion owns
(``sort_index``, ``is_primary``, the ``EXCLUDED`` label shot), and hand-built ORM rows would
happily agree with a broken implementation.

:func:`make_product` then fills in the approvable listing fields *through the API*, so the
tests also pin the field names and the ``PATCH`` contract.
"""

from __future__ import annotations

from pathlib import Path

from ai_factory import SeededProduct, seed_product

#: A realistic, complete draft — the baseline every approval test starts from.
DEFAULT_TITLE = "Vintage 1994 Band Graphic T-Shirt"
DEFAULT_PRICE_CENTS = 2_450
DEFAULT_CONDITION = "USED_GOOD"
#: Men's T-Shirts. ``ebay_categories`` is empty until Step 6 syncs the taxonomy, which is
#: exactly the "Step 5 must work standalone" case the approval rule has to tolerate.
DEFAULT_CATEGORY_ID = "15687"
DEFAULT_BRAND = "Screen Stars"
#: A short, rule-clean description. Approval now validates copy, so every baseline draft needs
#: one; individual tests overwrite it when they are exercising a guardrail.
DEFAULT_DESCRIPTION = "Black cotton band tee with a printed graphic. Measures 21in pit to pit."

PRODUCTS = "/api/v1/products"


def make_product(
    client,
    inbox: Path,
    *,
    title: str = DEFAULT_TITLE,
    price_cents: int | None = DEFAULT_PRICE_CENTS,
    condition_code: str | None = DEFAULT_CONDITION,
    category_id: str | None = DEFAULT_CATEGORY_ID,
    brand: str | None = DEFAULT_BRAND,
    description: str | None = DEFAULT_DESCRIPTION,
    product_code: str | None = None,
    storage_bin: str | None = None,
    notes: str | None = None,
    extra_photos: int = 1,
    patch: dict[str, object] | None = None,
) -> SeededProduct:
    """Ingest a labelled product and give it the editable fields a reviewer would type.

    ``extra_photos`` counts the shots *after* the label photo, so ``extra_photos=1`` yields
    two rows: the excluded QR label and one listing photo.
    """
    seeded = seed_product(
        client, inbox, extra_photos=extra_photos, notes=notes, product_code=product_code
    )

    body: dict[str, object] = {
        "title": title,
        "price_cents": price_cents,
        "condition_code": condition_code,
        "category_id": category_id,
        "brand": brand,
        "description": description,
    }
    if storage_bin is not None:
        body["storage_bin"] = storage_bin
    if product_code is not None:
        body["product_code"] = product_code
    if patch:
        body.update(patch)

    response = client.patch(f"{PRODUCTS}/{seeded.product_id}", json=body)
    assert response.status_code == 200, response.text
    return seeded


def detail(client, product_id: int) -> dict:
    """The ``GET /products/{id}`` payload for assertions."""
    response = client.get(f"{PRODUCTS}/{product_id}")
    assert response.status_code == 200, response.text
    return response.json()


def active_photo_ids(client, product_id: int) -> list[int]:
    """Listing photo ids in their current order (label shot excluded)."""
    return [photo["id"] for photo in detail(client, product_id)["photos"]]


def label_photo_id(client, product_id: int) -> int:
    """The QR boundary shot that ingestion parked as ``EXCLUDED``."""
    for photo in detail(client, product_id)["excluded_photos"]:
        if photo["is_qr_boundary"]:
            return photo["id"]
    raise AssertionError("ingestion did not keep an excluded QR label photo")


__all__ = [
    "DEFAULT_BRAND",
    "DEFAULT_CATEGORY_ID",
    "DEFAULT_CONDITION",
    "DEFAULT_PRICE_CENTS",
    "DEFAULT_TITLE",
    "PRODUCTS",
    "active_photo_ids",
    "detail",
    "label_photo_id",
    "make_product",
]
