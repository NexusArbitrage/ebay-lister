"""Payload mapping and policy resolution — the contract eBay actually receives."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.exceptions import ValidationAppError
from app.db.base import session_scope
from app.db.enums import EbayPolicyType
from app.models.ebay import EbayPolicy
from app.services.ebay import mapper

from ebay_factory import make_settings


def _product(**overrides: object) -> SimpleNamespace:
    """A product-shaped object; the mapper only reads attributes."""
    values: dict[str, object] = {
        "id": 1,
        "sku_code": "SKU-0001",
        "title": "Vintage 1994 Band Tee",
        "description": "Soft faded tee.\n\nMeasures 21in pit to pit.",
        "brand": "Screen Stars",
        "product_code": "774920",
        "item_specifics": {"Type": "T-Shirt", "Size": "M"},
        "category_id": "15687",
        "condition_code": "USED_GOOD",
        "price_cents": 2450,
        "currency": "USD",
        "quantity": 1,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _photo(
    photo_id: int, *, primary: bool = False, sort_index: int = 0, url: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        id=photo_id,
        is_primary=primary,
        sort_index=sort_index,
        r2_url=url if url is not None else f"https://cdn.example.com/ebay/SKU-0001/{photo_id}.jpg",
    )


# --------------------------------------------------------------------------- #
# Inventory item
# --------------------------------------------------------------------------- #
def test_inventory_payload_carries_sku_condition_quantity_and_images() -> None:
    settings = make_settings()
    payload = mapper.build_inventory_item_payload(
        _product(), ["https://cdn.example.com/a.jpg"], settings=settings
    )

    assert payload["sku"] == "SKU-0001"
    assert payload["condition"] == "USED_GOOD"
    assert payload["availability"]["shipToLocationAvailability"]["quantity"] == 1
    assert payload["product"]["title"] == "Vintage 1994 Band Tee"
    assert payload["product"]["imageUrls"] == ["https://cdn.example.com/a.jpg"]


def test_inventory_payload_passes_the_description_through_verbatim() -> None:
    product = _product(description="Soft faded tee.\n\nMeasures 21in pit to pit.")
    payload = mapper.build_inventory_item_payload(product, [], settings=make_settings())

    # No condition prose, no product code, no box mentions added by the publisher.
    assert payload["product"]["description"] == product.description


def test_inventory_payload_merges_brand_into_aspects() -> None:
    payload = mapper.build_inventory_item_payload(
        _product(brand="Screen Stars", item_specifics={"Type": "T-Shirt"}),
        [],
        settings=make_settings(),
    )

    assert payload["product"]["brand"] == "Screen Stars"
    assert payload["product"]["aspects"]["Brand"] == ["Screen Stars"]
    assert payload["product"]["aspects"]["Type"] == ["T-Shirt"]


def test_inventory_payload_keeps_an_explicit_brand_aspect() -> None:
    payload = mapper.build_inventory_item_payload(
        _product(item_specifics={"brand": ["Levi's"]}), [], settings=make_settings()
    )

    assert payload["product"]["aspects"]["brand"] == ["Levi's"]
    assert "Brand" not in payload["product"]["aspects"]


def test_inventory_payload_falls_back_to_the_default_condition() -> None:
    settings = make_settings(ebay_default_condition="USED_EXCELLENT")
    payload = mapper.build_inventory_item_payload(
        _product(condition_code=None), [], settings=settings
    )

    assert payload["condition"] == "USED_EXCELLENT"


# --------------------------------------------------------------------------- #
# Offer
# --------------------------------------------------------------------------- #
def test_offer_payload_is_fixed_price_with_cached_policies() -> None:
    settings = make_settings()
    policies = mapper.ResolvedPolicies(
        fulfillment_policy_id="F-1",
        payment_policy_id="P-1",
        return_policy_id="R-1",
        merchant_location_key="loc-1",
    )

    payload = mapper.build_offer_payload(_product(), policies, settings=settings)

    assert payload["sku"] == "SKU-0001"
    assert payload["marketplaceId"] == "EBAY_US"
    assert payload["format"] == "FIXED_PRICE"
    assert payload["availableQuantity"] == 1
    assert payload["categoryId"] == "15687"
    assert payload["pricingSummary"]["price"] == {"value": "24.50", "currency": "USD"}
    assert payload["listingPolicies"] == {
        "fulfillmentPolicyId": "F-1",
        "paymentPolicyId": "P-1",
        "returnPolicyId": "R-1",
    }
    assert payload["merchantLocationKey"] == "loc-1"
    assert payload["listingDescription"].startswith("Soft faded tee.")


def test_offer_payload_rejects_a_missing_price() -> None:
    policies = mapper.ResolvedPolicies("F", "P", "R", "loc")

    with pytest.raises(ValidationAppError) as excinfo:
        mapper.build_offer_payload(_product(price_cents=None), policies, settings=make_settings())

    assert excinfo.value.code == mapper.MISSING_PRICE_CODE


def test_money_value_formats_cents_without_floats() -> None:
    assert mapper.money_value(2450) == "24.50"
    assert mapper.money_value(100) == "1.00"
    assert mapper.money_value(99) == "0.99"
    assert mapper.money_value(123456) == "1234.56"

    for bad in (None, 0, -5):
        with pytest.raises(ValidationAppError):
            mapper.money_value(bad)


# --------------------------------------------------------------------------- #
# Images
# --------------------------------------------------------------------------- #
def test_image_urls_put_the_primary_first_and_cap_the_list() -> None:
    photos = [
        _photo(1, sort_index=0),
        _photo(2, sort_index=1, primary=True),
        _photo(3, sort_index=2),
    ]
    urls = mapper.image_urls(photos, make_settings(ebay_max_images_per_listing=2))

    assert urls == [
        "https://cdn.example.com/ebay/SKU-0001/2.jpg",
        "https://cdn.example.com/ebay/SKU-0001/1.jpg",
    ]


def test_image_urls_skip_photos_without_a_cdn_url() -> None:
    photos = [_photo(1, url=""), _photo(2, url="https://cdn.example.com/2.jpg")]

    assert mapper.image_urls(photos, make_settings()) == ["https://cdn.example.com/2.jpg"]


# --------------------------------------------------------------------------- #
# Policy resolution: settings → cache → env
# --------------------------------------------------------------------------- #
def test_policies_fall_back_to_the_environment() -> None:
    with session_scope() as db:
        resolved = mapper.resolve_policies(db, make_settings())

    assert resolved.fulfillment_policy_id == "ENV-FULFILLMENT"
    assert resolved.merchant_location_key == "default-location"
    assert resolved.source == "env"


def test_cached_default_policies_beat_the_environment() -> None:
    with session_scope() as db:
        db.add(
            EbayPolicy(
                policy_type=EbayPolicyType.FULFILLMENT,
                ebay_policy_id="CACHE-FULFILLMENT",
                marketplace_id="EBAY_US",
                name="Cached",
                is_default=True,
            )
        )
        db.flush()
        resolved = mapper.resolve_policies(db, make_settings())

    assert resolved.fulfillment_policy_id == "CACHE-FULFILLMENT"
    assert resolved.payment_policy_id == "ENV-PAYMENT"
    assert resolved.source == "cache"


def test_stored_settings_beat_the_cache() -> None:
    from app.services import settings_service

    with session_scope() as db:
        db.add(
            EbayPolicy(
                policy_type=EbayPolicyType.FULFILLMENT,
                ebay_policy_id="CACHE-FULFILLMENT",
                marketplace_id="EBAY_US",
                name="Cached",
                is_default=True,
            )
        )
        db.flush()
        settings_service.set_value(
            db,
            mapper.DEFAULT_POLICIES_KEY,
            {"fulfillment": "STORED-FULFILLMENT", "merchant_location_key": "loc-from-settings"},
        )
        resolved = mapper.resolve_policies(db, make_settings())

    assert resolved.fulfillment_policy_id == "STORED-FULFILLMENT"
    assert resolved.merchant_location_key == "loc-from-settings"
    assert resolved.source == "settings"


def test_unresolved_policies_are_a_field_mapped_422() -> None:
    settings = make_settings(
        ebay_fulfillment_policy_id="",
        ebay_payment_policy_id="",
        ebay_return_policy_id="",
        ebay_merchant_location_key="",
    )
    with session_scope() as db:
        with pytest.raises(ValidationAppError) as excinfo:
            mapper.resolve_policies(db, settings)

    assert excinfo.value.code == mapper.POLICIES_UNRESOLVED_CODE
    fields = excinfo.value.details["fields"]
    assert set(fields) == {"fulfillment", "payment", "return", "merchant_location_key"}
