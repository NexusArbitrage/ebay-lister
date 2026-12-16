"""Stale stock end & recreate — the HTTP contract for ``/api/v1/inventory/refresh``.

The app is the real one; only the two boundaries are swapped (``ebay_client_dependency`` →
``MockTransport``, ``object_storage_dependency`` → ``LocalFakeStorage``) plus
``settings_dependency`` so the routes see eBay credentials and policy ids. The fake eBay runs in
strict withdraw-before-repricing mode, so a refresh that reprices before it withdraws is refused
with ``25109`` instead of quietly passing.

Every call-count assertion reads the fake's recorded requests, and the ordering assertions read
``fake.call_log`` — "withdraw, then PUT, then publish" is *proven*, not taken from the response.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta

import pytest
from app.api.deps import (
    ebay_client_dependency,
    object_storage_dependency,
    settings_dependency,
)
from app.db.base import session_scope, utcnow
from app.db.enums import (
    AdStatus,
    OfferStatus,
    PublishItemStatus,
    PublishRunMode,
    PublishRunStatus,
    PublishStage,
)
from app.models.dispatch import DispatchUnit
from app.models.ebay import ProductListing
from app.models.product import Product
from app.models.publish import PublishItem, PublishRun
from app.services import pricing, settings_service
from app.services.ebay import marketing
from sqlalchemy import select
from sqlalchemy.orm import Session

from ebay_factory import FakeEbay, campaign_row, make_client, make_settings, make_storage
from product_factory import make_product
from publish_factory import ApprovedProduct, make_approved_products

INVENTORY = "/api/v1/inventory"
ESTIMATE = f"{INVENTORY}/refresh/estimate"
REFRESH = f"{INVENTORY}/refresh"


def _install(client, settings: object) -> FakeEbay:
    """Wire the app to a strict fake eBay and yield the fake."""
    fake = FakeEbay()
    # A price-changing PUT on a live offer answers 25109, exactly as eBay does.
    fake.enforce_withdraw_before_repricing = True
    ebay_client = make_client(fake, settings)
    storage = make_storage()
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    overrides[object_storage_dependency] = lambda: storage
    return fake


def _uninstall(client) -> None:
    overrides = client.app.dependency_overrides
    overrides.pop(settings_dependency, None)
    overrides.pop(ebay_client_dependency, None)
    overrides.pop(object_storage_dependency, None)


@pytest.fixture
def ebay(client) -> Iterator[FakeEbay]:
    """The default ``EBAY_US`` account with a strict fake eBay."""
    fake = _install(client, make_settings())
    try:
        yield fake
    finally:
        _uninstall(client)


@pytest.fixture
def ebay_gb(client) -> Iterator[FakeEbay]:
    """An ``EBAY_GB`` account (and so ``GBP`` prices) with a strict fake eBay."""
    fake = _install(client, make_settings(ebay_marketplace_id="EBAY_GB"))
    try:
        yield fake
    finally:
        _uninstall(client)


def _published(client, inbox, count: int = 1) -> list[ApprovedProduct]:
    """Approve and really publish ``count`` products (so each one has a live offer)."""
    approved = make_approved_products(client, inbox, count)
    run = client.post("/api/v1/publish/run", json={"all_approved": True, "wait": True})
    assert run.status_code == 202, run.text
    assert run.json()["counts"]["succeeded"] == count, run.text
    return approved


def _item(client, product_id: int) -> dict:
    response = client.get(f"{INVENTORY}/{product_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _set_cost(client, product_id: int, cost_cents: int) -> None:
    """A local-only write: a COGS never reaches eBay, so it costs 0 calls."""
    response = client.patch(f"{INVENTORY}/{product_id}", json={"cost_cents": cost_cents})
    assert response.status_code == 200, response.text
    assert response.json()["ebay_calls"] == 0


def _age(days: int, product_id: int) -> None:
    """Move the listing's publish clock back ``days`` days (both mirrors)."""
    moment = utcnow() - timedelta(days=days)
    with session_scope() as db:
        product = db.get(Product, product_id)
        assert product is not None
        product.published_at = moment
        for listing in db.scalars(
            select(ProductListing).where(ProductListing.product_id == product_id)
        ):
            listing.listed_at = moment


