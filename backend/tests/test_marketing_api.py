"""HTTP contract for ``/api/v1/marketing`` and the Promoted Listings inventory/product routes (P6).

The app is the real one; only the eBay client and settings boundaries are the ``MockTransport``
fake. Every route is checked for its eBay-call cost as well as its response: campaign reads and
saves spend 0 calls, verify 1, ensure 1–2 and every ad action exactly what its ``ebay_calls`` says.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from app.api.deps import ebay_client_dependency, settings_dependency
from app.db.base import session_scope
from app.db.enums import AdStatus, OfferStatus, ProductStatus
from app.models.ebay import ProductListing
from app.models.product import Product

from ebay_factory import (
    AD_CAMPAIGN_COLLECTION,
    BULK_CREATE_ADS_SUFFIX,
    BULK_DELETE_ADS_SUFFIX,
    CAMPAIGN_ADS_SUFFIX,
    FakeEbay,
    campaign_row,
    make_client,
    make_settings,
)
from product_factory import detail, make_product

MARKETING = "/api/v1/marketing"
INVENTORY = "/api/v1/inventory"
PRODUCTS = "/api/v1/products"
PRICING = "/api/v1/pricing"
SETTINGS = "/api/v1/settings"
EBAY = "/api/v1/ebay"


@pytest.fixture
def ebay(client) -> Iterator[FakeEbay]:
    """Wire the app to the fake eBay and put the overrides back afterwards."""
    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    try:
        yield fake
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)


def _link_campaign(client, campaign_id: str = "CAMPAIGN-1") -> None:
    response = client.put(
        f"{MARKETING}/campaign",
        json={"campaign_id": campaign_id, "auto_advertise": True},
    )
    assert response.status_code == 200, response.text


def _set_account_ad_rate(client, rate: float) -> None:
    defaults = client.get(f"{PRICING}/defaults").json()
    response = client.put(
        f"{PRICING}/defaults",
        json={
            "final_value_fee_percent": defaults["final_value_fee_percent"],
            "fixed_fee_cents": defaults["fixed_fee_cents"],
            "ad_rate_percent": rate,
        },
    )
    assert response.status_code == 200, response.text


def _published_product(
    client,
    inbox: Path,
    *,
    title: str = "Promoted item",
    ad_rate_pct: float | None = None,
    status: ProductStatus = ProductStatus.PUBLISHED,
) -> tuple[int, str, str]:
    """An approved product marked live with a ``product_listings`` row (no ingest round trip)."""
    seeded = make_product(
        client,
        inbox,
        title=title,
        patch={"ad_rate_pct": ad_rate_pct} if ad_rate_pct is not None else None,
    )
    product_id = seeded.product_id
    approved = client.post(f"{PRODUCTS}/{product_id}/approve")
    assert approved.status_code == 200, approved.text
    sku = detail(client, product_id)["sku_code"]
    offer_id = f"OFFER-{sku}"
    listing_id = f"LISTING-OFFER-{sku}"
    with session_scope() as db:
        product = db.get(Product, product_id)
        assert product is not None
        product.status = status
        product.ebay_offer_id = offer_id
        product.ebay_listing_id = listing_id
        product.ebay_marketplace_id = "EBAY_US"
        db.add(
            ProductListing(
                product_id=product_id,
                marketplace_id="EBAY_US",
                ebay_offer_id=offer_id,
                ebay_listing_id=listing_id,
                offer_status=OfferStatus.PUBLISHED,
                price_cents=product.price_cents,
                quantity=1,
            )
        )
    return product_id, sku, listing_id


def _inventory(client, product_id: int) -> dict:
    response = client.get(f"{INVENTORY}/{product_id}")
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------------- #
# Campaign link (0 calls to read/save, 1 to verify, 1–2 to ensure)
# --------------------------------------------------------------------------- #
def test_campaign_read_and_update_are_local(client, ebay: FakeEbay) -> None:
    seeded = client.get(f"{MARKETING}/campaign")
    assert seeded.status_code == 200, seeded.text
    body = seeded.json()
    assert body["campaign_id"] == ""
    assert body["auto_advertise"] is True
    assert body["campaign_name"] == "eBay Lister - Promoted Listings Standard"
    assert body["campaign_status"] is None
    assert ebay.requests == []

    saved = client.put(
        f"{MARKETING}/campaign",
        json={"campaign_id": "CAMPAIGN-1", "campaign_name": "My campaign", "auto_advertise": False},
    )
    assert saved.status_code == 200, saved.text
    document = saved.json()
    assert document["campaign_id"] == "CAMPAIGN-1"
    assert document["campaign_name"] == "My campaign"
    assert document["auto_advertise"] is False
    assert document["marketplace_id"] == "EBAY_US"
    assert client.get(f"{MARKETING}/campaign").json() == document
    assert ebay.requests == []


def test_campaign_update_validates_the_id_and_name(client, ebay: FakeEbay) -> None:
    bad_id = client.put(f"{MARKETING}/campaign", json={"campaign_id": "bad id!"})
    assert bad_id.status_code == 422
    assert bad_id.json()["error"]["code"] == "INVALID_CAMPAIGN_ID"
    assert "campaign_id" in bad_id.json()["error"]["details"]["fields"]

    blank_name = client.put(f"{MARKETING}/campaign", json={"campaign_name": "  "})
    assert blank_name.status_code == 422
    assert blank_name.json()["error"]["code"] == "INVALID_CAMPAIGN_NAME"
    assert ebay.requests == []


def test_ensure_campaign_creates_then_verifies_through_the_api(client, ebay: FakeEbay) -> None:
    created = client.post(f"{MARKETING}/campaign/ensure", json={"create": True})
    assert created.status_code == 200, created.text
    body = created.json()
    assert body["created"] is True
    assert body["verified"] is True
    assert body["ebay_calls"] == 2
    assert body["campaign"]["campaign_id"] == "CAMPAIGN-1"
    assert body["campaign"]["campaign_status"] == "RUNNING"
    assert body["campaign"]["verified_at"] is not None
    assert ebay.marketing_count() == 2
    assert ebay.count(AD_CAMPAIGN_COLLECTION) == 2

    again = client.post(f"{MARKETING}/campaign/ensure", json={})
    assert again.status_code == 200, again.text
    assert again.json()["created"] is False
    assert again.json()["ebay_calls"] == 1
    assert ebay.marketing_count() == 3

    verified = client.post(f"{MARKETING}/campaign/verify")
    assert verified.status_code == 200, verified.text
    assert verified.json()["verified"] is True
    assert verified.json()["ebay_calls"] == 1
    assert ebay.marketing_count() == 4


def test_verify_campaign_reports_a_missing_campaign_as_409(client, ebay: FakeEbay) -> None:
    _link_campaign(client, "CAMPAIGN-MISSING")

    response = client.post(f"{MARKETING}/campaign/verify")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "AD_CAMPAIGN_NOT_FOUND"
    assert ebay.marketing_count() == 1


def test_ensure_campaign_without_create_refuses_to_create(client, ebay: FakeEbay) -> None:
    response = client.post(f"{MARKETING}/campaign/ensure", json={"create": False})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "AD_CAMPAIGN_NOT_CONFIGURED"
    assert ebay.campaigns == []


def test_a_missing_marketing_scope_is_a_409_not_a_502(client, ebay: FakeEbay) -> None:
    ebay.marketing_failure_status = 403
    _link_campaign(client)

    response = client.post(f"{MARKETING}/campaign/verify")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "MARKETING_SCOPE_MISSING"


def test_auth_status_reports_the_marketing_scope_without_a_call(
    client, ebay: FakeEbay
) -> None:
    cold = client.get(f"{EBAY}/auth/status")
    assert cold.status_code == 200, cold.text
    assert cold.json()["marketing_scope"] is None
    assert cold.json()["marketing_reauth_required"] is False
    assert ebay.requests == []

    ebay.token_rejects_marketing_scope = True
    refreshed = client.post(f"{EBAY}/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["marketing_scope"] is False

    warm = client.get(f"{EBAY}/auth/status").json()
    assert warm["marketing_scope"] is False
    assert warm["marketing_reauth_required"] is True


def test_the_promoted_listings_setting_is_editable_from_the_settings_table(
    client, ebay: FakeEbay
) -> None:
    response = client.put(
        f"{SETTINGS}/ebay.promoted_listings",
        json={"value": {"campaign_id": "CAMPAIGN-9", "campaign_name": "Manual link"}},
    )
    assert response.status_code == 200, response.text

    body = client.get(f"{MARKETING}/campaign").json()
    assert body["campaign_id"] == "CAMPAIGN-9"
    assert body["campaign_name"] == "Manual link"
    assert body["auto_advertise"] is True  # normalised over the defaults
    assert ebay.requests == []


# --------------------------------------------------------------------------- #
# Batch ad management (`POST /marketing/ads`, `/ads/sync`)
# --------------------------------------------------------------------------- #
def fake_creates(fake: FakeEbay) -> list[dict[str, object]]:
    """The (SKU, bid) pairs of every bulk ad-create request the fake received."""
    return [
        {
            "inventoryReferenceId": entry["inventoryReferenceId"],
            "bidPercentage": entry["bidPercentage"],
        }
        for body in fake.ad_create_bodies
        for entry in body["requests"]
    ]


def test_ads_apply_sends_rates_and_mirrors_listing_state(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    _link_campaign(client)
    ebay.campaigns.append(campaign_row("CAMPAIGN-1"))
    _set_account_ad_rate(client, 5.0)
    override_id, override_sku, _ = _published_product(
        client, inbox, title="Override 12.5", ad_rate_pct=12.5
    )
    inherit_id, inherit_sku, _ = _published_product(client, inbox, title="Inherit 5")
    optout_id, _, _ = _published_product(client, inbox, title="Opt out", ad_rate_pct=0.0)

    response = client.post(
        f"{MARKETING}/ads",
        json={"product_ids": [override_id, inherit_id, optout_id], "action": "APPLY"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "APPLY"
    assert body["campaign_id"] == "CAMPAIGN-1"
    assert (body["total"], body["succeeded"], body["skipped"], body["failed"]) == (3, 2, 1, 0)
    assert body["ebay_calls"] == 1
    rows = {row["product_id"]: row for row in body["results"]}
    assert rows[override_id]["outcome"] == "SUCCEEDED"
    assert rows[override_id]["ad_id"] == f"AD-{override_sku}"
    assert rows[override_id]["ad_rate_pct"] == 12.5
    assert rows[inherit_id]["ad_rate_pct"] == 5.0
    assert rows[optout_id]["code"] == "RATE_ZERO"

    assert fake_creates(ebay) == [
        {"inventoryReferenceId": override_sku, "bidPercentage": "12.5"},
        {"inventoryReferenceId": inherit_sku, "bidPercentage": "5.0"},
    ]
    assert ebay.count(BULK_CREATE_ADS_SUFFIX) == 1

    ad = _inventory(client, override_id)["ad"]
    assert ad["ad_rate_pct"] == 12.5
    assert ad["effective_ad_rate_pct"] == 12.5
    assert ad["ad_id"] == f"AD-{override_sku}"
    assert ad["ad_status"] == "ACTIVE"
    assert ad["live_ad_rate_pct"] == 12.5
    assert _inventory(client, inherit_id)["ad"]["live_ad_rate_pct"] == 5.0
    assert _inventory(client, optout_id)["ad"]["effective_ad_rate_pct"] is None


def test_ads_apply_without_a_campaign_is_a_409_with_no_calls(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    product_id, _, _ = _published_product(client, inbox, ad_rate_pct=5.0)

    response = client.post(
        f"{MARKETING}/ads", json={"product_ids": [product_id], "action": "APPLY"}
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "AD_CAMPAIGN_NOT_CONFIGURED"
    assert ebay.marketing_count() == 0


def test_ads_apply_requires_the_marketing_scope(client, inbox: Path, ebay: FakeEbay) -> None:
    _link_campaign(client)
    ebay.marketing_failure_status = 403
    product_id, _, _ = _published_product(client, inbox, ad_rate_pct=5.0)

    response = client.post(
        f"{MARKETING}/ads", json={"product_ids": [product_id], "action": "APPLY"}
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "MARKETING_SCOPE_MISSING"


def test_a_rejected_sku_is_a_failed_row_and_leaves_the_listing_unadvertised(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    _link_campaign(client)
    ebay.campaigns.append(campaign_row("CAMPAIGN-1"))
    product_id, sku, _ = _published_product(client, inbox, ad_rate_pct=5.0)
    ebay.rejected_ad_skus.add(sku)

    response = client.post(
        f"{MARKETING}/ads", json={"product_ids": [product_id], "action": "APPLY"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["total"], body["succeeded"], body["failed"]) == (1, 0, 1)
    row = body["results"][0]
    assert row["outcome"] == "FAILED"
    assert row["code"] == "AD_REJECTED"
    assert "Ad rejected" in row["message"]
    assert row["ad_id"] is None
    assert _inventory(client, product_id)["ad"]["ad_id"] is None


def test_ads_sync_reads_ads_back_and_clears_missing_ones(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    _link_campaign(client)
    ebay.campaigns.append(campaign_row("CAMPAIGN-1"))
    advertised_id, sku, listing_id = _published_product(client, inbox, ad_rate_pct=7.5)
    stale_id, _, stale_listing = _published_product(client, inbox, ad_rate_pct=7.5)
    ebay.ads_by_sku[sku] = {
        "adId": "AD-LIVE",
        "listingId": listing_id,
        "bidPercentage": "7.5",
        "adStatus": "ACTIVE",
    }
    with session_scope() as db:
        listing = db.query(ProductListing).filter_by(product_id=stale_id).one()
        listing.ad_id = "AD-OLD"
        listing.ad_status = AdStatus.ACTIVE
        listing.ad_rate_pct = 9.0

    response = client.post(
        f"{MARKETING}/ads/sync", json={"product_ids": [advertised_id, stale_id]}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action"] == "SYNC"
    assert body["ebay_calls"] == 1
    assert (body["succeeded"], body["failed"]) == (2, 0)
    assert ebay.count(CAMPAIGN_ADS_SUFFIX) == 1
    lookup = ebay.ad_lookups[0]["listing_ids"].split(",")
    assert set(lookup) == {listing_id, stale_listing}

    assert _inventory(client, advertised_id)["ad"]["ad_id"] == "AD-LIVE"
    assert _inventory(client, advertised_id)["ad"]["live_ad_rate_pct"] == 7.5
    cleared = _inventory(client, stale_id)["ad"]
    assert cleared["ad_id"] is None
    assert cleared["ad_status"] is None
    assert cleared["live_ad_rate_pct"] is None


def test_ads_remove_deletes_and_records_removed_then_skips_no_ad(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    _link_campaign(client)
    ebay.campaigns.append(campaign_row("CAMPAIGN-1"))
    product_id, sku, _ = _published_product(client, inbox, ad_rate_pct=5.0)
    applied = client.post(
        f"{MARKETING}/ads", json={"product_ids": [product_id], "action": "APPLY"}
    )
    assert applied.status_code == 200, applied.text

    removed = client.post(
        f"{MARKETING}/ads", json={"product_ids": [product_id], "action": "REMOVE"}
    )
    assert removed.status_code == 200, removed.text
    body = removed.json()
    assert body["action"] == "REMOVE"
    assert (body["succeeded"], body["skipped"], body["failed"]) == (1, 0, 0)
    assert body["ebay_calls"] == 1
    assert ebay.ad_removed_ids == [sku]
    assert ebay.count(BULK_DELETE_ADS_SUFFIX) == 1
    ad = _inventory(client, product_id)["ad"]
    assert ad["ad_status"] == "REMOVED"
    assert ad["ad_id"] is None

    repeat = client.post(
        f"{MARKETING}/ads", json={"product_ids": [product_id], "action": "REMOVE"}
    ).json()
    assert repeat["skipped"] == 1
    assert repeat["results"][0]["code"] == "NO_AD"
    assert repeat["ebay_calls"] == 0
    assert ebay.ad_removed_ids == [sku]  # nothing was sent the second time


def test_locked_statuses_are_skipped_for_ad_mutations(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    _link_campaign(client)
    ebay.campaigns.append(campaign_row("CAMPAIGN-1"))
    sold_id, _, _ = _published_product(
        client, inbox, title="Sold item", ad_rate_pct=5.0, status=ProductStatus.SOLD
    )

    response = client.post(
        f"{MARKETING}/ads", json={"product_ids": [sold_id], "action": "APPLY"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["skipped"] == 1
    assert body["results"][0]["code"] == "STATUS_LOCKED"
    assert body["ebay_calls"] == 0
    assert ebay.marketing_count() == 0


# --------------------------------------------------------------------------- #
# Inventory drawer: single listing ad actions and local ad-rate edits
# --------------------------------------------------------------------------- #
def test_inventory_ad_apply_remove_and_sync_are_one_counted_call_each(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    _link_campaign(client)
    ebay.campaigns.append(campaign_row("CAMPAIGN-1"))
    product_id, sku, listing_id = _published_product(client, inbox, ad_rate_pct=7.5)

    applied = client.post(f"{INVENTORY}/{product_id}/ad")
    assert applied.status_code == 200, applied.text
    body = applied.json()
    assert body["outcome"] == "SUCCEEDED"
    assert body["ebay_calls"] == 1
    assert body["ad"]["ad_id"] == f"AD-{sku}"
    assert body["ad"]["ad_status"] == "ACTIVE"
    assert body["ad"]["live_ad_rate_pct"] == 7.5
    assert body["item"]["ad"]["ad_id"] == f"AD-{sku}"

    synced = client.post(f"{INVENTORY}/{product_id}/ads/sync")
    assert synced.status_code == 200, synced.text
    assert synced.json()["ebay_calls"] == 1
    assert synced.json()["ad"]["ad_id"] == f"AD-{sku}"
    assert ebay.ads_by_sku[sku]["listingId"] == listing_id

    removed = client.delete(f"{INVENTORY}/{product_id}/ad")
    assert removed.status_code == 200, removed.text
    assert removed.json()["outcome"] == "SUCCEEDED"
    assert removed.json()["ebay_calls"] == 1
    assert removed.json()["ad"]["ad_status"] == "REMOVED"
    assert removed.json()["ad"]["ad_id"] is None
    assert ebay.ad_removed_ids == [sku]
    assert ebay.marketing_count() == 3


def test_inventory_ad_apply_refusals_are_typed_409s(client, inbox: Path, ebay: FakeEbay) -> None:
    _link_campaign(client)
    ebay.campaigns.append(campaign_row("CAMPAIGN-1"))

    # No rate resolves (account default 0, no override) → 409 NO_RATE, 0 calls.
    unrated_id, _, _ = _published_product(client, inbox, title="No rate")
    unrated = client.post(f"{INVENTORY}/{unrated_id}/ad")
    assert unrated.status_code == 409
    assert unrated.json()["error"]["code"] == "NO_RATE"

    # Explicit opt-out → 409 RATE_ZERO.
    optout_id, _, _ = _published_product(client, inbox, title="Opted out", ad_rate_pct=0.0)
    optout = client.post(f"{INVENTORY}/{optout_id}/ad")
    assert optout.status_code == 409
    assert optout.json()["error"]["code"] == "RATE_ZERO"

    # A draft never published has no listing id → 409 NO_LISTING_ID.
    draft = make_product(client, inbox, title="Draft only", patch={"ad_rate_pct": 5.0})
    draft_ad = client.post(f"{INVENTORY}/{draft.product_id}/ad")
    assert draft_ad.status_code == 409
    assert draft_ad.json()["error"]["code"] == "NO_LISTING_ID"

    # A sold listing is locked → 409 STATUS_LOCKED.
    sold_id, _, _ = _published_product(
        client, inbox, title="Already sold", ad_rate_pct=5.0, status=ProductStatus.SOLD
    )
    sold = client.post(f"{INVENTORY}/{sold_id}/ad")
    assert sold.status_code == 409
    assert sold.json()["error"]["code"] == "STATUS_LOCKED"

    missing = client.post(f"{INVENTORY}/999999/ad")
    assert missing.status_code == 404
    assert ebay.marketing_count() == 0


def test_inventory_ad_apply_without_a_campaign_is_a_409(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    product_id, _, _ = _published_product(client, inbox, ad_rate_pct=5.0)

    response = client.post(f"{INVENTORY}/{product_id}/ad")

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "AD_CAMPAIGN_NOT_CONFIGURED"
    assert ebay.marketing_count() == 0


def test_inventory_patch_saves_the_ad_rate_locally_with_zero_calls(
    client, inbox: Path, ebay: FakeEbay
) -> None:
    _set_account_ad_rate(client, 5.0)
    product_id, _, _ = _published_product(client, inbox, title="Local rate")
    assert _inventory(client, product_id)["ad"]["effective_ad_rate_pct"] == 5.0

    response = client.patch(f"{INVENTORY}/{product_id}", json={"ad_rate_pct": 6.5})
    assert response.status_code == 200, response.text
    assert response.json()["ebay_calls"] == 0
    ad = response.json()["item"]["ad"]
    assert ad["ad_rate_pct"] == 6.5
    assert ad["effective_ad_rate_pct"] == 6.5
    assert ebay.requests == []

    invalid = client.patch(f"{INVENTORY}/{product_id}", json={"ad_rate_pct": 1.5})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "AD_RATE_OUT_OF_RANGE"
    assert "ad_rate_pct" in invalid.json()["error"]["details"]["fields"]

    cleared = client.patch(f"{INVENTORY}/{product_id}", json={"ad_rate_pct": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["item"]["ad"]["ad_rate_pct"] is None
    assert cleared.json()["item"]["ad"]["effective_ad_rate_pct"] == 5.0
    assert ebay.requests == []


# --------------------------------------------------------------------------- #
# Product ad-rate override and the live margin quote
# --------------------------------------------------------------------------- #
def test_product_patch_and_batch_ad_rate(client, inbox: Path, ebay: FakeEbay) -> None:
    draft = make_product(client, inbox, title="Draft rate")
    approved = make_product(client, inbox, title="Approved rate")
    assert client.post(f"{PRODUCTS}/{approved.product_id}/approve").status_code == 200
    published_id, _, _ = _published_product(client, inbox, title="Published rate")

    patched = client.patch(f"{PRODUCTS}/{draft.product_id}", json={"ad_rate_pct": 7.5})
    assert patched.status_code == 200, patched.text
    assert patched.json()["ad_rate_pct"] == 7.5

    invalid = client.patch(f"{PRODUCTS}/{draft.product_id}", json={"ad_rate_pct": 5.25})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "AD_RATE_OUT_OF_RANGE"
    assert "ad_rate_pct" in invalid.json()["error"]["details"]["fields"]
    assert detail(client, draft.product_id)["ad_rate_pct"] == 7.5

    batch = client.post(
        f"{PRODUCTS}/ad-rate/assign",
        json={
            "product_ids": [draft.product_id, approved.product_id, published_id, 999_999],
            "ad_rate_pct": 12.5,
        },
    )
    assert batch.status_code == 200, batch.text
    body = batch.json()
    assert body["action"] == "AD_RATE_ASSIGN"
    assert (body["total"], body["succeeded"], body["skipped"], body["failed"]) == (4, 2, 1, 1)
    rows = {row["product_id"]: row for row in body["results"]}
    assert rows[draft.product_id]["outcome"] == "SUCCEEDED"
    assert rows[published_id]["code"] == "STATUS_LOCKED"
    assert rows[999_999]["code"] == "NOT_FOUND"
    assert detail(client, draft.product_id)["ad_rate_pct"] == 12.5
    assert detail(client, approved.product_id)["ad_rate_pct"] == 12.5
    assert detail(client, published_id)["ad_rate_pct"] is None

    repeat = client.post(
        f"{PRODUCTS}/ad-rate/assign",
        json={"product_ids": [draft.product_id], "ad_rate_pct": 12.5},
    ).json()
    assert repeat["skipped"] == 1
    assert repeat["results"][0]["code"] == "UNCHANGED"

    cleared = client.post(
        f"{PRODUCTS}/ad-rate/assign",
        json={"product_ids": [draft.product_id], "ad_rate_pct": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["succeeded"] == 1
    assert detail(client, draft.product_id)["ad_rate_pct"] is None

    bad = client.post(
        f"{PRODUCTS}/ad-rate/assign",
        json={"product_ids": [draft.product_id], "ad_rate_pct": 1.5},
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "AD_RATE_OUT_OF_RANGE"
    # The rate key is required; omitting it must not clear every item's override.
    omitted = client.post(f"{PRODUCTS}/ad-rate/assign", json={"product_ids": [draft.product_id]})
    assert omitted.status_code == 422
    assert ebay.requests == []


def test_margin_quote_charges_the_item_ad_rate_on_gross(client, ebay: FakeEbay) -> None:
    _set_account_ad_rate(client, 5.0)
    quote = {
        "price_cents": 2000,
        "cost_cents": 400,
        "postage_preset": "small_parcel",
    }

    inherited = client.post(f"{PRICING}/quote", json=quote).json()
    assert inherited["ad_rate_percent"] == 5.0
    assert inherited["ad_rate_source"] == "default"
    # Gross 2295 (2000 + 295 buyer postage) x 5% = 114.75p -> 115p, never on the price alone.
    assert inherited["ad_fee_cents"] == 115

    override = client.post(f"{PRICING}/quote", json={**quote, "ad_rate_pct": 10.0}).json()
    assert override["ad_rate_percent"] == 10.0
    assert override["ad_rate_source"] == "product"
    assert override["ad_fee_cents"] == 230  # 2295 x 10% = 229.5 -> 230 half-up
    assert override["net_profit_cents"] == inherited["net_profit_cents"] - (230 - 115)

    opted_out = client.post(f"{PRICING}/quote", json={**quote, "ad_rate_pct": 0}).json()
    assert opted_out["ad_rate_source"] == "product"
    assert opted_out["ad_rate_percent"] == 0.0
    assert opted_out["ad_fee_cents"] == 0
    assert opted_out["net_profit_cents"] > inherited["net_profit_cents"]

    invalid = client.post(f"{PRICING}/quote", json={**quote, "ad_rate_pct": 1.0})
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "AD_RATE_OUT_OF_RANGE"
    assert ebay.requests == []





