"""Bulk generation jobs: validation, per-product isolation and the budget stop.

Jobs are in-memory records around N ``generate_for_product`` calls, so what matters is that
one bad product never costs the others, that a spent budget stops the batch instead of
silently half-failing it, and that the registry cannot grow without bound.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.config import get_settings
from app.core.exceptions import NotFoundError, ValidationAppError
from app.db.base import get_session_factory
from app.db.enums import AiTrigger, ProductStatus
from app.models.ai import AiGeneration
from app.models.photo import Photo
from app.models.product import Product
from app.services import ai_job_service, ai_service
from app.services.ebay import taxonomy
from app.services.vision.fake import DEFAULT_PAYLOAD, FakeVisionProvider
from sqlalchemy import select

from ai_factory import seed_product
from ebay_factory import FakeEbay, make_client, make_settings


@pytest.fixture(autouse=True)
def clean_registry():
    """The registry is process-wide, so every test starts and ends empty."""
    ai_job_service.reset_jobs()
    yield
    ai_job_service.reset_jobs()


@pytest.fixture
def db():
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


def generations() -> list[AiGeneration]:
    with get_session_factory()() as session:
        return list(session.scalars(select(AiGeneration).order_by(AiGeneration.id)))


def remove_photos(product_id: int) -> None:
    with get_session_factory()() as session:
        for photo in session.scalars(select(Photo).where(Photo.product_id == product_id)):
            session.delete(photo)
        session.commit()


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def test_empty_selection_is_rejected(db) -> None:
    with pytest.raises(ValidationAppError) as excinfo:
        ai_job_service.create_job(db, [])

    assert excinfo.value.code == "NO_PRODUCTS_SELECTED"


def test_batch_size_is_capped(db) -> None:
    too_many = list(range(1, ai_service.MAX_JOB_PRODUCTS + 2))

    with pytest.raises(ValidationAppError) as excinfo:
        ai_job_service.create_job(db, too_many)

    assert excinfo.value.code == "TOO_MANY_PRODUCTS"
    assert excinfo.value.details == {
        "limit": ai_service.MAX_JOB_PRODUCTS,
        "requested": ai_service.MAX_JOB_PRODUCTS + 1,
    }


def test_duplicate_ids_are_collapsed(db, client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    job = ai_job_service.create_job(db, [seeded.product_id, seeded.product_id])

    assert job.product_ids == [seeded.product_id]
    assert job.status is ai_job_service.AiJobStatus.PENDING


def test_missing_products_are_named(db, client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    with pytest.raises(NotFoundError) as excinfo:
        ai_job_service.create_job(db, [seeded.product_id, 999_999])

    assert excinfo.value.details == {"missing_product_ids": [999_999]}
    assert ai_job_service.list_jobs() == []


def test_unknown_job_id_is_a_404() -> None:
    with pytest.raises(NotFoundError):
        ai_job_service.get_job("does-not-exist")


# --------------------------------------------------------------------------- #
# Execution
# --------------------------------------------------------------------------- #
def test_run_job_generates_every_product(db, client, inbox: Path) -> None:
    first = seed_product(client, inbox)
    second = seed_product(client, inbox)

    job = ai_job_service.create_job(db, [first.product_id, second.product_id])
    finished = ai_job_service.run_job(job.id)

    assert finished.status is ai_job_service.AiJobStatus.DONE
    assert finished.completed == 2
    assert finished.succeeded == 2
    assert finished.failed == 0
    assert finished.provider_calls == 4  # identify + draft for each of the two products
    assert finished.error_code is None
    assert finished.started_at is not None and finished.finished_at is not None
    assert [item.status for item in finished.items] == [ai_job_service.AiJobItemStatus.SUCCESS] * 2
    assert all(item.generation_id for item in finished.items)
    assert [row.triggered_by for row in generations()] == [AiTrigger.BULK, AiTrigger.BULK]


def test_run_job_reports_cache_hits_as_cached(db, client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    ai_job_service.run_job(ai_job_service.create_job(db, [seeded.product_id]).id)
    second_job = ai_job_service.run_job(ai_job_service.create_job(db, [seeded.product_id]).id)

    assert second_job.items[0].status is ai_job_service.AiJobItemStatus.CACHED
    assert second_job.provider_calls == 0
    assert second_job.status is ai_job_service.AiJobStatus.DONE
    assert len(generations()) == 1


def test_non_draft_products_are_rejected_without_a_model_call(db, client, inbox: Path) -> None:
    approved = seed_product(client, inbox)
    draft = seed_product(client, inbox)
    with get_session_factory()() as session:
        product = session.get(Product, approved.product_id)
        assert product is not None
        product.status = ProductStatus.APPROVED
        session.commit()

    job = ai_job_service.create_job(db, [approved.product_id, draft.product_id])
    finished = ai_job_service.run_job(job.id)

    assert finished.items[0].status is ai_job_service.AiJobItemStatus.ERROR
    assert finished.items[0].error_code == ai_job_service.ERROR_INVALID_STATUS
    assert finished.items[0].generation_id is None
    assert finished.items[1].status is ai_job_service.AiJobItemStatus.SUCCESS
    assert len(generations()) == 1
    assert finished.provider_calls == 2  # identify pre-pass + draft


def test_run_job_keeps_going_after_a_rejected_product(db, client, inbox: Path) -> None:
    broken = seed_product(client, inbox)
    healthy = seed_product(client, inbox)
    remove_photos(broken.product_id)

    job = ai_job_service.create_job(db, [broken.product_id, healthy.product_id])
    finished = ai_job_service.run_job(job.id)

    assert finished.items[0].status is ai_job_service.AiJobItemStatus.ERROR
    assert finished.items[0].error_code == "NO_PHOTOS"
    assert finished.items[0].generation_id is None
    assert finished.items[1].status is ai_job_service.AiJobItemStatus.SUCCESS
    # One product failed, so the job as a whole still finished rather than failed.
    assert finished.status is ai_job_service.AiJobStatus.DONE
    assert (finished.succeeded, finished.failed) == (1, 1)


def test_provider_failure_marks_the_item_and_keeps_going(db, client, inbox: Path) -> None:
    first = seed_product(client, inbox)
    second = seed_product(client, inbox)
    failing = FakeVisionProvider(get_settings(), error_attempts=99)

    job = ai_job_service.create_job(db, [first.product_id, second.product_id])
    finished = ai_job_service.run_job(job.id, provider=failing)

    assert [item.status for item in finished.items] == [ai_job_service.AiJobItemStatus.ERROR] * 2
    assert finished.items[0].error_code == "VISION_PROVIDER_ERROR"
    # The generation row is still the record of what happened, including its id.
    assert all(item.generation_id for item in finished.items)
    assert finished.status is ai_job_service.AiJobStatus.FAILED
    assert len(generations()) == 2


def test_exhausted_budget_stops_the_rest_of_the_job(db, client, inbox: Path) -> None:
    products = [seed_product(client, inbox) for _ in range(3)]
    limited = get_settings().model_copy(update={"gemini_daily_call_budget": 1})

    job = ai_job_service.create_job(db, [seeded.product_id for seeded in products])
    finished = ai_job_service.run_job(job.id, settings=limited)

    assert finished.items[0].status is ai_job_service.AiJobItemStatus.SUCCESS
    assert finished.items[1].status is ai_job_service.AiJobItemStatus.ERROR
    assert finished.items[1].error_code == "AI_BUDGET_EXCEEDED"
    # The remaining product is never attempted: no paid call, no generation row.
    assert finished.items[2].status is ai_job_service.AiJobItemStatus.PENDING
    assert finished.status is ai_job_service.AiJobStatus.FAILED
    assert finished.error_code == "AI_BUDGET_EXCEEDED"
    assert finished.completed == 2
    assert len(generations()) == 1


# --------------------------------------------------------------------------- #
# Registry
# --------------------------------------------------------------------------- #
def test_list_jobs_is_newest_first(db, client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)

    older = ai_job_service.create_job(db, [seeded.product_id])
    newer = ai_job_service.create_job(db, [seeded.product_id])

    assert [job.id for job in ai_job_service.list_jobs()] == [newer.id, older.id]


def test_registry_drops_the_oldest_finished_jobs(db, client, inbox: Path, monkeypatch) -> None:
    monkeypatch.setattr(ai_job_service, "MAX_RETAINED_JOBS", 2)
    seeded = seed_product(client, inbox)

    first = ai_job_service.create_job(db, [seeded.product_id])
    ai_job_service.run_job(first.id)
    second = ai_job_service.create_job(db, [seeded.product_id])
    ai_job_service.run_job(second.id)
    third = ai_job_service.create_job(db, [seeded.product_id])

    remaining = {job.id for job in ai_job_service.list_jobs()}
    assert remaining == {second.id, third.id}
    assert first.id not in remaining


def test_reset_jobs_empties_the_registry(db, client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    ai_job_service.create_job(db, [seeded.product_id])

    ai_job_service.reset_jobs()

    assert ai_job_service.list_jobs() == []


# --------------------------------------------------------------------------- #
# Session B: jobs pass the eBay client and count aux aspect-fill calls
# --------------------------------------------------------------------------- #
def test_job_grounds_categories_and_counts_aux_calls(db, client, inbox: Path) -> None:
    seeded = seed_product(client, inbox)
    settings = make_settings(
        ebay_marketplace_id="EBAY_GB",
        ebay_category_tree_id="3",
        ebay_default_currency="GBP",
    )
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    with get_session_factory()() as session:
        taxonomy.sync_categories(session, ebay_client, tree_id="3", settings=settings)
        session.commit()
    payload = {
        **DEFAULT_PAYLOAD,
        "brand": None,
        "item_specifics": [{"name": "Type", "value": "T-Shirt"}],
    }
    provider = FakeVisionProvider(payload=payload)

    job = ai_job_service.create_job(db, [seeded.product_id])
    finished = ai_job_service.run_job(
        job.id, provider=provider, settings=settings, ebay_client=ebay_client
    )

    assert finished.status is ai_job_service.AiJobStatus.DONE
    assert finished.items[0].status is ai_job_service.AiJobItemStatus.SUCCESS
    assert finished.items[0].provider_calls == 3  # identify pre-pass + draft + aspect fill
    assert finished.provider_calls == 3
    assert len(fake.suggestion_lookups) == 1
    with get_session_factory()() as session:
        product = session.get(Product, seeded.product_id)
        assert product is not None
        assert product.category_id == "15687"
        assert product.category_source == "ai"
        assert product.item_specifics.get("Brand") == "Nike"
        generation = session.scalar(select(AiGeneration).order_by(AiGeneration.id))
        assert generation is not None
        assert generation.aux_provider_calls == 2  # identify pre-pass + aspect fill