def _listing(product_id: int) -> ProductListing:
    with session_scope() as db:
        return db.scalars(
            select(ProductListing).where(ProductListing.product_id == product_id)
        ).one()


def _link_campaign(db: Session, *, campaign_id: str = "CAMPAIGN-1") -> None:
    """Link a Promoted Listings campaign so the optional ad stage would run."""
    settings_service.set_value(
        db,
        marketing.PROMOTED_LISTINGS_KEY,
        {
            **marketing.default_promoted_listings(),
            "campaign_id": campaign_id,
            "marketplace_id": "EBAY_US",
            "auto_advertise": True,
        },
        description=marketing.PROMOTED_LISTINGS_DESCRIPTION,
    )
    db.commit()


def _call_index(fake: FakeEbay, *, method: str, suffix: str, after: int = 0) -> int:
    """Position of the first ``METHOD …suffix`` call in ``call_log`` (searching from ``after``)."""
    for index, entry in enumerate(fake.call_log):
        if index < after:
            continue
        verb, path = entry.split(" ", 1)
        if verb == method and path.endswith(suffix):
            return index
    raise AssertionError(f"no {method} call ending {suffix!r} in {fake.call_log}")


def _assert_withdraw_then_put_then_publish(fake: FakeEbay, offer_id: str) -> None:
    """The invariant: eBay refuses a live reprice, so withdraw < PUT < publish in call order."""
    withdraw_at = _call_index(fake, method="POST", suffix=f"/{offer_id}/withdraw")
    put_at = _call_index(fake, method="PUT", suffix=f"/offer/{offer_id}", after=withdraw_at)
    publish_at = _call_index(fake, method="POST", suffix="/bulk_publish_offer", after=put_at)
    assert withdraw_at < put_at < publish_at


# --------------------------------------------------------------------------- #
# Estimate (0 eBay calls)
# --------------------------------------------------------------------------- #
def test_estimate_costs_zero_calls_and_prices_the_batch(client, inbox, ebay) -> None:
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id = approved[0].product_id
    _set_cost(client, product_id, 800)
    before = len(fake.requests)

    response = client.post(
        ESTIMATE,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": 25},
    )

    assert response.status_code == 200, response.text
    assert len(fake.requests) == before  # 0 eBay calls: nothing left the process
    body = response.json()
    assert body["eligible"] == 1
    assert body["skipped"] == 0
    assert body["withdraw_calls"] == 1
    assert body["update_calls"] == 1
    assert body["publish_calls"] == 1
    assert body["ebay_calls"] == 3
    assert body["ad_calls"] == 0
    item = body["items"][0]
    assert item["eligible"] is True
    assert item["needs_withdraw"] is True
    assert item["needs_update"] is True
    assert item["current_price_cents"] == 2_450
    assert item["price_cents"] == 2_205
    assert item["floor_price_cents"] == pricing.minimum_price_for_margin(25.0, cost_cents=800)
    assert item["calls"] == 2


