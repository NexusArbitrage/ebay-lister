"""Service tests for :mod:`app.services.bin_service` — storage-bin put-away and shelf order.

The rules these tests exist to protect:

* **One canonical label.** Trim → upper-case → blank becomes ``None``, so ``" bin-a3 "`` and
  ``"BIN-A3"`` are the same shelf and whitespace-only rows are unassigned.
* **Natural shelf order that never crashes.** ``"A-2"`` before ``"A-10"``, and a mixed scheme
  (numeric-leading ``"3"`` beside alpha-leading ``"A-2"``) compares by tagged tokens instead of
  comparing ``int`` with ``str``; unassigned labels sort last.
* **All-or-nothing bulk put-away.** One unknown id raises ``404`` before anything changes, and
  a row already holding the canonical bin is reported unchanged (keeping its timestamp).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from app.core.exceptions import NotFoundError
from app.db.enums import ProductStatus, SkuStatus
from app.models.product import Product
from app.models.sku import Sku
from app.services import bin_service
from sqlalchemy.orm import Session

OLD = datetime(2020, 1, 1, 12, 0, tzinfo=UTC)


def _product(
    db: Session,
    *,
    sku: str,
    sequence: int,
    storage_bin: str | None = None,
    status: ProductStatus = ProductStatus.DRAFT,
) -> Product:
    """One product row with a bin label, as stored (no schema normalisation applied)."""
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=status,
        title=f"Item {sku}",
        description="A described item for the bin tests.",
        category_id="15687",
        price_cents=1_500,
        storage_bin=storage_bin,
    )
    db.add(product)
    db.flush()
    return product


# --------------------------------------------------------------------------- #
# Normalisation and natural order
# --------------------------------------------------------------------------- #
def test_bin_sort_key_is_natural_tagged_and_unassigned_last() -> None:
    labels = ["B-10", "A-2", "3", "b-2", "A-10", "", None, "   "]

    ordered = sorted(labels, key=bin_service.bin_sort_key)

    # Digit-leading "3" comes before alpha-leading "A-2" without a TypeError (tagged tokens),
    # numeric runs compare as numbers ("A-2" < "A-10"), case folds, and unassigned is last.
    assert ordered == ["3", "A-2", "A-10", "b-2", "B-10", "", None, "   "]
    assert bin_service.bin_sort_key("3") < bin_service.bin_sort_key("A-2")


def test_bin_sort_key_compares_whitespace_and_case_canonically() -> None:
    assert bin_service.bin_sort_key(" a-2 ") == bin_service.bin_sort_key("A-2")
    assert bin_service.bin_sort_key("   ") == bin_service.bin_sort_key(None)
    assert bin_service.bin_sort_key(None) > bin_service.bin_sort_key("ZZZ-99")


def test_list_bins_normalises_dedupes_and_sorts(db_session: Session) -> None:
    _product(db_session, sku="SKU-0001", sequence=1, storage_bin=" bin-10 ")
    _product(db_session, sku="SKU-0002", sequence=2, storage_bin="BIN-2")
    _product(db_session, sku="SKU-0003", sequence=3, storage_bin="bin-2")
    _product(db_session, sku="SKU-0004", sequence=4, storage_bin="A-1")
    _product(db_session, sku="SKU-0005", sequence=5, storage_bin="   ")
    _product(db_session, sku="SKU-0006", sequence=6, storage_bin=None)

    assert bin_service.list_bins(db_session) == ["A-1", "BIN-2", "BIN-10"]


# --------------------------------------------------------------------------- #
# Bulk put-away
# --------------------------------------------------------------------------- #
def test_assign_bin_normalises_bumps_once_and_reports_unchanged(db_session: Session) -> None:
    first = _product(db_session, sku="SKU-0001", sequence=1, storage_bin=" bin-a3 ")
    second = _product(db_session, sku="SKU-0002", sequence=2, storage_bin=None)
    third = _product(db_session, sku="SKU-0003", sequence=3, storage_bin="BIN-A3")
    first.updated_at = OLD
    second.updated_at = OLD
    third.updated_at = OLD
    db_session.flush()
    untouched_stamp = third.updated_at

    outcome = bin_service.assign_bin(
        db_session, [first.id, second.id, third.id, second.id], "  bin-a3 "
    )

    assert outcome.storage_bin == "BIN-A3"
    # `first` held a non-canonical label and `second` was empty; `third` already matched.
    assert outcome.updated_ids == (first.id, second.id)
    assert outcome.unchanged_ids == (third.id,)
    assert first.storage_bin == "BIN-A3"
    assert second.storage_bin == "BIN-A3"
    assert first.updated_at == second.updated_at
    assert third.updated_at == untouched_stamp

    # Clearing: explicit None empties every listed bin.
    cleared = bin_service.assign_bin(db_session, [first.id, third.id], None)
    assert cleared.storage_bin is None
    assert cleared.updated_ids == (first.id, third.id)
    assert first.storage_bin is None
    assert third.storage_bin is None


def test_assign_bin_is_all_or_nothing_and_touches_no_status(db_session: Session) -> None:
    product = _product(
        db_session,
        sku="SKU-0001",
        sequence=1,
        storage_bin="BIN-1",
        status=ProductStatus.PUBLISHED,
    )

    with pytest.raises(NotFoundError) as raised:
        bin_service.assign_bin(db_session, [product.id, 987_654], "BIN-9")

    assert raised.value.details["missing_ids"] == [987_654]
    assert product.storage_bin == "BIN-1"
    assert product.status is ProductStatus.PUBLISHED

    # Editable in every status — sold/ended/archived stock still sits on a shelf.
    sold = _product(
        db_session, sku="SKU-0002", sequence=2, storage_bin=None, status=ProductStatus.SOLD
    )
    outcome = bin_service.assign_bin(db_session, [sold.id], "BIN-SOLD")
    assert outcome.updated_ids == (sold.id,)
    assert sold.storage_bin == "BIN-SOLD"
    assert sold.status is ProductStatus.SOLD
