"""Promoted Listings post-publish stage — call maths, guardrails and the never-fatal promise.

The publisher's core invariant is ``estimated_ebay_calls == actual_ebay_calls``. These tests pin
that the optional ad stage is part of the estimate only when a campaign is linked, auto-advertise
is on and at least one item resolves to a 2%+ rate — and that no ad failure can ever fail a run
whose listings are already live.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from app.db.base import session_scope
from app.db.enums import AdStatus, ProductStatus, PublishItemStatus, PublishRunStatus
from app.models.ebay import ProductListing
from app.models.product import Product
from app.services import pricing, settings_service
from app.services.ebay import marketing, publisher
from sqlalchemy import select

from ebay_factory import (
    BULK_CREATE_ADS_SUFFIX,
    MARKETING_SCOPE,
    FakeEbay,
    campaign_row,
    make_client,
    make_settings,
    make_storage,
)
from publish_factory import ApprovedProduct, make_approved_products

PRODUCTS = "/api/v1/products"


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


def _link(db, *, campaign_id: str = "CAMPAIGN-1", auto: bool = True) -> None:
    document = {
        **marketing.default_promoted_listings(),
        "campaign_id": campaign_id,
        "marketplace_id": "EBAY_US",
        "auto_advertise": auto,
    }
    settings_service.set_value(
        db,
        marketing.PROMOTED_LISTINGS_KEY,
        document,
        description=marketing.PROMOTED_LISTINGS_DESCRIPTION,
    )


def _set_ad_rate(db, rate: float) -> None:
    settings_service.set_value(
        db,
        pricing.MARGIN_DEFAULTS_KEY,
        {**pricing.default_margin_defaults(), "ad_rate_percent": rate},
        description=pricing.MARGIN_DEFAULTS_DESCRIPTION,
    )


def _listings(product_ids: list[int]) -> list[ProductListing]:
    with session_scope() as db:
        return list(
            db.scalars(
                select(ProductListing).where(ProductListing.product_id.in_(product_ids))
            )
        )


def test_live_publish_creates_ads_when_a_campaign_is_linked_and_a_rate_resolves(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    fake.campaigns = [campaign_row("CAMPAIGN-1", marketplace_id="EBAY_US")]
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        _link(db)
        _set_ad_rate(db, 5.0)
        estimate = publisher.estimate_publish(
            db, product_ids=product_ids, settings=settings, client=ebay_client
        )
        assert estimate.ad_calls == 1  # ⌈3/25⌉
        assert estimate.total_ebay_calls == 4

        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED
        assert run.estimated_ebay_calls == 4
        assert run.actual_ebay_calls == 4
        summary = run.ad_summary
        assert summary is not None
        assert summary["status"] == "COMPLETED"
        assert summary["campaign_id"] == "CAMPAIGN-1"
        assert (summary["planned"], summary["promoted"], summary["failed"]) == (3, 3, 0)

    assert fake.count(BULK_CREATE_ADS_SUFFIX) == 1
    requests = fake.ad_create_bodies[0]["requests"]
    assert len(requests) == 3
    assert {entry["bidPercentage"] for entry in requests} == {"5.0"}
    assert {entry["inventoryReferenceType"] for entry in requests} == {"INVENTORY_ITEM"}

    listings = _listings(product_ids)
    assert len(listings) == 3
    assert all(listing.ad_status is AdStatus.ACTIVE for listing in listings)
    assert all((listing.ad_id or "").startswith("AD-") for listing in listings)
    assert all(listing.ad_rate_pct == 5.0 for listing in listings)


def test_seeded_defaults_spend_no_ad_calls_and_leave_the_summary_empty(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        estimate = publisher.estimate_publish(
            db, product_ids=product_ids, settings=settings, client=ebay_client
        )
        assert estimate.ad_calls == 0
        assert estimate.total_ebay_calls == 3
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.estimated_ebay_calls == run.actual_ebay_calls == 3
        assert run.ad_summary is None

    assert fake.marketing_count() == 0
    assert all(listing.ad_id is None for listing in _listings(product_ids))


def test_auto_advertise_off_skips_ads_and_keeps_the_ledger_exact(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        _link(db, auto=False)
        _set_ad_rate(db, 5.0)
        estimate = publisher.estimate_publish(
            db, product_ids=product_ids, settings=settings, client=ebay_client
        )
        assert estimate.ad_calls == 0
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.estimated_ebay_calls == run.actual_ebay_calls == 3
        assert run.ad_summary == {
            "status": "SKIPPED",
            "reason": "DISABLED",
            "planned": 3,
            "promoted": 0,
        }

    assert fake.marketing_count() == 0


def test_no_campaign_linked_skips_ads_with_not_linked(client, inbox, runtime) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        _set_ad_rate(db, 5.0)
        estimate = publisher.estimate_publish(
            db, product_ids=product_ids, settings=settings, client=ebay_client
        )
        assert estimate.ad_calls == 0
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.estimated_ebay_calls == run.actual_ebay_calls == 3
        assert run.ad_summary == {
            "status": "SKIPPED",
            "reason": "NOT_LINKED",
            "planned": 3,
            "promoted": 0,
        }

    assert fake.marketing_count() == 0


def test_a_rejected_ad_never_fails_the_publish_run(client, inbox, runtime) -> None:
    settings, fake, ebay_client, storage = runtime
    fake.campaigns = [campaign_row("CAMPAIGN-1", marketplace_id="EBAY_US")]
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]
    rejected = approved[0]
    fake.rejected_ad_skus = {rejected.sku_code}

    with session_scope() as db:
        _link(db)
        _set_ad_rate(db, 5.0)
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED
        assert run.estimated_ebay_calls == run.actual_ebay_calls == 4
        items = publisher.list_items(db, run.id)
        assert [item.status for item in items] == [PublishItemStatus.SUCCESS] * 3
        summary = run.ad_summary
        assert summary is not None
        assert summary["status"] == "PARTIAL"
        assert (summary["promoted"], summary["failed"]) == (2, 1)
        failed = [entry for entry in summary["results"] if "errors" in entry]
        assert [entry["sku_code"] for entry in failed] == [rejected.sku_code]
        assert failed[0]["errors"][0]["errorId"] == 35002

    for listing in _listings(product_ids):
        if listing.product_id == rejected.product_id:
            assert listing.ad_id is None
            assert listing.ad_status is None
        else:
            assert listing.ad_status is AdStatus.ACTIVE


def test_a_marketing_failure_is_recorded_but_never_fails_the_run(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    fake.marketing_failure_status = 400  # non-retryable, so the ledger stays exact
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        _link(db)
        _set_ad_rate(db, 5.0)
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED
        assert run.estimated_ebay_calls == run.actual_ebay_calls == 4
        summary = run.ad_summary
        assert summary is not None
        assert summary["status"] == "FAILED"
        assert (summary["promoted"], summary["failed"]) == (0, 3)

    statuses = {product.status for product in _run_products(product_ids)}
    assert statuses == {ProductStatus.PUBLISHED}
    assert all(listing.ad_id is None for listing in _listings(product_ids))


def _run_products(product_ids: list[int]) -> list[Product]:
    with session_scope() as db:
        return list(db.scalars(select(Product).where(Product.id.in_(product_ids))))


def test_a_token_without_the_marketing_scope_skips_the_ads_with_scope_missing(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    fake.token_rejects_marketing_scope = True
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        _link(db)
        _set_ad_rate(db, 5.0)
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED
        # The token exchange proved the marketing scope is missing, so the ad stage skips with
        # 0 marketing calls; the ledger flags the planned-but-unspent call honestly.
        assert run.actual_ebay_calls == 3
        assert run.estimated_ebay_calls == 4
        assert "Call ledger mismatch" in (run.error_summary or "")
        assert run.ad_summary == {
            "status": "SKIPPED",
            "reason": "SCOPE_MISSING",
            "planned": 3,
            "promoted": 0,
        }

    assert {product.status for product in _run_products(product_ids)} == {
        ProductStatus.PUBLISHED
    }
    assert fake.marketing_count() == 0
    first, marketing, core = fake.token_request_scopes
    assert MARKETING_SCOPE in first
    assert MARKETING_SCOPE in marketing
    assert MARKETING_SCOPE not in core


def test_dry_run_with_ads_simulates_the_call_and_touches_nothing(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]

    with session_scope() as db:
        _link(db)
        _set_ad_rate(db, 5.0)
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            dry_run=True,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.status is PublishRunStatus.COMPLETED
        assert run.estimated_ebay_calls == run.actual_ebay_calls == 4
        assert run.ad_summary == {"status": "DRY_RUN", "planned": 3, "promoted": 0}

    assert fake.requests == []
    assert storage.upload_count == 0
    assert {product.status for product in _run_products(product_ids)} == {ProductStatus.APPROVED}


def test_per_item_overrides_decide_the_rate_and_the_opt_out(
    client, inbox, runtime
) -> None:
    settings, fake, ebay_client, storage = runtime
    fake.campaigns = [campaign_row("CAMPAIGN-1", marketplace_id="EBAY_US")]
    approved = _products(3, client, inbox)
    product_ids = [product.product_id for product in approved]
    opted_out, overridden, _inherited = approved
    for product, rate in ((opted_out, 0.0), (overridden, 12.5)):
        patched = client.patch(
            f"{PRODUCTS}/{product.product_id}", json={"ad_rate_pct": rate}
        )
        assert patched.status_code == 200, patched.text

    with session_scope() as db:
        _link(db)
        _set_ad_rate(db, 5.0)
        estimate = publisher.estimate_publish(
            db, product_ids=product_ids, settings=settings, client=ebay_client
        )
        assert estimate.ad_calls == 1  # two promotable items still fit one chunk
        run = publisher.run_publish(
            db,
            product_ids=product_ids,
            settings=settings,
            storage=storage,
            client=ebay_client,
        )
        assert run.estimated_ebay_calls == run.actual_ebay_calls == 4
        summary = run.ad_summary
        assert summary is not None
        assert (summary["promoted"], summary["failed"]) == (2, 0)
        assert summary["skipped"] == [
            {
                "product_id": opted_out.product_id,
                "sku_code": opted_out.sku_code,
                "code": "RATE_ZERO",
            }
        ]

    entries = {
        entry["inventoryReferenceId"]: entry["bidPercentage"]
        for entry in fake.ad_create_bodies[0]["requests"]
    }
    assert entries == {
        overridden.sku_code: "12.5",
        _inherited.sku_code: "5.0",
    }



