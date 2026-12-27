"""The publisher's promises: exact call maths, one upload per photo, isolated failures.

Everything here runs offline: products are created by the real ingestion pipeline, photos go
to a ``LocalFakeStorage``, and eBay is the ``MockTransport`` in :mod:`ebay_factory`. The
assertions are about observable outcomes (ledger rows, R2 put counts, eBay request counts,
product status) rather than internal calls.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.core.exceptions import ConflictError
from app.db.base import session_scope, utcnow
from app.db.enums import (
    AspectCardinality,
    AspectMode,
    OfferStatus,
    ProductStatus,
    PublishItemStatus,
    PublishRunStatus,
    PublishStage,
)
from app.models.ebay import EbayCategoryAspect, ProductListing
from app.models.photo import Photo
from app.models.product import Product, ProductStatusHistory
from app.services import approval_service, inventory_service, settings_service
from app.services.ebay import mapper, postage, publisher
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
from product_factory import make_product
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


def test_publish_sends_ebays_spelling_for_a_selection_only_aspect(
    client, inbox, runtime
) -> None:
    """The category's cache is what turns a model's ``nike`` into eBay's ``Nike``."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)

    with session_scope() as db:
        product = db.get(Product, approved[0].product_id)
        assert product is not None
        product.brand = None
        product.item_specifics = {**product.item_specifics, "brand": "nike"}
        db.add(
            EbayCategoryAspect(
                category_tree_id="0",
                category_id="15687",
                aspect_name="Brand",
                is_required=True,
                aspect_mode=AspectMode.SELECTION_ONLY,
                cardinality=AspectCardinality.SINGLE,
                allowed_values=["Nike", "Adidas"],
            )
        )
        db.flush()

        run = publisher.run_publish(
            db,
            product_ids=[product.id],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED
        assert [item.status for item in publisher.list_items(db, run.id)] == [
            PublishItemStatus.SUCCESS
        ]

    body = fake.bodies_for(INVENTORY_PATH)[0]["requests"][0]
    aspects = body["product"]["aspects"]
    assert aspects["brand"] == ["Nike"]
    # The reviewer's own key is canonicalised; no duplicate ``Brand`` aspect is invented.
    assert "Brand" not in aspects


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


def test_a_product_postage_preset_repolicies_only_that_items_offer(
    client, inbox, runtime
) -> None:
    """Bulk publish resolves the account defaults once, then narrows fulfillment per item."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(2, client, inbox)

    with session_scope() as db:
        item = db.get(Product, approved[0].product_id)
        assert item is not None
        item.postage_preset = "large_letter"
        settings_service.set_value(
            db,
            postage.POSTAGE_PRESETS_KEY,
            {
                "default": "small_parcel",
                "presets": {
                    "large_letter": {
                        "label": "Large Letter",
                        "fulfillment_policy_id": "PRESET-LARGE",
                    }
                },
            },
        )

    with session_scope() as db:
        publisher.run_publish(
            db,
            product_ids=[product.product_id for product in approved],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )

    offers = {
        request["sku"]: request["listingPolicies"]
        for request in fake.bodies_for(OFFER_PATH)[0]["requests"]
    }
    assert offers[approved[0].sku_code] == {
        "fulfillmentPolicyId": "PRESET-LARGE",
        "paymentPolicyId": "ENV-PAYMENT",
        "returnPolicyId": "ENV-RETURN",
    }
    # The second item names no preset, so it keeps the account default.
    assert offers[approved[1].sku_code]["fulfillmentPolicyId"] == "ENV-FULFILLMENT"


def test_every_bulk_inventory_item_carries_a_sku_and_an_underscored_locale(client, inbox) -> None:
    """The eBay error 25733 guard: no item in ``requests`` may lack a SKU or a locale.

    ``bulkCreateOrReplaceInventoryItem`` fails the *whole* batch ("Valid SKU and locale
    information are required for all the InventoryItems in the request") when a single item
    is missing either one, so this asserts the full payload the fake eBay received — across
    both chunks — and the header that must stay hyphenated.
    """
    settings = make_settings(ebay_marketplace_id="EBAY_GB", ebay_bulk_chunk_size=2)
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    storage = make_storage()
    approved = _products(3, client, inbox)

    with session_scope() as db:
        run = publisher.run_publish(
            db,
            product_ids=[product.product_id for product in approved],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED

    bodies = fake.bodies_for(INVENTORY_PATH)
    assert len(bodies) == 2  # 3 items at 2 per call: the locale must survive chunking too.

    sent = [item for body in bodies for item in body["requests"]]
    assert [item["sku"] for item in sent] == [product.sku_code for product in approved]
    assert all(str(item["sku"]).strip() for item in sent)
    assert {item["locale"] for item in sent} == {"en_GB"}

    headers = {
        request.headers["content-language"]
        for request in fake.requests
        if request.url.path.endswith(INVENTORY_PATH)
    }
    assert headers == {"en-GB"}


def test_a_product_without_a_sku_fails_on_its_own_row_not_with_ebay(client, inbox, runtime) -> None:
    """A blank SKU is a local field-mapped failure; the other items still publish."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    victim = approved[1]

    with session_scope() as db:
        product = db.get(Product, victim.product_id)
        assert product is not None
        product.sku_code = "   "  # blank-but-not-empty: must never reach eBay as 25733
        db.flush()

        run = publisher.run_publish(
            db,
            product_ids=[entry.product_id for entry in approved],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        items = {item.product_id: item for item in publisher.list_items(db, run.id)}

    failed = items[victim.product_id]
    assert failed.status is PublishItemStatus.FAILED
    assert failed.stage is PublishStage.INVENTORY_ITEM
    assert (failed.ebay_errors or [{}])[0]["code"] == mapper.MISSING_SKU_CODE
    assert items[approved[0].product_id].status is PublishItemStatus.SUCCESS
    assert items[approved[2].product_id].status is PublishItemStatus.SUCCESS

    sent = [item for body in fake.bodies_for(INVENTORY_PATH) for item in body["requests"]]
    assert [item["sku"] for item in sent] == [approved[0].sku_code, approved[2].sku_code]
    assert all(item["locale"] for item in sent)


def test_a_padded_sku_is_trimmed_and_its_result_still_lands_on_the_right_item(
    client, inbox, runtime
) -> None:
    """The SKU is sent trimmed, so the per-item verdict must be matched on that same value."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)

    with session_scope() as db:
        product = db.get(Product, approved[0].product_id)
        assert product is not None
        product.sku_code = f"  {approved[0].sku_code}  "
        db.flush()

        run = publisher.run_publish(
            db,
            product_ids=[approved[0].product_id],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        items = publisher.list_items(db, run.id)

    assert [item.status for item in items] == [PublishItemStatus.SUCCESS]
    assert items[0].offer_id == f"OFFER-{approved[0].sku_code}"
    assert fake.bodies_for(INVENTORY_PATH)[0]["requests"][0]["sku"] == approved[0].sku_code
    assert fake.bodies_for(OFFER_PATH)[0]["requests"][0]["sku"] == approved[0].sku_code


def test_a_gb_marketplace_run_sends_gbp_prices_and_no_empty_location_key(client, inbox) -> None:
    """Every field eBay validates at ``bulk_create_offer`` time, as the GB marketplace wants it."""
    settings = make_settings(ebay_marketplace_id="EBAY_GB", ebay_merchant_location_key="")
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    approved = _products(1, client, inbox)

    with session_scope() as db:
        run = publisher.run_publish(
            db,
            product_ids=[approved[0].product_id],
            settings=settings,
            storage=make_storage(),
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED

    offer = fake.bodies_for(OFFER_PATH)[0]["requests"][0]
    assert offer["sku"] == approved[0].sku_code
    assert offer["marketplaceId"] == "EBAY_GB"
    assert offer["format"] == "FIXED_PRICE"
    assert offer["availableQuantity"] >= 1
    assert offer["categoryId"] == "15687"
    assert offer["listingDescription"].strip()
    # The product row stores USD; a GB offer sent in USD is a guaranteed HTTP 400.
    assert offer["pricingSummary"]["price"] == {"value": "24.50", "currency": "GBP"}
    assert offer["listingPolicies"] == {
        "fulfillmentPolicyId": "ENV-FULFILLMENT",
        "paymentPolicyId": "ENV-PAYMENT",
        "returnPolicyId": "ENV-RETURN",
    }
    # Nothing is configured, so the key is omitted rather than sent as "".
    assert "merchantLocationKey" not in offer


def test_a_rejected_offer_batch_stores_ebays_reason_and_keeps_the_ledger_honest(
    client, inbox, runtime
) -> None:
    """eBay rejected the whole ``bulk_create_offer`` call: the reason must reach the ledger."""
    settings, fake, ebay_client, storage = runtime
    fake.offer_failure_status = 400
    approved = _products(3, client, inbox)

    with session_scope() as db:
        run = publisher.run_publish(
            db,
            product_ids=[product.product_id for product in approved],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        items = publisher.list_items(db, run.id)

        assert run.status is PublishRunStatus.COMPLETED_WITH_ERRORS
        assert run.estimated_ebay_calls == 3
        # Inventory and offer were both spent; the publish stage was never reached.
        assert run.actual_ebay_calls == 2
        assert "estimated 3, actual 2" in (run.error_summary or "")

        assert [item.stage for item in items] == [PublishStage.OFFER] * 3
        assert [item.status for item in items] == [PublishItemStatus.FAILED] * 3
        # eBay's own error object is kept verbatim — errorId, message and parameters included.
        for item in items:
            error = (item.ebay_errors or [{}])[0]
            assert error["errorId"] == 25016
            assert error["inputRefIds"] == ["currency"]
            assert error["parameters"] == [{"name": "paramPath", "value": "USD"}]
            assert item.ebay_http_status == 400
            assert item.finished_at is not None

    assert fake.count(INVENTORY_PATH) == 1
    assert fake.count(OFFER_PATH) == 1
    assert fake.count(PUBLISH_PATH) == 0


def test_a_finished_run_is_never_executed_twice(client, inbox, runtime) -> None:
    """A second pass has nothing pending, so it would overwrite ``actual`` with 0."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(2, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        run = publisher.run_publish(
            db, product_ids=product_ids, settings=settings, storage=storage, client=ebay_client
        )
        assert run.actual_ebay_calls == 3
        calls_after_first_pass = fake.bulk_call_count()

        again = publisher.execute_run_in_session(
            db, run, settings=settings, storage=storage, client=ebay_client
        )

        assert again.status is PublishRunStatus.COMPLETED
        assert again.actual_ebay_calls == 3  # not clobbered with the second pass's 0
        assert "Call ledger mismatch" not in (again.error_summary or "")
        assert [item.status for item in publisher.list_items(db, again.id)] == [
            PublishItemStatus.SUCCESS
        ] * 2

    assert fake.bulk_call_count() == calls_after_first_pass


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


# --------------------------------------------------------------------------- #
# Concurrent runs: one active run at a time per product
# --------------------------------------------------------------------------- #
def test_plan_run_skips_products_already_queued_in_an_active_run(client, inbox, runtime) -> None:
    settings, _fake, _client, _storage = runtime
    approved = _products(3, client, inbox)
    ids = [product.product_id for product in approved]

    with session_scope() as db:
        first = publisher.plan_run(db, product_ids=ids[:2], settings=settings)
        db.flush()
        assert first.status is PublishRunStatus.PENDING

        # One overlapping product is skipped with a reason; the rest still plans.
        second = publisher.plan_run(
            db,
            product_ids=[ids[1], ids[2]],
            trigger="REVIEW_BATCH",
            settings=settings,
        )
        db.flush()
        assert second.request_filter is not None
        assert second.request_filter["product_ids"] == [ids[2]]
        assert second.request_filter["trigger"] == "REVIEW_BATCH"
        skipped = [
            item
            for item in publisher.list_items(db, second.id)
            if item.status is PublishItemStatus.SKIPPED
        ]
        assert [item.product_id for item in skipped] == [ids[1]]
        assert skipped[0].ebay_errors == [
            {
                "code": "SKIPPED",
                "message": f"Already queued in active publish run #{first.id}.",
            }
        ]

        # When nothing eligible remains, the request itself is a 409.
        with pytest.raises(ConflictError) as excinfo:
            publisher.plan_run(db, product_ids=[ids[1]], settings=settings)
        assert excinfo.value.code == "PUBLISH_RUN_IN_PROGRESS"
        assert excinfo.value.details == {"product_ids": [ids[1]], "run_ids": [first.id]}


def test_plan_run_ignores_items_an_active_run_already_skipped(client, inbox, runtime) -> None:
    settings, _fake, _client, _storage = runtime
    approved = _products(1, client, inbox)[0]
    draft = make_product(client, inbox, title="Draft queued while ineligible")

    with session_scope() as db:
        first = publisher.plan_run(
            db,
            product_ids=[approved.product_id, draft.product_id],
            settings=settings,
        )
        db.flush()
        assert first.requested_product_count == 1
        skipped = [
            item
            for item in publisher.list_items(db, first.id)
            if item.status is PublishItemStatus.SKIPPED
        ]
        assert [item.product_id for item in skipped] == [draft.product_id]

    # Approve the draft, then queue it while the first run is still active: its old SKIPPED
    # row must not block the new run.
    assert client.post(f"/api/v1/products/{draft.product_id}/approve").status_code == 200

    with session_scope() as db:
        second = publisher.plan_run(db, product_ids=[draft.product_id], settings=settings)
        db.flush()
        assert second.requested_product_count == 1
        items = publisher.list_items(db, second.id)
        assert [(item.product_id, item.status) for item in items] == [
            (draft.product_id, PublishItemStatus.PENDING)
        ]


# --------------------------------------------------------------------------- #
# Retrying a product whose offer eBay already has (error 25002)
# --------------------------------------------------------------------------- #
def test_a_retry_refreshes_the_offer_a_failed_publish_already_created(
    client, inbox, runtime
) -> None:
    """eBay keeps the offer when publishing fails, so the retry must reuse that offerId.

    ``bulkCreateOffer`` for the same SKU would answer ``25002`` ("Offer entity already
    exists"); updating the stored offer with the latest payload avoids the second create
    entirely — and the retry's ledger stays the same three calls.
    """
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)
    product_id = approved[0].product_id
    offer_id = f"OFFER-{approved[0].sku_code}"
    fake.rejected_publish_offer_ids = {offer_id}

    with session_scope() as db:
        first = publisher.run_publish(
            db, product_ids=[product_id], settings=settings, storage=storage, client=ebay_client
        )
        run_id = first.id
        item = publisher.list_items(db, run_id)[0]
        assert item.stage is PublishStage.PUBLISH
        assert item.status is PublishItemStatus.FAILED
        assert item.finished_at is not None
        # Saved before the publish stage ran, so the retry can find it again.
        assert item.offer_id == offer_id

    assert {product.id: product for product in _run_products([product_id])}[
        product_id
    ].ebay_offer_id == offer_id

    fake.rejected_publish_offer_ids.clear()
    with session_scope() as db:
        retry = publisher.retry_failed_run(
            db, run_id, settings=settings, storage=storage, client=ebay_client
        )
        retried = publisher.list_items(db, retry.id)[0]
        assert retry.status is PublishRunStatus.COMPLETED
        assert retry.actual_ebay_calls == retry.estimated_ebay_calls == 3
        assert retried.status is PublishItemStatus.SUCCESS
        assert retried.offer_id == offer_id
        assert retried.listing_id == f"LISTING-{offer_id}"

    # Exactly one create for that SKU (the first run); the retry updated it in place.
    assert fake.count(OFFER_PATH) == 1
    assert [row["offerId"] for row in fake.updated_offers] == [offer_id]
    assert fake.updated_offers[0]["categoryId"] == "15687"
    assert fake.count(PUBLISH_PATH) == 2
    assert {product.id: product for product in _run_products([product_id])}[
        product_id
    ].status is ProductStatus.PUBLISHED


def test_a_relist_clears_the_previous_listings_end_and_drift_flags(client, inbox, runtime) -> None:
    """Reopen → approve → publish re-uses the offer and drops the old end/drift/missing state.

    A relist reuses the offer id, so it also reuses the ledger row: leaving ``ended_at``,
    ``missing_on_ebay_at`` or ``drift_fields`` set would make a live listing look ended and
    drifted at the same time.
    """
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)
    product_id = approved[0].product_id
    offer_id = f"OFFER-{approved[0].sku_code}"

    with session_scope() as db:
        first = publisher.run_publish(
            db, product_ids=[product_id], settings=settings, storage=storage, client=ebay_client
        )
        assert first.status is PublishRunStatus.COMPLETED
        inventory_service.end_listing(db, product_id, client=ebay_client, settings=settings)

        # Leftovers a sync would have stamped on the listing that just ended.
        listing = db.scalar(
            select(ProductListing).where(ProductListing.product_id == product_id)
        )
        assert listing is not None
        listing.drift_fields = ["title"]
        listing.drift_detected_at = utcnow()
        listing.missing_on_ebay_at = utcnow()
        db.flush()
        assert db.get(Product, product_id).ended_at is not None

        inventory_service.reopen_listing(db, product_id, settings=settings)
        reopened = db.get(Product, product_id)
        assert reopened.status is ProductStatus.DRAFT
        assert reopened.ended_at is None
        assert reopened.ebay_offer_id == offer_id
        assert reopened.ebay_listing_id is None
        assert reopened.previous_listing_id == f"LISTING-{offer_id}"

        approval_service.approve_product(db, product_id)
        relist = publisher.run_publish(
            db, product_ids=[product_id], settings=settings, storage=storage, client=ebay_client
        )
        assert relist.status is PublishRunStatus.COMPLETED
        published = db.get(Product, product_id)
        assert published.status is ProductStatus.PUBLISHED
        assert published.ebay_offer_id == offer_id
        assert published.ebay_listing_id == f"LISTING-{offer_id}-2"
        assert published.previous_listing_id == f"LISTING-{offer_id}"
        assert published.ended_at is None

        relisted = db.scalar(
            select(ProductListing).where(ProductListing.product_id == product_id)
        )
        assert relisted.offer_status is OfferStatus.PUBLISHED
        assert relisted.ebay_listing_id == f"LISTING-{offer_id}-2"
        assert relisted.ended_at is None
        assert relisted.missing_on_ebay_at is None
        assert relisted.drift_fields is None
        assert relisted.drift_detected_at is None

    # One create for the first publish; the relist PUT the offer it already had.
    assert fake.count(OFFER_PATH) == 1
    assert [body["offerId"] for body in fake.updated_offers] == [offer_id]


