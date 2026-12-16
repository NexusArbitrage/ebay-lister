"""HTTP contract for ``/api/v1/publish/*``.

The app is the real one; only the two boundaries are swapped (``ebay_client_dependency`` →
``MockTransport``, ``object_storage_dependency`` → ``LocalFakeStorage``) plus
``settings_dependency`` so the run sees eBay credentials and policy ids. Everything else —
validation, chunking, the ledger, SQLite writes — is production code.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import (
    ebay_client_dependency,
    object_storage_dependency,
    settings_dependency,
)

from ebay_factory import (
    INVENTORY_PATH,
    OFFER_PATH,
    PUBLISH_PATH,
    FakeEbay,
    make_client,
    make_settings,
    make_storage,
)
from publish_factory import ApprovedProduct, make_approved_products

PUBLISH = "/api/v1/publish"
PRODUCTS = "/api/v1/products"


@pytest.fixture
def ebay(client) -> Iterator[tuple[FakeEbay, object]]:
    """Wire the app to the fakes and put the overrides back afterwards."""
    settings = make_settings()
    fake = FakeEbay()
    storage = make_storage()
    ebay_client = make_client(fake, settings)

    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    overrides[object_storage_dependency] = lambda: storage
    try:
        yield fake, storage
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)
        overrides.pop(object_storage_dependency, None)


def _approved(client, inbox, count: int) -> list[ApprovedProduct]:
    return make_approved_products(client, inbox, count)


# --------------------------------------------------------------------------- #
# Estimate
# --------------------------------------------------------------------------- #
def test_estimate_reports_one_call_per_stage(client, inbox, ebay) -> None:
    approved = _approved(client, inbox, 3)
    payload = {
        "product_ids": [product.product_id for product in approved],
        "all_approved": False,
    }

    response = client.post(f"{PUBLISH}/estimate", json=payload)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["items"] == 3
    assert body["image_uploads"] == 3
    assert body["inventory_calls"] == 1
    assert body["offer_calls"] == 1
    assert body["publish_calls"] == 1
    # Seeded settings link no campaign and default the ad rate to 0, so no ad calls are planned.
    assert body["ad_calls"] == 0
    assert body["total_ebay_calls"] == 3
    assert body["chunk_size"] == 25
    assert body["skipped"] == []


def test_estimate_requires_a_selection(client, ebay) -> None:
    response = client.post(f"{PUBLISH}/estimate", json={})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "NO_PRODUCTS_SELECTED"


# --------------------------------------------------------------------------- #
# Dry run
# --------------------------------------------------------------------------- #
def test_dry_run_returns_a_finished_ledger_and_touches_nothing(client, inbox, ebay) -> None:
    fake, storage = ebay
    approved = _approved(client, inbox, 2)

    response = client.post(
        f"{PUBLISH}/run",
        json={"all_approved": True, "dry_run": True, "wait": True},
    )

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["mode"] == "DRY_RUN"
    assert body["status"] == "COMPLETED"
    assert body["estimated_ebay_calls"] == body["actual_ebay_calls"] == 3
    assert body["counts"] == {
        "total": 2,
        "succeeded": 2,
        "failed": 0,
        "skipped": 0,
        "pending": 0,
    }
    assert fake.requests == []
    assert storage.upload_count == 0

    for product in approved:
        detail = client.get(f"{PRODUCTS}/{product.product_id}").json()
        assert detail["status"] == "APPROVED"


# --------------------------------------------------------------------------- #
# Live run, polling, history
# --------------------------------------------------------------------------- #
def test_live_run_is_planned_then_executed_in_the_background(client, inbox, ebay) -> None:
    fake, storage = ebay
    approved = _approved(client, inbox, 3)
    product_ids = [product.product_id for product in approved]

    started = client.post(f"{PUBLISH}/run", json={"product_ids": product_ids})
    assert started.status_code == 202, started.text
    run_id = started.json()["id"]

    # TestClient runs background tasks before returning, so the ledger is already final.
    detail = client.get(f"{PUBLISH}/runs/{run_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["mode"] == "LIVE"
    assert body["status"] == "COMPLETED"
    assert body["actual_ebay_calls"] == body["estimated_ebay_calls"] == 3
    assert len(body["items"]) == 3
    assert {item["status"] for item in body["items"]} == {"SUCCESS"}
    assert all(item["sku_code"] for item in body["items"])
    assert all(item["listing_id"] for item in body["items"])

    for product_id in product_ids:
        published = client.get(f"{PRODUCTS}/{product_id}").json()
        assert published["status"] == "PUBLISHED"
        assert published["ebay_listing_id"].startswith("LISTING-")

    history = client.get(f"{PUBLISH}/runs").json()
    assert history["total"] == 1
    assert history["items"][0]["counts"]["succeeded"] == 3

    items = client.get(f"{PUBLISH}/runs/{run_id}/items").json()
    assert [item["stage"] for item in items] == ["DONE", "DONE", "DONE"]
    assert storage.upload_count == 3
    assert fake.bulk_call_count() == 3


def test_retry_failed_refuses_a_clean_run(client, inbox, ebay) -> None:
    approved = _approved(client, inbox, 1)
    started = client.post(
        f"{PUBLISH}/run",
        json={"product_ids": [approved[0].product_id], "wait": True},
    )
    run_id = started.json()["id"]

    response = client.post(f"{PUBLISH}/runs/{run_id}/retry-failed", json={"wait": True})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "NO_FAILED_ITEMS"


def test_retry_failed_executes_the_retry_run_exactly_once(client, inbox, ebay) -> None:
    """The route plans, the background task executes — never both (the ledger would lie)."""
    fake, _storage = ebay
    approved = _approved(client, inbox, 3)
    product_ids = [product.product_id for product in approved]
    fake.rejected_inventory_skus = {approved[1].sku_code}

    first = client.post(f"{PUBLISH}/run", json={"product_ids": product_ids, "wait": True})
    assert first.status_code == 202, first.text
    first_run = first.json()
    assert first_run["counts"]["failed"] == 1
    assert fake.count(INVENTORY_PATH) == 1

    fake.rejected_inventory_skus.clear()
    retried = client.post(f"{PUBLISH}/runs/{first_run['id']}/retry-failed", json={"wait": True})

    assert retried.status_code == 202, retried.text
    body = retried.json()
    assert body["id"] != first_run["id"]
    assert body["status"] == "COMPLETED"
    assert body["counts"] == {
        "total": 1,
        "succeeded": 1,
        "failed": 0,
        "skipped": 0,
        "pending": 0,
    }
    # The ledger is the retry's own three calls — not 0 from a second, empty execution.
    assert body["actual_ebay_calls"] == body["estimated_ebay_calls"] == 3
    # One more call per stage: the retry was executed once.
    assert fake.count(INVENTORY_PATH) == 2
    assert fake.count(OFFER_PATH) == 2
    assert fake.count(PUBLISH_PATH) == 2


def test_run_not_found_is_a_404(client, ebay) -> None:
    response = client.get(f"{PUBLISH}/runs/424242")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


# --------------------------------------------------------------------------- #
# Single-product publish
# --------------------------------------------------------------------------- #
def test_a_review_batch_run_records_its_trigger(client, inbox, ebay) -> None:
    approved = _approved(client, inbox, 1)

    response = client.post(
        f"{PUBLISH}/run",
        json={
            "product_ids": [approved[0].product_id],
            "dry_run": True,
            "wait": True,
            "trigger": "REVIEW_BATCH",
        },
    )

    assert response.status_code == 202, response.text
    assert response.json()["request_filter"]["trigger"] == "REVIEW_BATCH"


def test_single_product_publish_uses_the_same_ledger(client, inbox, ebay) -> None:
    approved = _approved(client, inbox, 1)

    response = client.post(f"{PRODUCTS}/{approved[0].product_id}/publish?wait=true")

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["requested_product_count"] == 1
    assert body["status"] == "COMPLETED"
    assert body["items"][0]["status"] == "SUCCESS"

    published = client.get(f"{PRODUCTS}/{approved[0].product_id}").json()
    assert published["status"] == "PUBLISHED"
    assert published["ebay_offer_id"] == f"OFFER-{approved[0].sku_code}"


def test_single_product_publish_rejects_a_draft(client, inbox, ebay) -> None:
    from product_factory import make_product

    drafted = make_product(client, inbox, extra_photos=1)

    response = client.post(f"{PRODUCTS}/{drafted.product_id}/publish")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_STATUS_TRANSITION"