def test_two_items_pool_the_publish_call(client, inbox, ebay) -> None:
    """``withdraw + update + ⌈N/25⌉ publish``: two items cost 2 + 2 + 1 = 5, not 6."""
    fake = ebay
    approved = _published(client, inbox, 2)
    product_ids = [product.product_id for product in approved]
    for product_id in product_ids:
        _set_cost(client, product_id, 800)

    estimate = client.post(
        ESTIMATE, json={"product_ids": product_ids, "markdown_pct": 10}
    ).json()
    assert estimate["withdraw_calls"] == 2
    assert estimate["update_calls"] == 2
    assert estimate["publish_calls"] == 1
    assert estimate["ebay_calls"] == 5

    response = client.post(REFRESH, json={"product_ids": product_ids, "markdown_pct": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 2
    assert body["failed"] == 0
    assert body["ebay_calls"] == estimate["ebay_calls"]  # estimate == actual, proven by the meter
    # Initial publish + one pooled republish: the chunk count is ⌈N/25⌉, not N.
    assert len(fake.bodies_for("/bulk_publish_offer")) == 2


# --------------------------------------------------------------------------- #
# The strict withdraw → PUT → publish order (EBAY_GB / GBP)
# --------------------------------------------------------------------------- #
def test_refresh_withdraws_reprices_and_republishes_the_same_offer_on_ebay_gb(
    client, inbox, ebay_gb
) -> None:
    fake = ebay_gb
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    offer_id = f"OFFER-{sku}"
    first_listing_id = f"LISTING-{offer_id}"
    _set_cost(client, product_id, 800)

    response = client.post(
        REFRESH,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": 0},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 1
    assert body["failed"] == 0
    assert body["skipped"] == 0
    assert body["ebay_calls"] == 3  # withdraw + PUT + publish
    row = body["rows"][0]
    assert row["outcome"] == "REFRESHED"
    assert row["listing_id"] == f"LISTING-{offer_id}-2"
    assert row["previous_listing_id"] == first_listing_id
    assert row["price_cents"] == 2_205
    assert row["refresh_count"] == 1

    # The strict fake refused nothing: the withdraw came before the reprice, and the offer was
    # not live when it was PUT (a live one would have answered 25109).
    assert fake.rejected_offer_updates == []
    assert fake.withdrawn_offers.count(offer_id) == 1
    _assert_withdraw_then_put_then_publish(fake, offer_id)
    put = [entry for entry in fake.updated_offers if entry["offerId"] == offer_id][-1]
    assert put["marketplaceId"] == "EBAY_GB"
    assert put["pricingSummary"]["price"] == {"value": "22.05", "currency": "GBP"}

    # Same offer reused, listing row updated in place: no second offer, no second listing row.
    item = _item(client, product_id)
    assert item["ebay_offer_id"] == offer_id
    assert item["ebay_listing_id"] == f"LISTING-{offer_id}-2"
    assert item["previous_listing_id"] == first_listing_id
    assert item["state"] == "LIVE"
    assert item["status"] == "PUBLISHED"
    assert item["offer_status"] == "PUBLISHED"
    assert item["price_cents"] == 2_205
    assert item["refresh_count"] == 1
    assert item["refreshed_at"] is not None
    assert item["refresh_pending"] is False
    listing = _listing(product_id)
    assert listing.ebay_offer_id == offer_id
    assert listing.ebay_listing_id == f"LISTING-{offer_id}-2"
    with session_scope() as db:
        rows = list(
            db.scalars(select(ProductListing).where(ProductListing.product_id == product_id))
        )
    assert len(rows) == 1  # the offer was reused, so the listing row was updated in place


def test_a_refresh_without_a_price_change_skips_the_put(client, inbox, ebay) -> None:
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    _set_cost(client, product_id, 800)
    puts_before = len(fake.updated_offers)
    calls_before = len(fake.requests)

    response = client.post(REFRESH, json={"product_ids": [product_id]})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 1
    assert body["ebay_calls"] == 2  # withdraw + publish; the price did not change, so no PUT
    assert len(fake.requests) - calls_before == 2
    assert len(fake.updated_offers) == puts_before
    row = body["rows"][0]
    assert row["price_cents"] == 2_450
    assert row["listing_id"] == f"LISTING-OFFER-{sku}-2"
    assert _item(client, product_id)["price_cents"] == 2_450


# --------------------------------------------------------------------------- #
# Markdown and the margin floor
# --------------------------------------------------------------------------- #
def test_a_price_already_below_the_floor_is_never_raised(client, inbox, ebay) -> None:
    """Below the target-margin floor: no markdown, no PUT, relist at today's price, flag it."""
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    _set_cost(client, product_id, 2_400)  # break-even is far above the £24.50 asking price
    puts_before = len(fake.updated_offers)

    estimate = client.post(
        ESTIMATE,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": 0},
    ).json()
    planned = estimate["items"][0]
    assert planned["eligible"] is True
    assert planned["below_floor"] is True
    assert planned["needs_update"] is False
    assert planned["calls"] == 1  # withdraw only
    assert planned["price_cents"] == 2_450  # unchanged: no markdown and no raise
    assert planned["warnings"] == ["BELOW_FLOOR"]
    assert planned["floor_price_cents"] is not None and planned["floor_price_cents"] > 2_450
    assert estimate["update_calls"] == 0
    assert estimate["ebay_calls"] == 2  # withdraw + publish

    response = client.post(
        REFRESH,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": 0},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    row = body["rows"][0]
    assert row["outcome"] == "REFRESHED"
    assert row["below_floor"] is True
    assert row["warnings"] == ["BELOW_FLOOR"]
    assert row["price_cents"] == 2_450
    assert body["ebay_calls"] == 2  # withdraw + publish; the PUT is skipped
    assert len(fake.updated_offers) == puts_before
    item = _item(client, product_id)
    assert item["price_cents"] == 2_450
    assert item["ebay_listing_id"] == f"LISTING-OFFER-{sku}-2"
    assert item["state"] == "LIVE"


def test_markdown_stops_at_the_margin_floor(client, inbox, ebay) -> None:
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    _set_cost(client, product_id, 800)
    # Raise the asking price so a 60% markdown would cross a 45% target-margin floor.
    raised = client.patch(f"{INVENTORY}/{product_id}", json={"price_cents": 3_000})
    assert raised.status_code == 200, raised.text
    floor = pricing.minimum_price_for_margin(45.0, cost_cents=800)
    assert floor is not None and 1_200 < floor < 3_000

    response = client.post(
        REFRESH,
        json={"product_ids": [product_id], "markdown_pct": 60, "min_margin_pct": 45},
    )

    assert response.status_code == 200, response.text
    row = response.json()["rows"][0]
    assert row["price_cents"] == floor
    assert row["floor_price_cents"] == floor
    assert row["below_floor"] is False
    assert _item(client, product_id)["price_cents"] == floor
    put = [entry for entry in fake.updated_offers if entry["offerId"] == f"OFFER-{sku}"][-1]
    assert put["pricingSummary"]["price"]["value"] == f"{floor // 100}.{floor % 100:02d}"


def test_a_listing_without_a_cost_recreates_at_its_current_price(client, inbox, ebay) -> None:
    """No COGS: a plain recreate (markdown 0) needs no cost and sends no PUT, floor or not."""
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    assert _item(client, product_id)["cost_cents"] is None
    puts_before = len(fake.updated_offers)

    estimate = client.post(
        ESTIMATE,
        json={"product_ids": [product_id], "markdown_pct": 0, "min_margin_pct": 45},
    )

    assert estimate.status_code == 200, estimate.text
    planned = estimate.json()["items"][0]
    assert planned["eligible"] is True
    assert planned["code"] is None
    assert planned["price_cents"] == 2_450
    assert planned["floor_price_cents"] is None  # no markdown, so no floor is priced
    assert planned["below_floor"] is False
    assert planned["needs_update"] is False
    assert planned["calls"] == 1  # withdraw only
    assert estimate.json()["ebay_calls"] == 2  # withdraw + publish
    assert estimate.json()["min_margin_pct"] == 45.0

    response = client.post(
        REFRESH,
        json={"product_ids": [product_id], "markdown_pct": 0, "min_margin_pct": 45},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 1
    assert body["skipped"] == 0
    assert body["ebay_calls"] == 2  # withdraw + publish; the price never changed
    row = body["rows"][0]
    assert row["outcome"] == "REFRESHED"
    assert row["price_cents"] == 2_450
    assert row["floor_price_cents"] is None
    assert row["below_floor"] is False
    assert row["listing_id"] == f"LISTING-OFFER-{sku}-2"
    assert len(fake.updated_offers) == puts_before
    assert _item(client, product_id)["cost_cents"] is None  # still no COGS on record

    # The first field name is still accepted for callers that used it.
    legacy = client.post(ESTIMATE, json={"product_ids": [product_id], "target_margin_pct": 35})
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["min_margin_pct"] == 35.0
    assert legacy.json()["items"][0]["eligible"] is True


def test_a_markdown_without_a_floor_does_not_need_a_cost(client, inbox, ebay) -> None:
    """markdown 10%, min_margin_pct null: the price is cut, no floor is priced, no COGS needed."""
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    assert _item(client, product_id)["cost_cents"] is None

    estimate = client.post(
        ESTIMATE,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": None},
    )
    assert estimate.status_code == 200, estimate.text
    planned = estimate.json()["items"][0]
    assert planned["eligible"] is True
    assert planned["floor_price_cents"] is None
    assert planned["needs_update"] is True
    assert planned["price_cents"] == 2_205
    assert planned["warnings"] == []

    response = client.post(
        REFRESH,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": None},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 3  # withdraw + PUT + publish
    row = body["rows"][0]
    assert row["outcome"] == "REFRESHED"
    assert row["price_cents"] == 2_205
    assert row["floor_price_cents"] is None
    assert _item(client, product_id)["price_cents"] == 2_205
    _assert_withdraw_then_put_then_publish(fake, f"OFFER-{sku}")


def test_no_cost_is_only_required_for_a_markdown_with_a_margin_floor(client, inbox, ebay) -> None:
    """``NO_COST`` fires only when cost is NULL **and** markdown > 0 **and** a floor is set."""
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id = approved[0].product_id
    assert _item(client, product_id)["cost_cents"] is None
    before = len(fake.requests)

    with_floor = client.post(
        ESTIMATE,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": 25},
    )
    assert with_floor.status_code == 200, with_floor.text
    planned = with_floor.json()["items"][0]
    assert planned["eligible"] is False
    assert planned["code"] == "NO_COST"
    assert planned["floor_price_cents"] is None
    assert with_floor.json()["ebay_calls"] == 0

    # A floor of 0 ("never below break-even") is still a floor, so it also needs a cost.
    break_even = client.post(
        ESTIMATE, json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": 0}
    ).json()["items"][0]
    assert break_even["code"] == "NO_COST"

    # Same markdown with no floor: eligible, priced off the markdown alone.
    no_floor = client.post(
        ESTIMATE, json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": None}
    ).json()["items"][0]
    assert no_floor["eligible"] is True
    assert no_floor["floor_price_cents"] is None
    assert no_floor["price_cents"] == 2_205

    # A floor with no markdown: unused, so still eligible at today's price.
    no_markdown = client.post(
        ESTIMATE,
        json={"product_ids": [product_id], "markdown_pct": 0, "min_margin_pct": 25},
    ).json()["items"][0]
    assert no_markdown["eligible"] is True
    assert no_markdown["floor_price_cents"] is None
    assert no_markdown["price_cents"] == 2_450

    refused = client.post(
        REFRESH,
        json={"product_ids": [product_id], "markdown_pct": 10, "min_margin_pct": 25},
    )
    assert refused.status_code == 200, refused.text
    body = refused.json()
    assert body["refreshed"] == 0
    assert body["skipped"] == 1
    assert body["rows"][0]["outcome"] == "SKIPPED"
    assert body["rows"][0]["code"] == "NO_COST"
    assert body["ebay_calls"] == 0
    assert len(fake.requests) == before  # not one call fired across estimate + execute


# --------------------------------------------------------------------------- #
# Crash safety and resume
# --------------------------------------------------------------------------- #
def test_a_failed_republish_ends_the_listing_and_the_next_refresh_resumes_at_stage_two(
    client, inbox, ebay
) -> None:
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    offer_id = f"OFFER-{sku}"
    _set_cost(client, product_id, 800)
    fake.rejected_publish_offer_ids.add(offer_id)

    first = client.post(REFRESH, json={"product_ids": [product_id], "markdown_pct": 10})

    assert first.status_code == 200, first.text
    body = first.json()
    assert body["refreshed"] == 0
    assert body["failed"] == 1
    row = body["rows"][0]
    assert row["outcome"] == "FAILED"
    assert row["code"] == "PUBLISH_FAILED"
    assert body["ebay_calls"] == 3  # withdraw + PUT + the refused publish

    # Post-withdraw failure → ENDED, offer kept, dead listing id cleared, resumable.
    item = _item(client, product_id)
    assert item["status"] == "ENDED"
    assert item["offer_status"] == "CREATED"
    assert item["refresh_pending"] is True
    assert item["ebay_offer_id"] == offer_id
    assert item["ebay_listing_id"] is None
    assert item["previous_listing_id"] == f"LISTING-{offer_id}"
    assert item["price_cents"] == 2_205  # the PUT was accepted before the publish failed

    # The estimate re-plans the stranded row at Stage 2 only: no withdraw, no PUT (same price).
    fake.rejected_publish_offer_ids.clear()
    estimate = client.post(ESTIMATE, json={"product_ids": [product_id]}).json()
    planned = estimate["items"][0]
    assert planned["eligible"] is True
    assert planned["needs_withdraw"] is False
    assert planned["needs_update"] is False
    assert estimate["withdraw_calls"] == 0
    assert estimate["publish_calls"] == 1
    assert estimate["ebay_calls"] == 1

    second = client.post(REFRESH, json={"product_ids": [product_id]})

    assert second.status_code == 200, second.text
    resumed = second.json()
    assert resumed["refreshed"] == 1
    assert resumed["failed"] == 0
    assert resumed["ebay_calls"] == 1  # publish only — the withdraw already happened
    assert fake.withdrawn_offers.count(offer_id) == 1
    assert resumed["rows"][0]["listing_id"] == f"LISTING-{offer_id}-2"

    after = _item(client, product_id)
    assert after["status"] == "PUBLISHED"
    assert after["state"] == "LIVE"
    assert after["offer_status"] == "PUBLISHED"
    assert after["refresh_pending"] is False
    assert after["ebay_listing_id"] == f"LISTING-{offer_id}-2"
    assert after["refresh_count"] == 1
    assert after["price_cents"] == 2_205


def test_a_run_that_crashed_after_the_withdraw_resumes_at_stage_two(client, inbox, ebay) -> None:
    """A crash between Stage 1 and Stage 3 leaves status PUBLISHED + offer CREATED → resume."""
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    offer_id = f"OFFER-{sku}"
    _set_cost(client, product_id, 800)
    # Stage 1 committed on our side, then the process died before Stage 2/3 ran.
    with session_scope() as db:
        product = db.get(Product, product_id)
        listing = db.scalars(
            select(ProductListing).where(ProductListing.product_id == product_id)
        ).one()
        product.ebay_listing_id = None
        product.previous_listing_id = f"LISTING-{offer_id}"
        listing.offer_status = OfferStatus.CREATED
        listing.ebay_listing_id = None
    fake.live_offers.discard(offer_id)  # eBay saw the withdraw even though our stage 2 never ran
    fake.live_listings.pop(offer_id, None)

    item = _item(client, product_id)
    assert item["status"] == "PUBLISHED"  # a crash leaves the product status alone
    assert item["refresh_pending"] is True
    assert item["ebay_listing_id"] is None

    response = client.post(REFRESH, json={"product_ids": [product_id]})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 1
    assert body["ebay_calls"] == 1  # publish only
    assert fake.withdrawn_offers == []
    assert body["rows"][0]["listing_id"] == f"LISTING-{offer_id}-2"
    after = _item(client, product_id)
    assert after["state"] == "LIVE"
    assert after["refresh_pending"] is False
    assert after["refresh_count"] == 1


# --------------------------------------------------------------------------- #
# Stale clock, the server-side filter and auto-targeting
# --------------------------------------------------------------------------- #
def test_stale_filter_and_sort_only_surface_live_stale_stock(client, inbox, ebay) -> None:
    approved = _published(client, inbox, 3)
    fresh, old, old_out = (product.product_id for product in approved)
    for product_id in (fresh, old, old_out):
        _set_cost(client, product_id, 800)
    _age(45, old)
    _age(45, old_out)
    # Sold out: published at zero units. The chips must not offer it — plan_refresh skips qty 0.
    sold_out = client.patch(f"{INVENTORY}/{old_out}", json={"quantity": 0})
    assert sold_out.status_code == 200, sold_out.text

    stale = client.get(INVENTORY, params={"stale_days": 30})

    assert stale.status_code == 200, stale.text
    body = stale.json()
    assert body["total"] == 1
    assert [row["product_id"] for row in body["items"]] == [old]
    assert body["items"][0]["stale_days"] >= 45
    assert body["items"][0]["stale_since"] is not None
    assert client.get(INVENTORY, params={"stale_days": 60}).json()["total"] == 0

    ordered = client.get(INVENTORY, params={"sort": "stale"}).json()["items"]
    assert ordered[0]["product_id"] == old
    assert ordered[-1]["product_id"] == fresh  # never-stale rows sort last

    # Auto-targeting uses the same rule: the stale LIVE row only.
    estimate = client.post(ESTIMATE, json={"stale_days": 30})
    assert estimate.status_code == 200, estimate.text
    planned = estimate.json()
    assert planned["eligible"] == 1
    assert [item["product_id"] for item in planned["items"]] == [old]

    response = client.post(REFRESH, json={"stale_days": 30})

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["refreshed"] == 1
    assert result["rows"][0]["product_id"] == old
    assert result["ebay_calls"] == 2  # withdraw + publish (no price change)
    assert _item(client, old)["refresh_count"] == 1
    assert _item(client, fresh)["refresh_count"] == 0
    assert _item(client, old_out)["refresh_count"] == 0
    # The refreshed row is no longer stale: refreshing resets the clock.
    assert client.get(INVENTORY, params={"stale_days": 30}).json()["total"] == 0


def test_guardrails_skip_rows_before_a_single_call_fires(client, inbox, ebay) -> None:
    fake = ebay
    approved = _published(client, inbox, 5)
    no_cost, open_order, out_of_stock, ended, in_flight = (
        product.product_id for product in approved
    )
    open_order_sku = approved[1].sku_code
    draft = make_product(client, inbox, title="Unlisted cap")
    for product_id in (open_order, out_of_stock, ended, in_flight):
        _set_cost(client, product_id, 800)
    with session_scope() as db:
        db.add(
            DispatchUnit(
                product_id=open_order,
                sku_code=open_order_sku,
                ebay_order_id="ORDER-1",
                marketplace_id="EBAY_US",
                quantity=1,
                ordered_at=utcnow(),
            )
        )
    assert client.patch(f"{INVENTORY}/{out_of_stock}", json={"quantity": 0}).status_code == 200
    ended_response = client.post(f"{INVENTORY}/{ended}/end")
    assert ended_response.status_code == 200, ended_response.text
    with session_scope() as db:
        run = PublishRun(
            mode=PublishRunMode.LIVE,
            status=PublishRunStatus.PENDING,
            request_filter={"product_ids": [in_flight]},
            requested_product_count=1,
            chunk_size=25,
            estimated_ebay_calls=3,
        )
        db.add(run)
        db.flush()
        db.add(
            PublishItem(
                run_id=run.id,
                product_id=in_flight,
                stage=PublishStage.IMAGE_UPLOAD,
                status=PublishItemStatus.PENDING,
            )
        )
    product_ids = [
        draft.product_id,
        no_cost,
        open_order,
        out_of_stock,
        ended,
        in_flight,
        999_999,
    ]
    before = len(fake.requests)

    # A markdown with a margin floor is what makes ``NO_COST`` bite; without one, a listing
    # without a cost is eligible (see test_a_listing_without_a_cost_recreates_at_its_current_price).
    payload = {"product_ids": product_ids, "markdown_pct": 10, "min_margin_pct": 25}
    estimate = client.post(ESTIMATE, json=payload)

    assert estimate.status_code == 200, estimate.text
    assert len(fake.requests) == before
    planned = estimate.json()
    assert planned["eligible"] == 0
    assert planned["ebay_calls"] == 0
    codes = {item["product_id"]: item["code"] for item in planned["items"]}
    assert codes == {
        draft.product_id: "STATUS_LOCKED",
        no_cost: "NO_COST",
        open_order: "OPEN_ORDER",
        out_of_stock: "OUT_OF_STOCK",
        ended: "ALREADY_ENDED",
        in_flight: "PUBLISH_IN_FLIGHT",
        999_999: "NOT_FOUND",
    }

    response = client.post(REFRESH, json=payload)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 0
    assert body["skipped"] == len(product_ids)
    assert body["failed"] == 0
    assert body["ebay_calls"] == 0
    assert len(fake.requests) == before  # not one call fired for a skipped batch


def test_refresh_request_validation(client, inbox, ebay) -> None:
    fake = ebay
    too_many = client.post(REFRESH, json={"product_ids": list(range(1, 27))})
    assert too_many.status_code == 422, too_many.text
    assert too_many.json()["error"]["code"] == "TOO_MANY_REFRESH_ITEMS"

    nothing = client.post(ESTIMATE, json={})
    assert nothing.status_code == 422, nothing.text
    assert nothing.json()["error"]["code"] == "NO_REFRESH_TARGETS"

    bad_markdown = client.post(REFRESH, json={"product_ids": [1], "markdown_pct": 95})
    assert bad_markdown.status_code == 422
    assert bad_markdown.json()["error"]["code"] == "VALIDATION_ERROR"
    assert fake.requests == []


# --------------------------------------------------------------------------- #
# Promoted Listings after the republish (optional, never fatal)
# --------------------------------------------------------------------------- #
def test_ads_are_reapplied_after_a_refresh_and_the_estimate_counts_them(
    client, inbox, ebay, db_session: Session
) -> None:
    fake = ebay
    fake.campaigns = [campaign_row("CAMPAIGN-1", marketplace_id="EBAY_US")]
    approved = _published(client, inbox, 1)
    product_id = approved[0].product_id
    _set_cost(client, product_id, 800)
    _link_campaign(db_session)
    rated = client.patch(f"{INVENTORY}/{product_id}", json={"ad_rate_pct": 5.0})
    assert rated.status_code == 200, rated.text
    assert rated.json()["ebay_calls"] == 0  # the rate is the owner's record, not a live change

    estimate = client.post(
        ESTIMATE, json={"product_ids": [product_id], "markdown_pct": 5}
    ).json()
    assert estimate["ad_calls"] == 1
    assert estimate["ebay_calls"] == 4  # withdraw + PUT + publish + one ad chunk
    assert estimate["ad_reason"] is None

    ads_before = fake.marketing_count()
    response = client.post(REFRESH, json={"product_ids": [product_id], "markdown_pct": 5})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 1
    assert body["failed"] == 0
    assert body["ebay_calls"] == estimate["ebay_calls"]
    assert fake.marketing_count() - ads_before == 1
    assert body["ad_summary"]["status"] == "COMPLETED"
    assert body["ad_summary"]["promoted"] == 1
    item = _item(client, product_id)
    assert item["ad"]["ad_status"] == "ACTIVE"
    assert item["ad"]["ad_id"] == f"AD-{approved[0].sku_code}"
    assert item["ad"]["live_ad_rate_pct"] == 5.0


def test_an_ad_rejection_never_fails_a_refresh(client, inbox, ebay, db_session: Session) -> None:
    fake = ebay
    fake.campaigns = [campaign_row("CAMPAIGN-1", marketplace_id="EBAY_US")]
    approved = _published(client, inbox, 1)
    product_id, sku = approved[0].product_id, approved[0].sku_code
    _set_cost(client, product_id, 800)
    _link_campaign(db_session)
    assert client.patch(f"{INVENTORY}/{product_id}", json={"ad_rate_pct": 5.0}).status_code == 200
    fake.rejected_ad_skus = {sku}

    response = client.post(REFRESH, json={"product_ids": [product_id], "markdown_pct": 5})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["refreshed"] == 1  # the listing is live; the ad failure is never fatal
    assert body["failed"] == 0
    assert body["ad_summary"]["status"] == "FAILED"
    assert body["ad_summary"]["failed"] == 1
    item = _item(client, product_id)
    assert item["state"] == "LIVE"
    assert item["ad"]["ad_id"] is None


def test_the_withdraw_clears_the_old_ad_state(client, inbox, ebay) -> None:
    """Stage 1 drops the dead listing's ad state, so a skipped Stage 4 leaves no ACTIVE badge."""
    fake = ebay
    approved = _published(client, inbox, 1)
    product_id = approved[0].product_id
    _set_cost(client, product_id, 800)
    with session_scope() as db:
        listing = db.scalars(
            select(ProductListing).where(ProductListing.product_id == product_id)
        ).one()
        listing.ad_id = "AD-OLD"
        listing.ad_status = AdStatus.ACTIVE
        listing.ad_rate_pct = 5.0
    calls_before = len(fake.requests)

    response = client.post(REFRESH, json={"product_ids": [product_id]})

    assert response.status_code == 200, response.text
    assert response.json()["refreshed"] == 1
    assert fake.marketing_count() == 0  # nothing reached Sell Marketing
    assert len(fake.requests) - calls_before == 2  # withdraw + publish only
    item = _item(client, product_id)
    assert item["ad"]["ad_id"] is None
    assert item["ad"]["ad_status"] == "ENDED"