def test_an_offer_ebay_already_has_is_found_by_sku_and_updated(client, inbox, runtime) -> None:
    """eBay created the offer but the id never reached us: the lookup is what recovers it."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)
    product_id = approved[0].product_id
    offer_id = f"OFFER-{approved[0].sku_code}"
    fake.duplicate_offer_skus = {approved[0].sku_code}
    fake.existing_offers = {approved[0].sku_code: offer_id}
    # eBay reports another marketplace's offer for the same SKU: it must be ignored.
    fake.extra_offer_rows = [
        {"offerId": "OFFER-GB", "sku": approved[0].sku_code, "marketplaceId": "EBAY_GB"}
    ]

    with session_scope() as db:
        run = publisher.run_publish(
            db, product_ids=[product_id], settings=settings, storage=storage, client=ebay_client
        )
        item = publisher.list_items(db, run.id)[0]
        # The item published instead of failing on 25002.
        assert run.status is PublishRunStatus.COMPLETED
        assert item.status is PublishItemStatus.SUCCESS
        assert item.offer_id == offer_id
        assert item.listing_id == f"LISTING-{offer_id}"

    # The lookup asked for this SKU on this marketplace, and the offer was updated, not replaced.
    assert fake.offer_lookups[0]["sku"] == approved[0].sku_code
    assert fake.offer_lookups[0]["marketplace_id"] == "EBAY_US"
    assert [row["offerId"] for row in fake.updated_offers] == [offer_id]
    assert fake.updated_offers[0]["sku"] == approved[0].sku_code
    assert {product.id: product for product in _run_products([product_id])}[
        product_id
    ].status is ProductStatus.PUBLISHED


def test_an_existing_offer_error_without_a_lookup_hit_stays_a_failure(
    client, inbox, runtime
) -> None:
    """A 25002 the lookup cannot resolve keeps eBay's own error — it is never "recovered"."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)
    product_id = approved[0].product_id
    fake.duplicate_offer_skus = {approved[0].sku_code}  # 25002, but eBay returns no offer

    with session_scope() as db:
        run = publisher.run_publish(
            db, product_ids=[product_id], settings=settings, storage=storage, client=ebay_client
        )
        item = publisher.list_items(db, run.id)[0]
        assert run.status is PublishRunStatus.COMPLETED_WITH_ERRORS
        assert item.stage is PublishStage.OFFER
        assert item.status is PublishItemStatus.FAILED
        assert (item.ebay_errors or [{}])[0]["errorId"] == 25002
        assert "already exists" in (item.ebay_errors or [{}])[0]["message"]
        assert item.offer_id is None

    assert fake.updated_offers == []
    assert fake.count(PUBLISH_PATH) == 0
    assert {product.id: product for product in _run_products([product_id])}[
        product_id
    ].status is ProductStatus.PUBLISH_FAILED


def test_a_25002_that_is_not_an_existing_offer_does_not_cost_a_lookup(
    client, inbox, runtime
) -> None:
    """``25002`` is also eBay's generic id, so only the "already exists" wording recovers."""
    settings, fake, ebay_client, storage = runtime
    approved = _products(1, client, inbox)
    fake.rejected_offer_skus = {approved[0].sku_code}  # 25002 "The item condition…"

    with session_scope() as db:
        run = publisher.run_publish(
            db,
            product_ids=[approved[0].product_id],
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        item = publisher.list_items(db, run.id)[0]
        assert item.status is PublishItemStatus.FAILED
        assert (item.ebay_errors or [{}])[0]["longMessage"].startswith("The item condition")

    assert fake.offer_lookups == []
    assert fake.updated_offers == []
