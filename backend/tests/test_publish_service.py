"""The publisher's promises: exact call maths, one upload per photo, isolated failures.

Everything here runs offline: products are created by the real ingestion pipeline, photos go
to a ``LocalFakeStorage``, and eBay is the ``MockTransport`` in :mod:`ebay_factory`. The
assertions are about observable outcomes (ledger rows, R2 put counts, eBay request counts,
product status) rather than internal calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.db.base import session_scope
from app.db.enums import (
    OfferStatus,
    ProductStatus,
    PublishItemStatus,
    PublishRunStatus,
    PublishStage,
)
from app.models.ebay import ProductListing
from app.models.photo import Photo
from app.models.product import Product, ProductStatusHistory
from app.services.ebay import publisher
from app.services.storage.base import StorageError
from sqlalchemy import select

from ebay_factory import (
    INVENTORY_PATH,
    OFFER_PATH,
    PUBLISH_PATH,
    TOKEN_PATH,
    FakeEbay,
    make_client,
    make_settings,
    make_storage,
)
from publish_factory import ApprovedProduct, make_approved_products


@pytest.fixture
def runtime():
    """Settings + fake eBay + fake R2 for one test."""
    settings = make_settings()
    fake = FakeEbay()
    client = make_client(fake, settings)
    storage = make_storage()
    return settings, fake, client, storage


def _products(count: int, client, inbox: Path) -> list[ApprovedProduct]:
    return make_approved_products(client, inbox, count)


def _run_products(product_ids: list[int]) -> list[Product]:
    with session_scope() as db:
        return list(db.scalars(select(Product).where(Product.id.in_(product_ids))))


# --------------------------------------------------------------------------- #
# Call-efficiency maths
# --------------------------------------------------------------------------- #
def test_dry_run_of_thirty_products_costs_exactly_six_ebay_calls(client, inbox, runtime) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(30, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        estimate = publisher.estimate_publish(db, product_ids=product_ids, settings=settings)
        assert estimate.items == 30
        assert estimate.image_uploads == 30  # one active photo each, none uploaded yet
        assert estimate.inventory_calls == 2  # ⌈30/25⌉
        assert estimate.offer_calls == 2
        assert estimate.publish_calls == 2
        assert estimate.total_ebay_calls == 6

        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            dry_run=True,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.mode.value == "DRY_RUN"
        assert run.estimated_ebay_calls == 6
        assert run.actual_ebay_calls == 6
        assert run.status is PublishRunStatus.COMPLETED
        assert all(
            item.status is PublishItemStatus.SUCCESS for item in publisher.list_items(db, run.id)
        )

    # The whole point of a dry run: nothing left the process.
    assert fake.requests == []
    assert storage.upload_count == 0
    assert _run_products(product_ids)[0].status is ProductStatus.APPROVED


def test_estimate_scales_with_the_chunk_size(client, inbox, runtime) -> None:
    settings, _fake, _client, _storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        coarse = publisher.estimate_publish(db, product_ids=product_ids, settings=settings)
        assert coarse.total_ebay_calls == 3

    small_chunks = make_settings(ebay_bulk_chunk_size=2)
    with session_scope() as db:
        fine = publisher.estimate_publish(db, product_ids=product_ids, settings=small_chunks)
        # 3 items at 2 per call: 2 chunks per stage, 3 stages.
        assert fine.chunk_size == 2
        assert fine.total_ebay_calls == 6


# --------------------------------------------------------------------------- #
# The full three-stage run
# --------------------------------------------------------------------------- #
def test_live_run_publishes_every_product_and_uploads_each_photo_once(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.mode.value == "LIVE"
        assert run.status is PublishRunStatus.COMPLETED
        assert run.estimated_ebay_calls == 3
        assert run.actual_ebay_calls == 3

        items = publisher.list_items(db, run.id)
        assert [item.status for item in items] == [PublishItemStatus.SUCCESS] * 3
        assert all(item.stage is PublishStage.DONE for item in items)
        assert all(item.offer_id and item.listing_id for item in items)
        assert all(item.ebay_http_status == 200 for item in items)

        photos = list(db.scalars(select(Photo).where(Photo.product_id.in_(product_ids))))
        uploaded = [photo for photo in photos if photo.status.value == "UPLOADED"]
        assert len(uploaded) == 3
        assert all(photo.r2_url and photo.r2_key and photo.r2_uploaded_at for photo in uploaded)

        listings = list(
            db.scalars(select(ProductListing).where(ProductListing.product_id.in_(product_ids)))
        )
        assert len(listings) == 3
        assert all(listing.offer_status is OfferStatus.PUBLISHED for listing in listings)
        assert all(listing.ebay_listing_id for listing in listings)

        history = list(
            db.scalars(
                select(ProductStatusHistory)
                .where(ProductStatusHistory.product_id.in_(product_ids))
                .order_by(ProductStatusHistory.id)
            )
        )
        transitions = [(row.from_status.value, row.to_status.value) for row in history]
        assert ("APPROVED", "PUBLISHING") in transitions
        assert ("PUBLISHING", "PUBLISHED") in transitions

    for product in _run_products(product_ids):
        assert product.status is ProductStatus.PUBLISHED
        assert product.ebay_offer_id == f"OFFER-{product.sku_code}"
        assert product.ebay_listing_id == f"LISTING-OFFER-{product.sku_code}"
        assert product.published_at is not None
        assert product.ebay_marketplace_id == "EBAY_US"

    # One R2 put per photo, one chunk per stage, one token exchange.
    assert storage.upload_count == 3
    assert fake.count(INVENTORY_PATH) == 1
    assert fake.count(OFFER_PATH) == 1
    assert fake.count(PUBLISH_PATH) == 1
    assert fake.count(TOKEN_PATH) == 1


def test_live_run_sends_r2_urls_policies_and_a_fixed_price(client, inbox, runtime) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)

    with session_scope() as db:
        publisher.run_publish(
            db,
            product_ids=[approved[0].product_id],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )

    inventory_request = fake.bodies_for(INVENTORY_PATH)[0]["requests"][0]
    assert inventory_request["sku"] == approved[0].sku_code
    assert inventory_request["product"]["imageUrls"] == [
        f"https://fake-cdn.local/ebay/{approved[0].sku_code}/02.jpg"
    ]
    assert inventory_request["product"]["description"].startswith("Soft vintage tee")
    assert inventory_request["condition"] == "USED_GOOD"
    assert inventory_request["availability"]["shipToLocationAvailability"]["quantity"] == 1

    offer_request = fake.bodies_for(OFFER_PATH)[0]["requests"][0]
    assert offer_request["format"] == "FIXED_PRICE"
    assert offer_request["availableQuantity"] == 1
    assert offer_request["pricingSummary"]["price"] == {"value": "24.50", "currency": "USD"}
    # Env policies are used because nothing is cached yet.
    assert offer_request["listingPolicies"] == {
        "fulfillmentPolicyId": "ENV-FULFILLMENT",
        "paymentPolicyId": "ENV-PAYMENT",
        "returnPolicyId": "ENV-RETURN",
    }
    assert offer_request["merchantLocationKey"] == "default-location"


def test_rerun_skips_published_products_and_uploads_nothing(client, inbox, runtime) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        publisher.run_publish(
            db, product_ids=product_ids, settings=settings, storage=storage, client=ebay_client
        )
    uploads_after_first_run = storage.upload_count
    bulk_calls_after_first_run = fake.bulk_call_count()

    with session_scope() as db:
        second = publisher.run_publish(
            db, product_ids=product_ids, settings=settings, storage=storage, client=ebay_client
        )
        assert second.status is PublishRunStatus.COMPLETED
        assert second.estimated_ebay_calls == 0
        assert second.actual_ebay_calls == 0
        items = publisher.list_items(db, second.id)
        assert [item.status for item in items] == [PublishItemStatus.SKIPPED] * 3
        assert all(
            "Already published" in (item.ebay_errors or [{}])[0].get("message", "")
            for item in items
        )

    assert storage.upload_count == uploads_after_first_run
    assert fake.bulk_call_count() == bulk_calls_after_first_run


# --------------------------------------------------------------------------- #
# Partial failure isolation + retry (D12)
# --------------------------------------------------------------------------- #
def test_one_rejected_item_is_isolated_and_retried_alone(client, inbox, runtime) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]
    failing_id = approved[1].product_id
    fake.rejected_inventory_skus = {approved[1].sku_code}

    with session_scope() as db:
        run = publisher.run_publish(
            db, product_ids=product_ids, settings=settings, storage=storage, client=ebay_client
        )
        run_id = run.id
        assert run.status is PublishRunStatus.COMPLETED_WITH_ERRORS
        assert "1 of 3 item(s) failed." in (run.error_summary or "")

        items = {item.product_id: item for item in publisher.list_items(db, run_id)}
        rejected = items[failing_id]
        assert rejected.status is PublishItemStatus.FAILED
        # The stage that failed is recorded, with eBay's own error body verbatim.
        assert rejected.stage is PublishStage.INVENTORY_ITEM
        assert rejected.ebay_http_status == 400
        assert rejected.ebay_errors is not None
        assert rejected.ebay_errors[0]["errorId"] == 25002
        assert rejected.ebay_errors[0]["longMessage"].startswith("The item condition")

        others = [items[pid] for pid in product_ids if pid != failing_id]
        assert [item.status for item in others] == [PublishItemStatus.SUCCESS] * 2
        assert all(item.listing_id for item in others)

    products = {product.id: product for product in _run_products(product_ids)}
    assert products[failing_id].status is ProductStatus.PUBLISH_FAILED
    assert sum(1 for p in products.values() if p.status is ProductStatus.PUBLISHED) == 2

    # The batch was not aborted: one chunk call covered all three SKUs.
    assert fake.count(INVENTORY_PATH) == 1
    assert fake.count(OFFER_PATH) == 1
    assert fake.count(PUBLISH_PATH) == 1

    # Retry re-attempts only the failed product, and the eBay error stays on the first run.
    fake.rejected_inventory_skus.clear()
    with session_scope() as db:
        retry = publisher.retry_failed_run(
            db, run_id, settings=settings, storage=storage, client=ebay_client
        )
        assert retry.id != run_id
        assert retry.status is PublishRunStatus.COMPLETED
        retry_items = publisher.list_items(db, retry.id)
        assert [item.product_id for item in retry_items] == [failing_id]
        assert retry_items[0].status is PublishItemStatus.SUCCESS
        assert retry_items[0].listing_id == f"LISTING-OFFER-{approved[1].sku_code}"

        first_items = {item.product_id: item for item in publisher.list_items(db, run_id)}
        assert first_items[failing_id].status is PublishItemStatus.FAILED

    assert {p.id: p for p in _run_products(product_ids)}[
        failing_id
    ].status is ProductStatus.PUBLISHED
    # Photos were uploaded once, in the first run; the retry reused the cached URL.
    assert storage.upload_count == 3


def test_a_storage_failure_fails_only_that_product(client, inbox) -> None:
    class BrokenStorage:
        """Every upload fails, as a misconfigured bucket would."""

        name = "broken"

        def upload(self, local_path: Path, key: str, content_type: str) -> str:
            raise StorageError("bucket does not exist", code="R2_BUCKET_MISSING")

        def exists(self, key: str) -> bool:  # pragma: no cover - never reached
            return False

        def delete(self, key: str) -> None:  # pragma: no cover - never reached
            return None

        def public_url(self, key: str) -> str:  # pragma: no cover - never reached
            return f"https://cdn.example.com/{key}"

    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    approved = _products(1, client, inbox)

    with session_scope() as db:
        run = publisher.run_publish(
            db,
            product_ids=[approved[0].product_id],
            settings=settings,
            storage=BrokenStorage(),
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED_WITH_ERRORS
        item = publisher.list_items(db, run.id)[0]
        assert item.stage is PublishStage.IMAGE_UPLOAD
        assert item.status is PublishItemStatus.FAILED
        assert item.ebay_errors is not None
        assert item.ebay_errors[0]["code"] == "IMAGE_UPLOAD_FAILED"

    assert fake.bulk_call_count() == 0
    assert _run_products([approved[0].product_id])[0].status is ProductStatus.PUBLISH_FAILED


def test_publish_product_requires_an_approved_product(client, inbox) -> None:
    from app.core.exceptions import ConflictError, NotFoundError

    from product_factory import make_product

    drafted = make_product(client, inbox, extra_photos=1)

    with session_scope() as db:
        with pytest.raises(ConflictError) as excinfo:
            publisher.publish_product(db, drafted.product_id)
        assert excinfo.value.code == "INVALID_STATUS_TRANSITION"

        with pytest.raises(NotFoundError):
            publisher.publish_product(db, 999_999)


def test_plan_run_refuses_when_nothing_is_approved(client) -> None:
    from app.core.exceptions import ValidationAppError

    with session_scope() as db:
        with pytest.raises(ValidationAppError) as excinfo:
            publisher.plan_run(db, all_approved=True)

    assert excinfo.value.code == "NO_APPROVED_PRODUCTS"
