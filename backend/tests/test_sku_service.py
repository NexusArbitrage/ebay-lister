"""SKU service: atomic allocation, batch lifecycle and void rules (plan D4).

SKU numbers are global state, so every test asserts on the codes it just created — never
on a hard-coded "next" number.
"""

from __future__ import annotations

import threading

import pytest
from app.core.exceptions import ConflictError, NotFoundError, ValidationAppError
from app.db.base import get_session_factory
from app.db.enums import SkuStatus
from app.models.product import Product
from app.models.sku import Sku, SkuSequence
from app.services import sku_service
from sqlalchemy import select


def _codes(batch) -> list[str]:
    return [sku.code for sku in sorted(batch.skus, key=lambda row: row.sequence_number)]


def test_create_batch_uses_the_seeded_sequence(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=3)
    db_session.commit()

    assert batch.prefix == "SKU"
    assert batch.layout == "avery_5160"
    assert batch.qr_size_mm == 25
    assert batch.include_text is True
    assert batch.pdf_path is None
    assert _codes(batch) == ["SKU-0001", "SKU-0002", "SKU-0003"]
    assert all(sku.status is SkuStatus.GENERATED for sku in batch.skus)
    assert all(sku.batch_id == batch.id for sku in batch.skus)


def test_second_batch_continues_the_sequence(db_session) -> None:
    sku_service.create_batch(db_session, count=2)
    db_session.commit()

    second = sku_service.create_batch(db_session, count=2)
    db_session.commit()

    assert _codes(second) == ["SKU-0003", "SKU-0004"]


def test_custom_prefix_is_auto_initialised(db_session) -> None:
    """A prefix with no counter row gets one on the fly (``BAG-0001`` …)."""
    batch = sku_service.create_batch(db_session, count=2, prefix="bag")
    db_session.commit()

    assert batch.prefix == "BAG"
    assert _codes(batch) == ["BAG-0001", "BAG-0002"]

    bag_sequence = db_session.execute(
        select(SkuSequence).where(SkuSequence.prefix == "BAG")
    ).scalar_one()
    assert bag_sequence.next_number == 3

    # The default counter is untouched by a custom prefix.
    default_sequence = db_session.execute(
        select(SkuSequence).where(SkuSequence.prefix == "SKU")
    ).scalar_one()
    assert default_sequence.next_number == 1


def test_padding_and_separator_overrides(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="PAD", padding=6, separator="_")
    db_session.commit()

    assert _codes(batch) == ["PAD_000001"]


def test_concurrent_batches_never_collide(migrated_db_path) -> None:
    """Two threads creating 25-code batches at once yield 50 unique sequential codes."""
    factory = get_session_factory()
    barrier = threading.Barrier(2)
    results: list[list[str]] = []
    errors: list[BaseException] = []
    guard = threading.Lock()

    def issue_batch() -> None:
        session = factory()
        try:
            barrier.wait(timeout=10)
            batch = sku_service.create_batch(session, count=25, prefix="RACE")
            session.commit()
            codes = [sku.code for sku in batch.skus]
            with guard:
                results.append(codes)
        except BaseException as exc:  # noqa: BLE001 - surfaced to the main thread
            with guard:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=issue_batch, daemon=True) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    codes = [code for batch_codes in results for code in batch_codes]
    assert len(codes) == 50
    assert len(set(codes)) == 50

    with factory() as session:
        numbers = sorted(
            session.execute(select(Sku.sequence_number).where(Sku.prefix == "RACE")).scalars()
        )
    assert numbers == list(range(1, 51))


def test_void_marks_generated_and_never_rewinds(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=2, prefix="VOIDT")
    db_session.commit()
    first, _second = sorted(batch.skus, key=lambda row: row.sequence_number)

    voided = sku_service.void_sku(db_session, first.code)
    db_session.commit()

    assert voided.status is SkuStatus.VOID
    assert voided.voided_at is not None

    # The counter keeps moving forward: a voided code is never handed out again.
    follow_up = sku_service.create_batch(db_session, count=1, prefix="VOIDT")
    db_session.commit()
    assert follow_up.skus[0].code == "VOIDT-0003"


def test_voiding_twice_keeps_the_original_timestamp(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="TWICE")
    db_session.commit()
    sku = batch.skus[0]

    first = sku_service.void_sku(db_session, sku.code)
    db_session.commit()
    stamped = first.voided_at
    second = sku_service.void_sku(db_session, sku.code)
    db_session.commit()

    assert second.status is SkuStatus.VOID
    assert second.voided_at == stamped


def test_voiding_an_assigned_sku_conflicts(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="ASG")
    db_session.commit()
    sku = batch.skus[0]
    sku.status = SkuStatus.ASSIGNED
    db_session.commit()

    with pytest.raises(ConflictError) as excinfo:
        sku_service.void_sku(db_session, sku.code)

    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "SKU_ASSIGNED"
    assert excinfo.value.details["code"] == sku.code


