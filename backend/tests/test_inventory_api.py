"""HTTP contract for ``/api/v1/inventory``.

The app is the real one; only the two boundaries are swapped (``ebay_client_dependency`` →
``MockTransport``, ``object_storage_dependency`` → ``LocalFakeStorage``) plus
``settings_dependency`` so the edits see eBay credentials and policy ids. Everything else —
the state derivation, the call-splitting, SQLite writes — is production code.

Every test that asserts a call count reads it from the fake's recorded requests, so "1 call for
a price edit" is *proven* rather than taken from the response body.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import (
    ebay_client_dependency,
    object_storage_dependency,
    settings_dependency,
)
from app.db.enums import AspectCardinality, AspectMode
from app.models.ebay import EbayCategoryAspect
from app.services import settings_service
from app.services.ebay import postage
from sqlalchemy.orm import Session

from ebay_factory import (
    BULK_PRICE_QUANTITY_PATH,
    OFFER_PATH,
    ORDERS_PATH,
    FakeEbay,
    make_client,
    make_settings,
    make_storage,
    seller_hub_item,
    seller_hub_offer,
)
from product_factory import make_product
from publish_factory import ApprovedProduct, make_approved_products

INVENTORY = "/api/v1/inventory"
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


def _ebay_state(fake: FakeEbay, sku: str, *, quantity: int, price: str = "24.50") -> None:
    """Make the fake report one live listing, as a real sync would find it."""
    fake.inventory_items = [
        {
            "sku": sku,
            "product": {"title": "Vintage tee"},
            "condition": "USED_GOOD",
            "availability": {"shipToLocationAvailability": {"quantity": quantity}},
        }
    ]
    fake.all_offers = [
        {
            "offerId": f"OFFER-{sku}",
            "sku": sku,
            "status": "PUBLISHED",
            "marketplaceId": "EBAY_US",
            "pricingSummary": {"price": {"value": price, "currency": "USD"}},
            "listing": {"listingId": f"LISTING-OFFER-{sku}"},
        }
    ]


# --------------------------------------------------------------------------- #
# Reads
# --------------------------------------------------------------------------- #
def test_list_returns_the_row_states_and_kpis(client, inbox, ebay) -> None:
    fake, _ = ebay
    published = _published(client, inbox, 1)
    before = len(fake.requests)

    response = client.get(INVENTORY)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 1
    assert body["page"] == 1
    item = body["items"][0]
    assert item["product_id"] == published[0].product_id
    assert item["sku_code"] == published[0].sku_code
    assert item["state"] == "LIVE"
    assert item["offer_status"] == "PUBLISHED"
    assert item["ebay_offer_id"] == f"OFFER-{published[0].sku_code}"
    assert item["ebay_listing_id"] == f"LISTING-OFFER-{published[0].sku_code}"
    assert item["quantity"] == 1
    assert item["price_cents"] == 2_450
    assert body["counts"]["total"] == 1
    assert body["counts"]["live"] == 1
    assert body["counts"]["out_of_stock"] == 0
    assert body["counts"]["ended"] == 0
    assert body["counts"]["sold"] == 0
    assert body["counts"]["not_listed"] == 0
    # No COGS typed yet: the margin is *unknown*, so the totals say so instead of £0.00.
    margin = body["counts"]["margin"]
    assert margin["items"] == 1
    assert margin["cost_known"] == 0
    assert margin["cost_missing"] == 1
    assert margin["net_profit_items"] == 0
    assert margin["net_profit_cents"] is None
    assert margin["margin_percent"] is None
    # The row still prices its fees — only the profit is missing.
    assert item["cost_cents"] is None
    assert item["margin"]["total_fees_cents"] is not None
    assert item["margin"]["net_profit_cents"] is None
    # Reads are entirely local: not one extra eBay request.
    assert len(fake.requests) == before


def test_list_filters_by_derived_state_and_search(client, inbox, ebay) -> None:
    published = _published(client, inbox, 1)
    draft = make_product(client, inbox, title="Plain white tee")

    not_listed = client.get(INVENTORY, params={"state": "NOT_LISTED"}).json()
    assert [row["product_id"] for row in not_listed["items"]] == [draft.product_id]
    assert not_listed["total"] == 1

    live = client.get(INVENTORY, params={"state": "LIVE"}).json()
    assert [row["product_id"] for row in live["items"]] == [published[0].product_id]

    searched = client.get(INVENTORY, params={"q": published[0].sku_code}).json()
    assert searched["total"] == 1
    assert searched["items"][0]["product_id"] == published[0].product_id
    # The KPI bar always describes the whole catalogue, never the filtered slice.
    assert live["counts"]["total"] == 2


def test_detail_returns_the_row_with_its_photos(client, inbox, ebay) -> None:
    published = _published(client, inbox, 1)

    item = _item(client, published[0].product_id)

    assert item["state"] == "LIVE"
    assert item["item_specifics"]["Size"] == "M"
    assert item["condition_code"] == "USED_GOOD"
    assert len(item["photos"]) == 1
    assert item["primary_photo_id"] == item["photos"][0]["id"]
    assert item["last_synced_at"] is None
    assert item["last_sync_error"] is None


# --------------------------------------------------------------------------- #
# Inline price / quantity edits (1 eBay call)
# --------------------------------------------------------------------------- #
def test_patch_price_and_quantity_spends_one_call(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.patch(
        f"{INVENTORY}/{product_id}", json={"price_cents": 1_999, "quantity": 3}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 1
    assert body["price_quantity_updated"] is True
    assert body["details_updated"] is False
    assert body["warnings"] == []
    assert body["item"]["price_cents"] == 1_999
    assert body["item"]["quantity"] == 3
    assert body["item"]["state"] == "LIVE"

    assert fake.count(BULK_PRICE_QUANTITY_PATH) == 1
    sent = fake.price_quantity_requests[0]["requests"]
    # The count goes to *both* resources eBay holds stock on, in the same call: the inventory
    # item (``shipToLocationAvailability``, what a sync reads back) and the offer.
    assert sent == [
        {
            "sku": sku,
            "shipToLocationAvailability": {"quantity": 3},
            "offers": [
                {
                    "offerId": f"OFFER-{sku}",
                    "price": {"value": "19.99", "currency": "USD"},
                    "availableQuantity": 3,
                }
            ],
        }
    ]
    # No inventory-item write and no offer replace: one call really is enough.
    assert fake.written_inventory_items == []
    assert fake.updated_offers == []


def test_patch_price_only_sends_no_quantity_fields(client, inbox, ebay) -> None:
    """A price edit must leave stock untouched: neither half of the quantity is sent."""
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.patch(f"{INVENTORY}/{product_id}", json={"price_cents": 1_999})

    assert response.status_code == 200, response.text
    assert response.json()["ebay_calls"] == 1
    sent = fake.price_quantity_requests[0]["requests"][0]
    assert sent == {
        "sku": sku,
        "offers": [
            {
                "offerId": f"OFFER-{sku}",
                "price": {"value": "19.99", "currency": "USD"},
            }
        ],
    }
    assert "shipToLocationAvailability" not in sent
    assert "availableQuantity" not in sent["offers"][0]


def test_patch_quantity_alone_writes_the_item_and_the_offer(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.patch(f"{INVENTORY}/{product_id}", json={"quantity": 6})

    assert response.status_code == 200, response.text
    assert response.json()["ebay_calls"] == 1
    assert fake.count(BULK_PRICE_QUANTITY_PATH) == 1
    assert fake.price_quantity_requests[0]["requests"] == [
        {
            "sku": sku,
            "shipToLocationAvailability": {"quantity": 6},
            "offers": [{"offerId": f"OFFER-{sku}", "availableQuantity": 6}],
        }
    ]
    assert fake.written_inventory_items == []
    assert fake.updated_offers == []


def test_patch_quantity_zero_marks_the_listing_out_of_stock(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.patch(f"{INVENTORY}/{product_id}", json={"quantity": 0})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["item"]["quantity"] == 0
    assert body["item"]["state"] == "OUT_OF_STOCK"
    request = fake.price_quantity_requests[0]["requests"][0]
    # Sold out means 0 in both places: the item must not keep counting a unit nobody can buy.
    assert request["shipToLocationAvailability"] == {"quantity": 0}
    assert request["offers"][0]["availableQuantity"] == 0
    # The KPI bar counts it as a live-but-dead listing, not as ended stock.
    kpis = client.get(INVENTORY).json()["counts"]
    assert kpis["out_of_stock"] == 1
    assert kpis["live"] == 0


def test_patch_is_rejected_by_ebay_without_touching_the_row(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    fake.rejected_price_quantity_skus = {sku}

    response = client.patch(f"{INVENTORY}/{product_id}", json={"quantity": 9})

    assert response.status_code == 502, response.text
    error = response.json()["error"]
    assert error["code"] == "EBAY_PRICE_QUANTITY_REJECTED"
    assert error["details"]["errors"][0]["errorId"] == 25002
    assert _item(client, product_id)["quantity"] != 9


def test_bin_only_patch_is_local_and_spends_no_ebay_call(client, inbox, ebay) -> None:
    fake, _ = ebay
    published = _published(client, inbox, 1)
    product_id = published[0].product_id
    before = len(fake.requests)

    response = client.patch(f"{INVENTORY}/{product_id}", json={"storage_bin": "  bin-a3 "})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 0
    assert body["price_quantity_updated"] is False
    assert body["details_updated"] is False
    assert body["item"]["storage_bin"] == "BIN-A3"
    assert body["item"]["state"] == "LIVE"
    assert len(fake.requests) == before


def test_bin_edit_on_published_product_keeps_status_and_writes_no_history(
    client, inbox, ebay
) -> None:
    fake, _ = ebay
    published = _published(client, inbox, 1)
    product_id = published[0].product_id
    before_requests = len(fake.requests)
    history_before = client.get(f"{PRODUCTS}/{product_id}/history").json()

    response = client.patch(f"{PRODUCTS}/{product_id}", json={"storage_bin": "bin-b2"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["storage_bin"] == "BIN-B2"
    assert body["status"] == "PUBLISHED"
    assert client.get(f"{PRODUCTS}/{product_id}/history").json() == history_before
    assert len(fake.requests) == before_requests


def test_inventory_filters_by_bin_and_sorts_in_shelf_order(client, inbox, ebay) -> None:
    published = _published(client, inbox, 2)
    draft = make_product(client, inbox, title="Unbinned draft")

    assigned = client.post(
        f"{PRODUCTS}/bins/assign",
        json={"product_ids": [published[0].product_id], "storage_bin": "BIN-A10"},
    )
    assert assigned.status_code == 200, assigned.text
    assigned = client.post(
        f"{PRODUCTS}/bins/assign",
        json={"product_ids": [published[1].product_id], "storage_bin": "BIN-A2"},
    )
    assert assigned.status_code == 200, assigned.text

    exact = client.get(INVENTORY, params={"storage_bin": " bin-a2 "}).json()
    assert [row["product_id"] for row in exact["items"]] == [published[1].product_id]

    binned = client.get(INVENTORY, params={"has_bin": "true", "sort": "bin"}).json()
    assert [row["product_id"] for row in binned["items"]] == [
        published[1].product_id,
        published[0].product_id,
    ]

    unassigned = client.get(INVENTORY, params={"has_bin": "false", "sort": "bin"}).json()
    assert [row["product_id"] for row in unassigned["items"]] == [draft.product_id]

    # 'sort=bin' puts the unassigned row last and orders A-2 before A-10.
    everything = client.get(INVENTORY, params={"sort": "bin"}).json()
    assert [row["product_id"] for row in everything["items"]] == [
        published[1].product_id,
        published[0].product_id,
        draft.product_id,
    ]
    # Filters never change the KPI bar's catalogue-wide counts.
    assert everything["counts"]["total"] == 3


# --------------------------------------------------------------------------- #
# Full listing details (2 eBay calls: inventory item + offer)
# --------------------------------------------------------------------------- #
def test_patch_content_rewrites_the_inventory_item_and_the_offer(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    new_title = "Vintage 1994 Band Tee — single stitch"
    new_description = "Soft faded black tee. Measures 21in pit to pit.\n\nShips next day."
    # The bare code is derived data: the edit stores it as the final line automatically.
    synced_description = f"{new_description}\n\n774920"

    response = client.patch(
        f"{INVENTORY}/{product_id}",
        json={
            "title": new_title,
            "description": new_description,
            "condition_code": "USED_VERY_GOOD",
            "brand": "Screen Stars",
            "product_code": "774920",
            "category_id": "15687",
            "category_path": "Clothing > Men's T-Shirts",
            "item_specifics": {"Type": "T-Shirt", "Size": "L"},
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 2
    assert body["details_updated"] is True
    assert body["price_quantity_updated"] is False
    assert body["item"]["title"] == new_title
    assert body["item"]["brand"] == "Screen Stars"
    assert body["item"]["item_specifics"] == {"Type": "T-Shirt", "Size": "L"}

    # 1. The inventory item carries the copy, condition and aspects.
    assert len(fake.written_inventory_items) == 1
    item_body = fake.written_inventory_items[0]
    assert item_body["sku"] == sku
    assert item_body["product"]["title"] == new_title
    assert item_body["product"]["description"] == synced_description
    assert item_body["product"]["aspects"]["Size"] == ["L"]
    assert item_body["product"]["aspects"]["MPN"] == ["774920"]
    assert item_body["condition"] == "USED_VERY_GOOD"

    # 2. The offer is replaced wholesale — including its own listingDescription.
    assert len(fake.updated_offers) == 1
    offer_body = fake.updated_offers[0]
    assert offer_body["offerId"] == f"OFFER-{sku}"
    assert offer_body["listingDescription"] == synced_description
    assert offer_body["categoryId"] == "15687"
    assert offer_body["pricingSummary"]["price"] == {"value": "24.50", "currency": "USD"}
    # Copy alone never needs the bulk price/quantity call.
    assert fake.price_quantity_requests == []


def test_patch_content_and_price_uses_the_two_call_path(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.patch(
        f"{INVENTORY}/{product_id}",
        json={"title": "Re-titled vintage tee", "price_cents": 3_100, "quantity": 2},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 2
    assert body["details_updated"] is True
    assert body["price_quantity_updated"] is True
    assert body["item"]["price_cents"] == 3_100
    assert body["item"]["quantity"] == 2
    # The offer replace carries the new price and quantity, so the bulk call is not spent.
    assert fake.price_quantity_requests == []
    replaced = fake.updated_offers[0]
    assert replaced["pricingSummary"]["price"]["value"] == "31.00"
    assert replaced["availableQuantity"] == 2
    assert fake.written_inventory_items[0]["availability"]["shipToLocationAvailability"] == {
        "quantity": 2
    }


def _store_postage_presets(db: Session) -> None:
    """Point ``medium_parcel`` at a policy of its own; the rest keep inheriting (0 calls)."""
    settings_service.set_value(
        db,
        postage.POSTAGE_PRESETS_KEY,
        {
            "default": "small_parcel",
            "presets": {
                "medium_parcel": {
                    "label": "Medium Parcel",
                    "fulfillment_policy_id": "PRESET-MEDIUM",
                }
            },
        },
    )
    db.commit()


def test_patch_a_postage_preset_repolicies_the_offer(
    client, inbox, ebay, db_session: Session
) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _store_postage_presets(db_session)

    response = client.patch(
        f"{INVENTORY}/{product_id}", json={"postage_preset": "medium_parcel"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["item"]["postage_preset"] == "medium_parcel"
    assert body["details_updated"] is True
    # Postage lives on the offer, so the copy path (2 calls) is the one that runs.
    assert fake.price_quantity_requests == []
    policies = fake.updated_offers[0]["listingPolicies"]
    assert policies == {
        "fulfillmentPolicyId": "PRESET-MEDIUM",
        "paymentPolicyId": "ENV-PAYMENT",
        "returnPolicyId": "ENV-RETURN",
    }


def test_an_unknown_postage_preset_is_refused_before_it_is_stored(client, inbox, ebay) -> None:
    fake, _ = ebay
    draft = make_product(client, inbox, title="Unlisted cap")
    before = len(fake.requests)

    response = client.patch(
        f"{INVENTORY}/{draft.product_id}", json={"postage_preset": "pigeon_post"}
    )

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "POSTAGE_PRESET_UNKNOWN"
    assert "postage_preset" in error["details"]["fields"]
    assert "small_parcel" in error["details"]["configured"]
    # A not-live product makes no eBay call either way, and the bad name is not persisted.
    assert len(fake.requests) == before
    assert _item(client, draft.product_id)["postage_preset"] is None


def test_patch_on_a_product_that_is_not_on_ebay_stays_local(client, inbox, ebay) -> None:
    fake, _ = ebay
    draft = make_product(client, inbox, title="Unlisted tee")
    before = len(fake.requests)

    response = client.patch(f"{INVENTORY}/{draft.product_id}", json={"title": "Unlisted tee v2"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 0
    assert body["item"]["title"] == "Unlisted tee v2"
    assert body["item"]["state"] == "NOT_LISTED"
    assert body["warnings"] and "locally only" in body["warnings"][0]
    assert len(fake.requests) == before


# --------------------------------------------------------------------------- #
# COGS / margin (P5): local money eBay never sees, so the patch costs nothing
# --------------------------------------------------------------------------- #
def test_patch_a_cost_saves_locally_and_spends_no_ebay_call(client, inbox, ebay) -> None:
    fake, _ = ebay
    published = _published(client, inbox, 1)
    before = len(fake.requests)

    response = client.patch(
        f"{INVENTORY}/{published[0].product_id}",
        json={"cost_cents": 400, "postage_cost_cents": 700},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 0
    assert body["price_quantity_updated"] is False
    assert body["details_updated"] is False
    # A live listing, and yet nothing was sent: a COGS is not an eBay field.
    assert body["warnings"] == []
    item = body["item"]
    assert item["cost_cents"] == 400
    assert item["postage_cost_cents"] == 700
    margin = item["margin"]
    assert margin["cost_known"] is True
    assert margin["postage_cost_source"] == "product"
    assert margin["postage_cost_cents"] == 700
    # £24.50 + £2.95 postage charged − £3.81 fees − £7.00 postage − £4.00 COGS.
    assert margin["gross_cents"] == 2_745
    assert margin["total_fees_cents"] == 381
    assert margin["net_profit_cents"] == 1_264
    assert margin["margin_percent"] == 46.05
    assert len(fake.requests) == before


def test_patch_a_cost_on_a_draft_does_not_warn_about_ebay(client, inbox, ebay) -> None:
    """The "saved locally only" warning must not cry wolf for fields eBay never wanted."""
    fake, _ = ebay
    draft = make_product(client, inbox, title="Draft with a cost")
    before = len(fake.requests)

    response = client.patch(f"{INVENTORY}/{draft.product_id}", json={"cost_cents": 500})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 0
    assert body["warnings"] == []
    assert body["item"]["margin"]["cost_known"] is True
    assert body["item"]["margin"]["net_profit_cents"] is not None
    assert len(fake.requests) == before


def test_clearing_a_cost_returns_the_margin_to_unknown(client, inbox, ebay) -> None:
    published = _published(client, inbox, 1)
    url = f"{INVENTORY}/{published[0].product_id}"
    assert client.patch(url, json={"cost_cents": 400}).status_code == 200

    response = client.patch(url, json={"cost_cents": None})

    assert response.status_code == 200, response.text
    item = response.json()["item"]
    assert item["cost_cents"] is None
    assert item["margin"]["cost_known"] is False
    assert item["margin"]["net_profit_cents"] is None
    assert item["margin"]["margin_percent"] is None


def test_the_kpis_total_only_the_items_that_have_a_cost(client, inbox, ebay) -> None:
    published = _published(client, inbox, 1)
    make_product(client, inbox, title="No cost typed yet")
    client.patch(f"{INVENTORY}/{published[0].product_id}", json={"cost_cents": 400})

    body = client.get(INVENTORY).json()
    margin = body["counts"]["margin"]

    assert body["counts"]["total"] == 2
    assert margin["items"] == 2
    assert margin["cost_known"] == 1
    assert margin["cost_missing"] == 1
    assert margin["net_profit_items"] == 1
    # £27.45 gross − £3.81 fees − £2.95 postage (small parcel) − £4.00 COGS.
    assert margin["net_profit_cents"] == 1_669
    assert margin["cogs_cents"] == 400


# --------------------------------------------------------------------------- #
# Category-required item specifics (the cached aspect rules)
# --------------------------------------------------------------------------- #
def _cache_brand_aspect(db: Session) -> None:
    """One required, selection-only brand rule for the seeded category (0 eBay calls)."""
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
    db.commit()


def test_an_off_list_selection_value_is_refused_before_any_ebay_call(
    client, inbox, ebay, db_session: Session
) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _cache_brand_aspect(db_session)

    response = client.patch(
        f"{INVENTORY}/{product_id}",
        json={"item_specifics": {"Type": "T-Shirt", "Size": "L", "Brand": "Puma"}},
    )

    assert response.status_code == 422, response.text
    error = response.json()["error"]
    assert error["code"] == "ASPECTS_INVALID"
    assert "Puma" in error["details"]["fields"]["item_specifics"]
    # Nothing was written to eBay and the stored specifics are unchanged.
    assert fake.written_inventory_items == []
    assert fake.updated_offers == []
    assert "Brand" not in (_item(client, product_id)["item_specifics"] or {})


def test_a_selection_value_is_sent_with_ebays_own_spelling(
    client, inbox, ebay, db_session: Session
) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _cache_brand_aspect(db_session)

    response = client.patch(
        f"{INVENTORY}/{product_id}",
        json={"item_specifics": {"Type": "T-Shirt", "Size": "L", "Brand": "nike"}},
    )

    assert response.status_code == 200, response.text
    assert fake.written_inventory_items[0]["product"]["aspects"]["Brand"] == ["Nike"]


def _cache_manufacturer_part_number_aspect(db: Session) -> None:
    """One required, free-text ``Manufacturer Part Number`` rule (cat 184979's name, no ``MPN``)."""
    db.add(
        EbayCategoryAspect(
            category_tree_id="0",
            category_id="15687",
            aspect_name="Manufacturer Part Number",
            is_required=True,
            aspect_mode=AspectMode.FREE_TEXT,
            cardinality=AspectCardinality.SINGLE,
        )
    )
    db.commit()


def test_an_mpn_row_answers_the_required_manufacturer_part_number_and_is_sent_under_it(
    client, inbox, ebay, db_session: Session
) -> None:
    """A drawer edit keyed ``MPN`` is accepted and re-keyed to the name eBay's list publishes."""
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _cache_manufacturer_part_number_aspect(db_session)

    response = client.patch(
        f"{INVENTORY}/{product_id}",
        json={"item_specifics": {"Type": "T-Shirt", "MPN": "Does not apply"}},
    )

    assert response.status_code == 200, response.text
    aspects = fake.written_inventory_items[0]["product"]["aspects"]
    assert aspects["Manufacturer Part Number"] == ["Does not apply"]
    assert "MPN" not in aspects


# --------------------------------------------------------------------------- #
# Validation
# --------------------------------------------------------------------------- #
def test_patch_rejects_an_empty_body(client, inbox, ebay) -> None:
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.patch(f"{INVENTORY}/{product_id}", json={})

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVENTORY_NO_CHANGES"


def test_patch_content_guardrails_refuse_copy_without_touching_the_row(
    client, inbox, ebay
) -> None:
    fake, _ = ebay
    draft = make_product(client, inbox, title="Guardrail tee")
    before_calls = len(fake.requests)
    before = _item(client, draft.product_id)

    for payload, field, term in (
        ({"description": "Replica band tee."}, "description", "Replica"),
        ({"description": "Good condition throughout."}, "description", "Good condition"),
        ({"description": "Comes with the original box."}, "description", "box"),
        (
            {"description": "Clean tee.\n\nCondition: Excellent\n\nReady to wear."},
            "description",
            "Condition",
        ),
        (
            {
                "title": (
                    "TomTom Via 52 sat nav GPS device with mount and in-car charger black screen"
                )
            },
            "title",
            "mount",
        ),
        (
            {
                "title": "Hynix 16GB DDR4 Laptop Memory SO-DIMM",
                "description": "Hynix PC4-3200AA-R ECC Registered RDIMM server memory.",
                "item_specifics": {"Form Factor": "SO-DIMM"},
            },
            "item_specifics",
            "Server RAM",
        ),
    ):
        response = client.patch(f"{INVENTORY}/{draft.product_id}", json=payload)

        assert response.status_code == 422, response.text
        error = response.json()["error"]
        assert error["code"] == "LISTING_COPY_INVALID"
        assert term in error["details"]["fields"][field]

    # A refused edit is never applied and never reaches eBay.
    assert len(fake.requests) == before_calls
    assert _item(client, draft.product_id)["description"] == before["description"]



@pytest.mark.parametrize(
    "payload",
    [
        {"title": "x" * 81},
        {"price_cents": 0},
        {"quantity": -1},
        {"cost_cents": -1},
        {"postage_cost_cents": -1},
        {"not_a_field": 1},
    ],
)
def test_patch_rejects_invalid_field_values(client, inbox, ebay, payload) -> None:
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.patch(f"{INVENTORY}/{product_id}", json=payload)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"


def test_unknown_product_is_a_404_and_an_unknown_sort_a_422(client, ebay) -> None:
    assert client.get(f"{INVENTORY}/999999").status_code == 404
    assert client.patch(f"{INVENTORY}/999999", json={"quantity": 1}).status_code == 404

    response = client.get(INVENTORY, params={"sort": "sideways"})

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "INVALID_SORT"


# --------------------------------------------------------------------------- #
# Ending a listing
# --------------------------------------------------------------------------- #
def test_end_listing_withdraws_once_and_audits_the_status(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.post(f"{INVENTORY}/{product_id}/end")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 1
    assert body["listing_id"] == f"LISTING-OFFER-{sku}"
    assert body["item"]["state"] == "ENDED"
    assert body["item"]["offer_status"] == "ENDED"
    assert body["item"]["ended_at"] is not None
    assert fake.withdrawn_offers == [f"OFFER-{sku}"]

    product = client.get(f"{PRODUCTS}/{product_id}").json()
    assert product["status"] == "ENDED"
    history = client.get(f"{PRODUCTS}/{product_id}/history").json()
    assert history[-1]["to_status"] == "ENDED"
    assert history[-1]["actor"] == "USER"


def test_end_listing_conflicts_when_there_is_nothing_to_end(client, inbox, ebay) -> None:
    fake, _ = ebay
    draft = make_product(client, inbox, title="Never listed")

    no_offer = client.post(f"{INVENTORY}/{draft.product_id}/end")
    assert no_offer.status_code == 409
    assert no_offer.json()["error"]["code"] == "NO_EBAY_OFFER"
    assert fake.withdrawn_offers == []

    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    assert client.post(f"{INVENTORY}/{product_id}/end").status_code == 200

    twice = client.post(f"{INVENTORY}/{product_id}/end")
    assert twice.status_code == 409
    assert twice.json()["error"]["code"] == "LISTING_ALREADY_ENDED"


# --------------------------------------------------------------------------- #
# Reopening an ended listing
# --------------------------------------------------------------------------- #
def test_reopen_archives_the_dead_listing_and_sends_the_product_back_to_review(
    client, inbox, ebay
) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    assert client.post(f"{INVENTORY}/{product_id}/end").status_code == 200
    calls_before = len(fake.requests)

    response = client.post(f"{INVENTORY}/{product_id}/reopen", json={"reason": "Repricing"})

    assert response.status_code == 200, response.text
    body = response.json()
    # Purely local: the withdraw left the offer on eBay, so nothing was sent.
    assert len(fake.requests) == calls_before
    assert body["previous_listing_id"] == f"LISTING-OFFER-{sku}"
    assert body["category_reset"] is False
    item = body["item"]
    assert item["state"] == "NOT_LISTED"
    assert item["status"] == "DRAFT"
    assert item["offer_status"] == "CREATED"
    # The offer id is what makes the relist a PUT instead of a doomed second create (25002).
    assert item["ebay_offer_id"] == f"OFFER-{sku}"
    assert item["ebay_listing_id"] is None
    assert item["previous_listing_id"] == f"LISTING-OFFER-{sku}"
    assert item["refresh_pending"] is False

    history = client.get(f"{PRODUCTS}/{product_id}/history").json()
    assert history[-1]["from_status"] == "ENDED"
    assert history[-1]["to_status"] == "DRAFT"
    assert history[-1]["actor"] == "USER"
    assert history[-1]["reason"] == "Repricing"


def test_reopen_can_clear_the_category_pick_for_the_ai(client, inbox, ebay) -> None:
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    before = _item(client, product_id)
    assert before["category_id"] == "15687"
    assert before["category_source"] == "manual"
    assert client.post(f"{INVENTORY}/{product_id}/end").status_code == 200

    response = client.post(f"{INVENTORY}/{product_id}/reopen", json={"reset_category": True})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["category_reset"] is True
    # Cleared, not deleted: the next AI run is free to ground a category from the photos again.
    item = body["item"]
    assert item["category_id"] is None
    assert item["category_name"] is None
    assert item["category_path"] is None
    assert item["category_source"] is None


def test_reopen_conflicts_unless_the_listing_is_ended(client, inbox, ebay) -> None:
    draft = make_product(client, inbox, title="Never listed")
    never_listed = client.post(f"{INVENTORY}/{draft.product_id}/reopen")
    assert never_listed.status_code == 409
    assert never_listed.json()["error"]["code"] == "LISTING_NOT_ENDED"

    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    live = client.post(f"{INVENTORY}/{product_id}/reopen")
    assert live.status_code == 409
    assert live.json()["error"]["code"] == "LISTING_NOT_ENDED"
    assert live.json()["error"]["details"]["status"] == "PUBLISHED"

    assert client.post(f"{INVENTORY}/{product_id}/end").status_code == 200
    assert client.post(f"{INVENTORY}/{product_id}/reopen").status_code == 200
    # A reopened row is a draft again, so a second reopen is a conflict rather than a no-op.
    twice = client.post(f"{INVENTORY}/{product_id}/reopen")
    assert twice.status_code == 409
    assert twice.json()["error"]["code"] == "LISTING_NOT_ENDED"
    assert twice.json()["error"]["details"]["status"] == "DRAFT"


def test_patch_category_records_a_manual_pick(client, inbox) -> None:
    """A category picked in the drawer is the owner's, so AI grounding must never overwrite it."""
    draft = make_product(client, inbox, title="Category pick test")

    cleared = client.patch(f"{INVENTORY}/{draft.product_id}", json={"category_id": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["item"]["category_id"] is None
    # A cleared category becomes auto-assignable again.
    assert cleared.json()["item"]["category_source"] is None

    picked = client.patch(f"{INVENTORY}/{draft.product_id}", json={"category_id": "11210"})
    assert picked.status_code == 200, picked.text
    assert picked.json()["item"]["category_id"] == "11210"
    assert picked.json()["item"]["category_source"] == "manual"


def test_reopen_then_approve_and_publish_reuses_the_offer_for_a_new_listing(
    client, inbox, ebay
) -> None:
    """The whole relist loop: ENDED → DRAFT → APPROVED → live, on the *same* offer (25002-safe)."""
    fake, _ = ebay
    published = _published(client, inbox, 1)
    sku, product_id = published[0].sku_code, published[0].product_id
    old_listing_id = f"LISTING-OFFER-{sku}"
    assert client.post(f"{INVENTORY}/{product_id}/end").status_code == 200
    assert client.post(f"{INVENTORY}/{product_id}/reopen").status_code == 200

    approved = client.post(f"{PRODUCTS}/{product_id}/approve")
    assert approved.status_code == 200, approved.text
    run = client.post("/api/v1/publish/run", json={"product_ids": [product_id], "wait": True})
    assert run.status_code == 202, run.text
    assert run.json()["counts"]["succeeded"] == 1, run.text

    item = _item(client, product_id)
    assert item["state"] == "LIVE"
    assert item["status"] == "PUBLISHED"
    # Same offer, new listing: a second create would have answered 25002 for this SKU.
    assert item["ebay_offer_id"] == f"OFFER-{sku}"
    assert fake.count(OFFER_PATH) == 1
    assert [body["offerId"] for body in fake.updated_offers] == [f"OFFER-{sku}"]
    assert item["ebay_listing_id"] == f"{old_listing_id}-2"
    assert item["previous_listing_id"] == old_listing_id
    assert item["ended_at"] is None


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #
def test_sync_pulls_quantity_price_and_units_sold(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _ebay_state(fake, sku, quantity=4, price="19.99")
    fake.orders = [
        {
            "orderId": "ORDER-1",
            "orderPaymentStatus": "PAID",
            "lineItems": [{"sku": sku, "quantity": 2}],
        }
    ]

    response = client.post(f"{INVENTORY}/sync")

    assert response.status_code == 200, response.text
    body = response.json()
    # 1 inventory-item page + 1 offer lookup for the SKU + 1 orders page.
    assert body["ebay_calls"] == 3
    assert [row["sku"] for row in fake.offer_lookups] == [sku]
    assert body["inventory_items"] == 1
    assert body["offers_seen"] == 1
    assert body["orders_seen"] == 1
    assert body["sold_skus"] == 1
    assert body["products_updated"] == 1
    assert body["listings_updated"] == 1
    assert body["orders_error"] is None

    item = _item(client, product_id)
    assert item["quantity"] == 4
    assert item["quantity_sold"] == 2
    assert item["price_cents"] == 1_999
    assert item["state"] == "LIVE"
    assert item["last_synced_at"] is not None
    assert item["last_sync_error"] is None


def test_a_quantity_edit_survives_the_next_sync(client, inbox, ebay) -> None:
    """SKU-0054: the edit pushed only the offer, so the next sync reverted it to eBay's 1.

    The listing is seeded the way eBay holds a live one — item quantity 1, offer quantity 1 —
    and the item's copy already agrees with the local row, so the only thing the sync can find
    is a quantity difference. A correct push writes both halves and the run finds nothing.
    """
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    local = _item(client, product_id)
    fake.inventory_items = [
        seller_hub_item(
            sku,
            quantity=1,
            title=local["title"],
            description=local["description"],
            aspects=local["item_specifics"],
            condition=local["condition_code"],
        )
    ]
    offer = seller_hub_offer(
        sku,
        status="PUBLISHED",
        price=f"{local['price_cents'] / 100:.2f}",
        # The row's own currency, so the run cannot "update" the product for that instead.
        currency=local["currency"],
        listing_id=local["ebay_listing_id"],
        marketplace_id="EBAY_US",
        category_id=local["category_id"],
    )
    offer["availableQuantity"] = 1
    fake.all_offers = [offer]

    pushed = client.patch(f"{INVENTORY}/{product_id}", json={"quantity": 6})

    assert pushed.status_code == 200, pushed.text
    assert pushed.json()["ebay_calls"] == 1
    assert pushed.json()["price_quantity_updated"] is True
    # Both halves eBay stores on now agree with the local row.
    assert fake.inventory_items[0]["availability"]["shipToLocationAvailability"] == {"quantity": 6}
    assert fake.all_offers[0]["availableQuantity"] == 6

    synced = client.post(f"{INVENTORY}/sync", json={"include_orders": False})

    assert synced.status_code == 200, synced.text
    body = synced.json()
    run = client.get(f"{INVENTORY}/sync/runs/{body['run_id']}").json()
    assert body["products_updated"] == 0, (body, run["changes"])
    assert body["changes_recorded"] == 0, run["changes"]
    assert run["changes"] == []
    # The edit is still there: nothing was applied from a stale item count.
    assert _item(client, product_id)["quantity"] == 6


def test_sync_looks_offers_up_per_sku_never_as_a_feed(client, inbox, ebay) -> None:
    fake, _ = ebay
    first, second = _published(client, inbox, 2)
    for sku in (first.sku_code, second.sku_code):
        _ebay_state(fake, sku, quantity=2)
    # ``_ebay_state`` replaces the pool, so give both SKUs their offer row back.
    fake.all_offers = [
        {
            "offerId": f"OFFER-{item.sku_code}",
            "sku": item.sku_code,
            "status": "PUBLISHED",
            "marketplaceId": "EBAY_US",
            "pricingSummary": {"price": {"value": "24.50", "currency": "USD"}},
            "listing": {"listingId": f"LISTING-OFFER-{item.sku_code}"},
        }
        for item in (first, second)
    ]

    response = client.post(f"{INVENTORY}/sync")

    assert response.status_code == 200, response.text
    # Every offer request names a SKU: the unscoped feed answers 25707 on real eBay (and now
    # in the fake, so this passing at all is the proof).
    assert [row["sku"] for row in fake.offer_lookups] == sorted(
        [first.sku_code, second.sku_code]
    )
    assert all("marketplace_id" in row for row in fake.offer_lookups)
    assert response.json()["offers_seen"] == 2


def test_sync_isolates_a_rejected_sku_lookup(client, inbox, ebay) -> None:
    fake, _ = ebay
    healthy, caught = _published(client, inbox, 2)
    fake.inventory_items = [
        {
            "sku": healthy.sku_code,
            "availability": {"shipToLocationAvailability": {"quantity": 5}},
        }
    ]
    fake.all_offers = [
        {
            "offerId": f"OFFER-{healthy.sku_code}",
            "sku": healthy.sku_code,
            "status": "PUBLISHED",
            "marketplaceId": "EBAY_US",
            "pricingSummary": {"price": {"value": "24.50", "currency": "USD"}},
            "listing": {"listingId": f"LISTING-OFFER-{healthy.sku_code}"},
        }
    ]
    # One malformed SKU must not cost the whole run its sync.
    fake.rejected_offer_lookup_skus = {caught.sku_code}

    response = client.post(f"{INVENTORY}/sync")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["products_scanned"] == 2
    assert body["products_updated"] == 1
    assert len(body["errors"]) == 1
    assert body["errors"][0].startswith(
        f"{caught.sku_code}: eBay refused the offer lookup (25707"
    )

    healthy_item = _item(client, healthy.product_id)
    caught_item = _item(client, caught.product_id)
    assert healthy_item["quantity"] == 5
    assert healthy_item["last_sync_error"] is None
    assert caught_item["last_sync_error"].startswith("eBay refused the offer lookup")


def test_sync_survives_a_forbidden_order_feed(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _ebay_state(fake, sku, quantity=2)
    fake.orders_failure_status = 403

    response = client.post(f"{INVENTORY}/sync")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["orders_error"].startswith("eBay refused the orders feed")
    assert body["orders_seen"] == 0
    # Quantity and status still landed.
    assert body["products_updated"] == 1
    item = _item(client, product_id)
    assert item["quantity"] == 2
    assert item["quantity_sold"] == 0


def test_sync_one_costs_three_calls_and_reports_missing_records(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]

    response = client.post(f"{INVENTORY}/{product_id}/sync")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ebay_calls"] == 3
    assert body["products_scanned"] == 1
    # eBay returned neither an item nor an offer, so the row says so instead of guessing.
    assert body["errors"] and sku in body["errors"][0]
    assert _item(client, product_id)["last_sync_error"]
    assert fake.count(ORDERS_PATH) == 1


def test_sync_marks_an_ended_offer_as_ended(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _ebay_state(fake, sku, quantity=0)
    fake.all_offers[0]["status"] = "ENDED"

    response = client.post(f"{INVENTORY}/sync")

    assert response.status_code == 200, response.text
    item = _item(client, product_id)
    assert item["state"] == "ENDED"
    assert item["offer_status"] == "ENDED"
    product = client.get(f"{PRODUCTS}/{product_id}").json()
    assert product["status"] == "ENDED"
    history = client.get(f"{PRODUCTS}/{product_id}/history").json()
    assert history[-1]["actor"] == "EBAY"


# --------------------------------------------------------------------------- #
# Dispatch pick rows (written by the sync, read for 0 eBay calls at /api/v1/dispatch)
# --------------------------------------------------------------------------- #
DISPATCH = "/api/v1/dispatch"


def test_sync_turns_the_order_feed_into_pick_rows(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    _ebay_state(fake, sku, quantity=4)
    fake.orders = [
        {
            "orderId": "ORDER-1",
            "creationDate": "2026-12-01T09:30:00.000Z",
            "orderPaymentStatus": "PAID",
            # eBay split the SKU over two line items; the picker still walks to the bin once.
            "lineItems": [{"sku": sku, "quantity": 2}, {"sku": sku, "quantity": 1}],
        },
        # An order for an untracked SKU is a sale with no shelf position: no pick row.
        {"orderId": "ORDER-2", "lineItems": [{"sku": "NOPE-9999", "quantity": 1}]},
    ]

    synced = client.post(f"{INVENTORY}/sync")

    assert synced.status_code == 200, synced.text
    # The pick list comes from the same order feed as the sales count, at no extra call.
    assert synced.json()["dispatch_units"] == 1

    response = client.get(DISPATCH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["total"], body["units"], body["orders"], body["short"]) == (1, 3, 1, 0)
    item = body["items"][0]
    assert item["order_ref"] == "ORDER-1"
    assert item["sku_code"] == sku
    assert item["marketplace_id"] == "EBAY_US"
    assert item["to_pick"] == 3
    assert item["available"] == 4
    assert item["ordered_at"] is not None
    assert item["picked_at"] is None
    # An order nobody has bought a label for yet is exactly what the queue says.
    assert item["label_ready"] is False


def test_the_dispatch_queue_is_local_and_empty_before_a_sync(client, inbox, ebay) -> None:
    fake, _ = ebay
    _published(client, inbox, 1)
    before = len(fake.requests)

    response = client.get(DISPATCH)

    assert response.status_code == 200, response.text
    assert (response.json()["total"], response.json()["open_total"]) == (0, 0)
    # Opening the pick list is a local read: not one eBay call.
    assert len(fake.requests) == before


def test_a_retired_inventory_dispatch_url_is_gone(client) -> None:
    """The legacy pick list was deleted: ``/api/v1/dispatch`` is the only queue."""
    assert client.get(f"{INVENTORY}/dispatch").status_code == 422
    assert client.post(f"{INVENTORY}/dispatch/1/pick").status_code == 404


# --------------------------------------------------------------------------- #
# Two-way Seller Hub sync: estimate, scopes, runs and change resolution
# --------------------------------------------------------------------------- #
def test_sync_estimate_is_zero_calls_and_reports_the_call_shape(client, inbox, ebay) -> None:
    fake, _ = ebay
    _published(client, inbox, 1)
    before = len(fake.requests)

    response = client.post(f"{INVENTORY}/sync/estimate", json={})

    assert response.status_code == 200, response.text
    assert len(fake.requests) == before
    body = response.json()
    assert body["scope"] == "CATALOGUE"
    assert body["eligible"] == 1
    assert body["skipped"] == 0
    assert (body["inventory_calls"], body["offer_lookups"], body["orders_calls"]) == (1, 1, 1)
    # No open untracked parcels on this device yet, so the label follow-up costs nothing.
    assert body["label_calls"] == 0
    assert body["ebay_calls"] == 3

    without_orders = client.post(
        f"{INVENTORY}/sync/estimate", json={"include_orders": False}
    )
    assert without_orders.status_code == 200, without_orders.text
    assert without_orders.json()["orders_calls"] == 0
    assert without_orders.json()["ebay_calls"] == 2
    assert len(fake.requests) == before


def test_sync_one_without_orders_costs_two_calls_and_records_a_run(
    client, inbox, ebay
) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _ebay_state(fake, sku, quantity=3)

    response = client.post(
        f"{INVENTORY}/{product_id}/sync", json={"include_orders": False}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["scope"] == "SINGLE"
    assert body["ebay_calls"] == 2
    assert body["run_id"] is not None
    assert fake.count(ORDERS_PATH) == 0
    assert _item(client, product_id)["quantity"] == 3

    runs = client.get(f"{INVENTORY}/sync/runs")
    assert runs.status_code == 200, runs.text
    page = runs.json()
    assert page["total"] >= 1
    assert page["items"][0]["id"] == body["run_id"]
    assert page["items"][0]["scope"] == "SINGLE"
    assert page["items"][0]["status"] == "COMPLETED"

    detail = client.get(f"{INVENTORY}/sync/runs/{body['run_id']}")
    assert detail.status_code == 200, detail.text
    kinds = {(row["kind"], row["resolution"]) for row in detail.json()["changes"]}
    assert ("QUANTITY", "APPLIED_FROM_EBAY") in kinds


def test_sync_change_summary_and_resolution_over_http(client, inbox, ebay) -> None:
    fake, _ = ebay
    sku = _published(client, inbox, 1)[0].sku_code
    product_id = client.get(INVENTORY, params={"q": sku}).json()["items"][0]["product_id"]
    _ebay_state(fake, sku, quantity=2)

    synced = client.post(f"{INVENTORY}/sync", json={"include_orders": False})
    assert synced.status_code == 200, synced.text
    assert synced.json()["drift_detected"] == 1

    drifted = client.get(INVENTORY, params={"has_drift": "true"})
    assert drifted.status_code == 200, drifted.text
    assert drifted.json()["total"] == 1
    assert drifted.json()["counts"]["with_drift"] == 1
    row = drifted.json()["items"][0]
    assert "title" in row["drift_fields"]
    assert row["has_drift"] is True

    changes = client.get(f"{INVENTORY}/{product_id}/changes")
    assert changes.status_code == 200, changes.text
    body = changes.json()
    assert body["open_count"] >= 1
    title_change = next(
        change
        for change in body["items"]
        if change["kind"] == "CONTENT"
        and change["field"] == "title"
        and change["resolution"] == "CONFLICT"
    )

    resolved = client.post(
        f"{INVENTORY}/changes/{title_change['id']}/resolve",
        json={"action": "ACKNOWLEDGE"},
    )

    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["change"]["resolution"] == "ACKNOWLEDGED"
    assert resolved.json()["ebay_calls"] == 0
    assert "title" not in resolved.json()["item"]["drift_fields"]

    after = client.get(INVENTORY, params={"has_drift": "true"})
    assert after.json()["total"] == 0


def test_sync_policy_setting_is_editable_from_the_api(client) -> None:
    response = client.put(
        "/api/v1/settings/ebay.sync_policy",
        json={
            "value": {
                "auto_pull_content": False,
                "auto_end_missing": True,
                "missing_grace_minutes": 30,
            }
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["value"]["missing_grace_minutes"] == 30