def test_void_unassigned_in_batch_only_touches_generated_codes(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=4, prefix="BULK")
    db_session.commit()
    skus = sorted(batch.skus, key=lambda row: row.sequence_number)
    skus[0].status = SkuStatus.ASSIGNED
    db_session.commit()

    voided = sku_service.void_unassigned_in_batch(db_session, batch.id)
    db_session.commit()

    assert [sku.code for sku in voided] == ["BULK-0002", "BULK-0003", "BULK-0004"]
    db_session.refresh(skus[0])
    assert skus[0].status is SkuStatus.ASSIGNED
    assert sku_service.void_unassigned_in_batch(db_session, batch.id) == []


def test_unknown_batch_and_sku_are_not_found(db_session) -> None:
    with pytest.raises(NotFoundError) as batch_error:
        sku_service.get_batch(db_session, 999_999)
    assert batch_error.value.code == "BATCH_NOT_FOUND"

    with pytest.raises(NotFoundError) as sku_error:
        sku_service.get_sku(db_session, "NOPE-0001")
    assert sku_error.value.code == "SKU_NOT_FOUND"


def test_invalid_batches_are_rejected(db_session) -> None:
    with pytest.raises(ValidationAppError):
        sku_service.create_batch(db_session, count=0)
    with pytest.raises(ValidationAppError):
        sku_service.create_batch(db_session, count=sku_service.MAX_COUNT + 1)
    with pytest.raises(ValidationAppError):
        sku_service.create_batch(db_session, count=1, prefix="bad prefix!")
    with pytest.raises(ValidationAppError):
        sku_service.create_batch(db_session, count=1, layout="avery_9999")
    with pytest.raises(ValidationAppError):
        sku_service.create_batch(db_session, count=1, qr_size_mm=200)


def test_rejected_batch_does_not_consume_numbers(db_session) -> None:
    """Validation happens before allocation, so a bad request leaves the counter alone."""
    with pytest.raises(ValidationAppError):
        sku_service.create_batch(db_session, count=1, layout="avery_9999")
    db_session.rollback()

    batch = sku_service.create_batch(db_session, count=1)
    db_session.commit()

    assert _codes(batch) == ["SKU-0001"]


def test_list_batches_is_paginated_newest_first(db_session) -> None:
    for index in range(3):
        sku_service.create_batch(db_session, count=1, label=f"sheet {index}")
    db_session.commit()

    first_page, total = sku_service.list_batches(db_session, page=1, page_size=2)
    second_page, _ = sku_service.list_batches(db_session, page=2, page_size=2)

    assert total == 3
    assert [batch.label for batch in first_page] == ["sheet 2", "sheet 1"]
    assert [batch.label for batch in second_page] == ["sheet 0"]


def test_list_skus_filters_by_status_query_and_batch(db_session) -> None:
    first = sku_service.create_batch(db_session, count=3, prefix="AAA")
    other = sku_service.create_batch(db_session, count=2, prefix="BBB")
    db_session.commit()
    sku_service.void_sku(db_session, "AAA-0002")
    db_session.commit()

    all_skus, total = sku_service.list_skus(db_session)
    assert total == 5
    assert [sku.code for sku in all_skus] == [
        "BBB-0002",
        "BBB-0001",
        "AAA-0003",
        "AAA-0002",
        "AAA-0001",
    ]

    voided, voided_total = sku_service.list_skus(db_session, status=SkuStatus.VOID)
    assert voided_total == 1
    assert voided[0].code == "AAA-0002"

    found, found_total = sku_service.list_skus(db_session, q="bbb-000")
    assert found_total == 2

    in_batch, batch_total = sku_service.list_skus(db_session, batch_id=first.id)
    assert batch_total == 3
    assert {sku.batch_id for sku in in_batch} == {first.id}
    assert other.id != first.id


def test_get_sku_returns_the_linked_product_summary(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=1, prefix="PROD")
    db_session.commit()
    sku = batch.skus[0]
    db_session.add(Product(sku_id=sku.id, sku_code=sku.code, title="Vintage brass lamp"))
    db_session.commit()

    loaded = sku_service.get_sku(db_session, sku.code.lower())

    assert loaded.code == sku.code
    assert loaded.product is not None
    assert loaded.product.title == "Vintage brass lamp"


def test_status_counts_include_every_status(db_session) -> None:
    batch = sku_service.create_batch(db_session, count=2, prefix="COUNT")
    db_session.commit()
    counts = sku_service.status_counts(list(batch.skus))

    assert counts == {
        SkuStatus.GENERATED: 2,
        SkuStatus.ASSIGNED: 0,
        SkuStatus.VOID: 0,
    }


def test_batch_page_count_uses_the_layout() -> None:
    assert sku_service.batch_page_count(30, "avery_5160") == 1
    assert sku_service.batch_page_count(31, "avery_5160") == 2
    assert sku_service.batch_page_count(25, "a4_3x8") == 2
    assert sku_service.batch_page_count(4, "thermal_50x25") == 4
