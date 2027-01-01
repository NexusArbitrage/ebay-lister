"""Payload mapping and policy resolution — the contract eBay actually receives."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.core.exceptions import ValidationAppError
from app.db.base import session_scope
from app.db.enums import AspectCardinality, EbayPolicyType
from app.models.ebay import EbayCategory, EbayPolicy
from app.services.ebay import mapper, metadata, postage, taxonomy
from app.services.ebay.metadata import ConditionOption
from sqlalchemy.orm import Session

from ebay_factory import make_settings

#: A required, selection-only brand rule — the shape most clothing categories publish.
BRAND_CONSTRAINT = taxonomy.AspectConstraint(
    name="Brand",
    is_required=True,
    selection_only=True,
    allowed_values=("Nike", "Adidas"),
)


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
def test_inventory_payload_carries_sku_locale_condition_quantity_and_images() -> None:
    settings = make_settings()
    payload = mapper.build_inventory_item_payload(
        _product(), ["https://cdn.example.com/a.jpg"], settings=settings
    )

    assert payload["sku"] == "SKU-0001"
    # eBay fails the whole bulk call with 25733 when an item has no locale.
    assert payload["locale"] == "en_US"
    assert payload["condition"] == "USED_GOOD"
    assert payload["availability"]["shipToLocationAvailability"]["quantity"] == 1
    assert payload["product"]["title"] == "Vintage 1994 Band Tee"
    assert payload["product"]["imageUrls"] == ["https://cdn.example.com/a.jpg"]


def test_inventory_payload_carries_the_listing_quantity_with_a_floor_of_one() -> None:
    """The review-queue quantity reaches eBay as-is; a sold-out 0 still maps to 1."""
    settings = make_settings()

    three = mapper.build_inventory_item_payload(
        _product(quantity=3), ["https://cdn.example.com/a.jpg"], settings=settings
    )
    assert three["availability"]["shipToLocationAvailability"]["quantity"] == 3

    sold_out = mapper.build_inventory_item_payload(
        _product(quantity=0), ["https://cdn.example.com/a.jpg"], settings=settings
    )
    assert sold_out["availability"]["shipToLocationAvailability"]["quantity"] == 1


def test_inventory_payload_keeps_a_sold_out_item_sold_out_for_a_live_content_edit() -> None:
    """``min_quantity=0``: replacing the copy of a sold-out listing must not add a unit back.

    The floor of 1 is a *publish* rule (a new listing needs a positive count); a content edit of
    an already-live listing passes ``0``, because putting 1 back on eBay would say the item is
    available again.
    """
    settings = make_settings()

    sold_out = mapper.build_inventory_item_payload(
        _product(quantity=0),
        ["https://cdn.example.com/a.jpg"],
        settings=settings,
        min_quantity=0,
    )

    assert sold_out["availability"]["shipToLocationAvailability"]["quantity"] == 0


def test_offer_payload_keeps_a_sold_out_offer_sold_out_for_a_live_content_edit() -> None:
    """The offer's own ``availableQuantity`` follows the same floor as the item's."""
    settings = make_settings()
    policies = mapper.ResolvedPolicies("F-1", "P-1", "R-1", "loc-1")

    published = mapper.build_offer_payload(
        _product(quantity=0), policies, settings=settings, min_quantity=0
    )
    assert published["availableQuantity"] == 0

    defaulted = mapper.build_offer_payload(_product(quantity=0), policies, settings=settings)
    assert defaulted["availableQuantity"] == 1


def test_inventory_payload_locale_uses_an_underscore_while_the_header_keeps_its_hyphen() -> None:
    settings = make_settings(ebay_marketplace_id="EBAY_GB")

    payload = mapper.build_inventory_item_payload(_product(), [], settings=settings)

    assert payload["locale"] == "en_GB"
    # The JSON body and the header disagree on purpose: eBay wants the underscore only here.
    assert settings.ebay_content_language == "en-GB"


@pytest.mark.parametrize(
    ("marketplace_id", "locale"),
    [
        ("EBAY_US", "en_US"),
        ("EBAY_GB", "en_GB"),
        ("EBAY_DE", "de_DE"),
        ("EBAY_IE", "en_IE"),
        ("EBAY_UNKNOWN", "en_US"),  # falls back to DEFAULT_CONTENT_LANGUAGE
    ],
)
def test_inventory_payload_locale_follows_the_marketplace(marketplace_id: str, locale: str) -> None:
    settings = make_settings(ebay_marketplace_id=marketplace_id)

    payload = mapper.build_inventory_item_payload(_product(), [], settings=settings)

    assert payload["locale"] == locale


def test_inventory_payload_trims_the_sku() -> None:
    payload = mapper.build_inventory_item_payload(
        _product(sku_code="  SKU-0007  "), [], settings=make_settings()
    )

    assert payload["sku"] == "SKU-0007"


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_inventory_payload_rejects_a_blank_sku(blank: str | None) -> None:
    with pytest.raises(ValidationAppError) as excinfo:
        mapper.build_inventory_item_payload(_product(sku_code=blank), [], settings=make_settings())

    assert excinfo.value.code == mapper.MISSING_SKU_CODE
    assert "sku_code" in excinfo.value.details["fields"]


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


def test_inventory_payload_pairs_a_brand_with_a_placeholder_mpn() -> None:
    """eBay's ``BrandMPN`` rule: a brand without an MPN is rejected, so eBay's wording is used."""
    payload = mapper.build_inventory_item_payload(
        _product(brand="Screen Stars", product_code=None, item_specifics={"Type": "T-Shirt"}),
        [],
        settings=make_settings(),
    )

    assert payload["product"]["brand"] == "Screen Stars"
    assert payload["product"]["mpn"] == "Does not apply"
    # The pair is mirrored into aspects too, where MPN is a real aspect on many categories.
    assert payload["product"]["aspects"]["Brand"] == ["Screen Stars"]
    assert payload["product"]["aspects"]["MPN"] == ["Does not apply"]


def test_inventory_payload_sends_the_product_code_as_the_mpn() -> None:
    payload = mapper.build_inventory_item_payload(
        _product(brand="  Screen Stars  ", product_code="  774920  "),
        [],
        settings=make_settings(),
    )

    assert payload["product"]["brand"] == "Screen Stars"
    assert payload["product"]["mpn"] == "774920"
    assert payload["product"]["aspects"]["MPN"] == ["774920"]


def test_inventory_payload_canonicalises_a_selection_only_value() -> None:
    """eBay matches its own list exactly, so a lowercase answer must be sent as ``Nike``."""
    payload = mapper.build_inventory_item_payload(
        _product(brand=None, product_code=None, item_specifics={"brand": "nike"}),
        [],
        settings=make_settings(),
        aspect_constraints=[BRAND_CONSTRAINT],
    )

    aspects = payload["product"]["aspects"]
    assert aspects["brand"] == ["Nike"]
    # The mirror does not duplicate a key the reviewer already filled in.
    assert "Brand" not in aspects


def test_inventory_payload_leaves_an_off_list_value_as_written() -> None:
    """The mapper never raises — ``check_item_specifics`` is what refuses the listing."""
    payload = mapper.build_inventory_item_payload(
        _product(brand=None, product_code=None, item_specifics={"brand": "Puma"}),
        [],
        settings=make_settings(),
        aspect_constraints=[BRAND_CONSTRAINT],
    )

    assert payload["product"]["aspects"]["brand"] == ["Puma"]


def test_inventory_payload_reads_brand_and_mpn_from_item_specifics_case_insensitively() -> None:
    """An AI draft may fill Brand/MPN in the aspects only — with any casing or padding."""
    payload = mapper.build_inventory_item_payload(
        _product(
            brand=None,
            product_code=None,
            item_specifics={"  brand ": "  Nike ", "MpN": ["  ABC-1  "], "Type": "T-Shirt"},
        ),
        [],
        settings=make_settings(),
    )

    assert payload["product"]["brand"] == "Nike"
    assert payload["product"]["mpn"] == "ABC-1"
    # The reviewer's own aspect keys are kept as they were stored (no second "Brand").
    assert payload["product"]["aspects"]["brand"] == ["Nike"]
    assert payload["product"]["aspects"]["MpN"] == ["ABC-1"]
    assert "Brand" not in payload["product"]["aspects"]
    assert "MPN" not in payload["product"]["aspects"]


#: What a category like ``184979`` publishes instead of an ``MPN`` aspect.
MANUFACTURER_PART_NUMBER_CONSTRAINT = taxonomy.AspectConstraint(
    name="Manufacturer Part Number", is_required=True
)


def test_inventory_payload_moves_an_mpn_row_to_the_categorys_manufacturer_part_number() -> None:
    """SKU-0011: no product code, ``MPN: Does not apply``, category asks for the longer name.

    The MPN value (from the aspect, since ``product_code`` is ``None``) is sent under eBay's own
    aspect name and the stray ``MPN`` key is dropped — one item must never carry both, and an
    ``MPN`` key the leaf does not publish leaves its required aspect unanswered.
    """
    payload = mapper.build_inventory_item_payload(
        _product(
            brand="Garmin",
            product_code=None,
            item_specifics={"Brand": "Garmin", "MPN": "Does not apply"},
        ),
        [],
        settings=make_settings(),
        aspect_constraints=[
            taxonomy.AspectConstraint(name="Brand", is_required=True),
            MANUFACTURER_PART_NUMBER_CONSTRAINT,
        ],
    )

    aspects = payload["product"]["aspects"]
    assert payload["product"]["mpn"] == "Does not apply"
    assert aspects["Manufacturer Part Number"] == ["Does not apply"]
    assert "MPN" not in aspects
    assert aspects["Brand"] == ["Garmin"]


def test_inventory_payload_sends_the_product_code_under_the_categorys_mpn_name() -> None:
    """The column wins over the aspect's value, and the key is still the category's own."""
    payload = mapper.build_inventory_item_payload(
        _product(brand="Garmin", product_code="010-02060", item_specifics={"MPN": "N/A"}),
        [],
        settings=make_settings(),
        aspect_constraints=[MANUFACTURER_PART_NUMBER_CONSTRAINT],
    )

    aspects = payload["product"]["aspects"]
    assert payload["product"]["mpn"] == "010-02060"
    assert aspects["Manufacturer Part Number"] == ["010-02060"]
    assert "MPN" not in aspects


def test_inventory_payload_prefers_the_required_spelling_when_both_are_cached() -> None:
    """A category caching both spellings receives the required one — never the pair."""
    payload = mapper.build_inventory_item_payload(
        _product(
            brand=None,
            product_code=None,
            item_specifics={"MPN": "ABC-1"},
        ),
        [],
        settings=make_settings(),
        aspect_constraints=[
            taxonomy.AspectConstraint(name="MPN", is_required=False),
            MANUFACTURER_PART_NUMBER_CONSTRAINT,
        ],
    )

    aspects = payload["product"]["aspects"]
    # Both spellings are cached: the required one is the name eBay must receive.
    assert aspects["Manufacturer Part Number"] == ["ABC-1"]
    assert "MPN" not in aspects


def test_inventory_payload_renames_a_manufacturer_part_number_row_to_a_published_mpn() -> None:
    """The rule reads both ways: a category that publishes only ``MPN`` gets that exact name."""
    payload = mapper.build_inventory_item_payload(
        _product(
            brand=None,
            product_code=None,
            item_specifics={"Manufacturer Part Number": "ABC-1"},
        ),
        [],
        settings=make_settings(),
        aspect_constraints=[taxonomy.AspectConstraint(name="MPN", is_required=True)],
    )

    aspects = payload["product"]["aspects"]
    assert aspects["MPN"] == ["ABC-1"]
    assert "Manufacturer Part Number" not in aspects


def test_inventory_payload_omits_brand_and_mpn_when_both_are_blank() -> None:
    payload = mapper.build_inventory_item_payload(
        _product(brand=None, product_code=None, item_specifics={"Type": "T-Shirt"}),
        [],
        settings=make_settings(),
    )

    # Both keys are absent, not sent as "": that is the pair eBay accepts for neither.
    assert "brand" not in payload["product"]
    assert "mpn" not in payload["product"]
    assert "Brand" not in payload["product"]["aspects"]
    assert "MPN" not in payload["product"]["aspects"]


def test_inventory_payload_falls_back_to_the_default_condition() -> None:
    settings = make_settings(ebay_default_condition="USED_EXCELLENT")
    payload = mapper.build_inventory_item_payload(
        _product(condition_code=None), [], settings=settings
    )

    assert payload["condition"] == "USED_EXCELLENT"


# --------------------------------------------------------------------------- #
# Condition vs the leaf category's allowed grades (Sell Metadata)
# --------------------------------------------------------------------------- #
#: What a category that publishes only "New" and eBay's single "Used" bucket allows.
NEW_AND_USED: list[ConditionOption] = [
    ConditionOption(condition_id=1000, condition_code="NEW", label="New"),
    ConditionOption(condition_id=3000, condition_code="USED_EXCELLENT", label="Used"),
]


@pytest.mark.parametrize("code", ["USED_VERY_GOOD", "USED_GOOD", "USED_ACCEPTABLE"])
def test_inventory_payload_collapses_a_granular_used_grade_to_ebays_used(code: str) -> None:
    """Categories with a single used grade would reject ``USED_GOOD`` with eBay's ``25002``."""
    payload = mapper.build_inventory_item_payload(
        _product(condition_code=code),
        [],
        settings=make_settings(),
        conditions=NEW_AND_USED,
    )

    assert payload["condition"] == "USED_EXCELLENT"


def test_inventory_payload_keeps_a_condition_the_category_publishes() -> None:
    payload = mapper.build_inventory_item_payload(
        _product(condition_code="USED_GOOD"),
        [],
        settings=make_settings(),
        conditions=[*NEW_AND_USED, ConditionOption(5000, "USED_GOOD", "Used - good")],
    )

    assert payload["condition"] == "USED_GOOD"


def test_inventory_payload_rejects_a_condition_the_category_does_not_publish() -> None:
    """No silent guess: the local ``422`` names the permits instead of eBay naming nothing."""
    with pytest.raises(ValidationAppError) as excinfo:
        mapper.build_inventory_item_payload(
            _product(condition_code="FOR_PARTS_OR_NOT_WORKING"),
            [],
            settings=make_settings(),
            conditions=NEW_AND_USED,
        )

    error = excinfo.value
    assert error.code == mapper.CONDITION_NOT_LISTED_CODE
    assert "New (1000), Used (3000)" in error.message
    assert "15687" in error.message
    assert error.details["fields"]["condition_code"] == "Pick one of: New (1000), Used (3000)."
    assert error.details["allowed"] == [
        {"condition_id": 1000, "condition_code": "NEW", "label": "New"},
        {"condition_id": 3000, "condition_code": "USED_EXCELLENT", "label": "Used"},
    ]


def test_condition_mapping_reads_the_cached_conditions_for_that_category() -> None:
    """The publish path passes no ``conditions``: it uses the warmed Sell Metadata cache."""
    settings = make_settings()
    metadata.remember_conditions(settings.ebay_marketplace_id, "9355", NEW_AND_USED)

    mapped = mapper.build_inventory_item_payload(
        _product(category_id="9355", condition_code="USED_GOOD"), [], settings=settings
    )
    untouched = mapper.build_inventory_item_payload(
        _product(category_id="15690", condition_code="USED_GOOD"), [], settings=settings
    )

    assert mapped["condition"] == "USED_EXCELLENT"
    # An unknown category is never guessed at: publishing keeps working before the lookup ran.
    assert untouched["condition"] == "USED_GOOD"


def test_condition_mapping_is_skipped_when_ebay_published_nothing() -> None:
    payload = mapper.build_inventory_item_payload(
        _product(condition_code="USED_GOOD"),
        [],
        settings=make_settings(),
        conditions=[],
    )

    assert payload["condition"] == "USED_GOOD"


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


@pytest.mark.parametrize(
    ("marketplace_id", "currency"),
    [
        ("EBAY_US", "USD"),
        ("EBAY_GB", "GBP"),  # the product row says USD; eBay only accepts GBP here
        ("EBAY_DE", "EUR"),
        ("EBAY_IE", "EUR"),
        ("EBAY_UNKNOWN", "USD"),  # no marketplace currency: the product's own value wins
    ],
)
def test_offer_price_uses_the_currency_the_marketplace_requires(
    marketplace_id: str, currency: str
) -> None:
    policies = mapper.ResolvedPolicies("F", "P", "R", "loc")

    payload = mapper.build_offer_payload(
        _product(currency="USD"),
        policies,
        settings=make_settings(ebay_marketplace_id=marketplace_id),
    )

    assert payload["pricingSummary"]["price"] == {"value": "24.50", "currency": currency}


def test_offer_payload_omits_an_unconfigured_merchant_location() -> None:
    """eBay rejects ``merchantLocationKey: ""`` for the whole batch; the field is optional."""
    policies = mapper.ResolvedPolicies("F", "P", "R", "")

    payload = mapper.build_offer_payload(_product(), policies, settings=make_settings())

    assert "merchantLocationKey" not in payload


def test_offer_payload_trims_the_merchant_location_and_the_category() -> None:
    policies = mapper.ResolvedPolicies("F", "P", "R", "  loc-9  ")

    payload = mapper.build_offer_payload(
        _product(category_id=" 15687 "), policies, settings=make_settings()
    )

    assert payload["merchantLocationKey"] == "loc-9"
    assert payload["categoryId"] == "15687"


@pytest.mark.parametrize("category_id", ["", "   ", None, "mens-tshirts"])
def test_offer_payload_rejects_an_invalid_category(category_id: str | None) -> None:
    policies = mapper.ResolvedPolicies("F", "P", "R", "loc")

    with pytest.raises(ValidationAppError) as excinfo:
        mapper.build_offer_payload(
            _product(category_id=category_id), policies, settings=make_settings()
        )

    assert excinfo.value.code == mapper.INVALID_CATEGORY_CODE
    assert "category_id" in excinfo.value.details["fields"]


@pytest.mark.parametrize("blank", ["", "   ", None])
def test_a_blank_description_is_a_local_failure_on_both_payloads(blank: str | None) -> None:
    """``listingDescription`` is required by eBay, so it must never be sent empty."""
    policies = mapper.ResolvedPolicies("F", "P", "R", "loc")
    product = _product(description=blank)

    with pytest.raises(ValidationAppError) as offer_error:
        mapper.build_offer_payload(product, policies, settings=make_settings())
    assert offer_error.value.code == mapper.MISSING_DESCRIPTION_CODE
    assert "description" in offer_error.value.details["fields"]

    with pytest.raises(ValidationAppError) as inventory_error:
        mapper.build_inventory_item_payload(product, [], settings=make_settings())
    assert inventory_error.value.code == mapper.MISSING_DESCRIPTION_CODE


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
def test_image_urls_follow_sort_order_and_cap_the_list() -> None:
    # The review queue keeps sort_index compact with index 0 as primary, so sort_index is
    # the single source of truth for image order (the is_primary flag is informational).
    photos = [
        _photo(1, sort_index=0),
        _photo(2, sort_index=1, primary=True),
        _photo(3, sort_index=2),
    ]
    urls = mapper.image_urls(photos, make_settings(ebay_max_images_per_listing=2))

    assert urls == [
        "https://cdn.example.com/ebay/SKU-0001/1.jpg",
        "https://cdn.example.com/ebay/SKU-0001/2.jpg",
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
    # The merchant location is *not* in the list: eBay treats merchantLocationKey as optional,
    # so a blank one must not block a run (the offer simply omits the field).
    assert set(fields) == {"fulfillment", "payment", "return"}


def test_a_blank_merchant_location_resolves_to_an_empty_key() -> None:
    settings = make_settings(ebay_merchant_location_key="   ")
    with session_scope() as db:
        resolved = mapper.resolve_policies(db, settings)

    assert resolved.merchant_location_key == ""
    assert resolved.fulfillment_policy_id == "ENV-FULFILLMENT"


# --------------------------------------------------------------------------- #
# Postage presets (P3): the per-item layer on top of the account default
# --------------------------------------------------------------------------- #
def _store_presets(db: object, policy_id: str = "PRESET-SMALL") -> None:
    """Point ``small_parcel`` at a policy; the other three built-ins keep inheriting."""
    from app.services import settings_service

    settings_service.set_value(
        db,  # type: ignore[arg-type]
        postage.POSTAGE_PRESETS_KEY,
        {
            "default": "medium_parcel",
            "presets": {
                "small_parcel": {
                    "label": "Small Parcel",
                    "fulfillment_policy_id": policy_id,
                }
            },
        },
    )


def test_a_preset_overrides_only_the_fulfillment_policy() -> None:
    with session_scope() as db:
        _store_presets(db)
        resolved = mapper.resolve_policies(
            db, make_settings(), product=_product(postage_preset="small_parcel")
        )

    assert resolved.fulfillment_policy_id == "PRESET-SMALL"
    # Payment and return are account-wide facts, so the preset must not touch them.
    assert resolved.payment_policy_id == "ENV-PAYMENT"
    assert resolved.return_policy_id == "ENV-RETURN"
    assert resolved.source == "preset"
    assert resolved.postage_preset == "small_parcel"


def test_the_product_preset_beats_the_stored_account_default() -> None:
    with session_scope() as db:
        from app.services import settings_service

        settings_service.set_value(
            db, mapper.DEFAULT_POLICIES_KEY, {"fulfillment": "STORED-FULFILLMENT"}
        )
        _store_presets(db)
        resolved = mapper.resolve_policies(
            db, make_settings(), product=_product(postage_preset="small_parcel")
        )

    assert resolved.fulfillment_policy_id == "PRESET-SMALL"


def test_an_explicit_policy_id_beats_the_preset() -> None:
    with session_scope() as db:
        _store_presets(db)
        resolved = mapper.resolve_policies(
            db,
            make_settings(),
            product=_product(
                postage_preset="small_parcel", fulfillment_policy_id="  PINNED-POLICY  "
            ),
        )

    assert resolved.fulfillment_policy_id == "PINNED-POLICY"
    assert resolved.source == "product"
    # A pinned policy is the manual escape hatch, so no parcel class is claimed for it.
    assert resolved.postage_preset == ""


def test_a_preset_with_no_policy_id_still_inherits_the_default() -> None:
    with session_scope() as db:
        from app.services import settings_service

        # The seeded state: every preset present, every id blank.
        settings_service.set_value(
            db, postage.POSTAGE_PRESETS_KEY, postage.default_postage_presets()
        )
        resolved = mapper.resolve_policies(
            db, make_settings(), product=_product(postage_preset="medium_parcel")
        )

    assert resolved.fulfillment_policy_id == "ENV-FULFILLMENT"
    assert resolved.source == "env"
    assert resolved.postage_preset == "medium_parcel"


def test_an_unknown_preset_is_a_field_mapped_422() -> None:
    with session_scope() as db:
        with pytest.raises(ValidationAppError) as excinfo:
            mapper.resolve_policies(
                db, make_settings(), product=_product(postage_preset="pigeon_post")
            )

    error = excinfo.value
    assert error.code == mapper.POSTAGE_PRESET_UNKNOWN_CODE
    assert "postage_preset" in error.details["fields"]
    # The message lists what *is* configured, so the UI can point at the fixed list.
    assert "small_parcel" in error.details["configured"]


def test_an_item_that_names_no_class_ships_under_the_default_class() -> None:
    with session_scope() as db:
        from app.services import settings_service

        settings_service.set_value(
            db,
            postage.POSTAGE_PRESETS_KEY,
            {
                "default": "medium_parcel",
                "presets": {
                    "medium_parcel": {
                        "label": "Medium Parcel",
                        "fulfillment_policy_id": "PRESET-MEDIUM",
                    }
                },
            },
        )
        resolved = mapper.resolve_policies(db, make_settings(), product=_product())

    # Settings calls this class the account's standard postage, so a row with no choice of its
    # own ships under it instead of falling through to the account-wide default.
    assert resolved.fulfillment_policy_id == "PRESET-MEDIUM"
    assert resolved.source == "preset"
    assert resolved.postage_preset == "medium_parcel"


def test_the_seeded_default_class_leaves_the_account_policy_alone() -> None:
    with session_scope() as db:
        from app.services import settings_service

        settings_service.set_value(
            db, postage.POSTAGE_PRESETS_KEY, postage.default_postage_presets()
        )
        resolved = mapper.resolve_policies(db, make_settings(), product=_product())

    # ``small_parcel`` ships blank on a fresh install, so nothing is overridden and the pre-P3
    # inheritance (settings → cache → env) still decides the postage.
    assert resolved.fulfillment_policy_id == "ENV-FULFILLMENT"
    assert resolved.source == "env"
    assert resolved.postage_preset == ""


def test_policies_for_product_narrows_an_already_resolved_batch() -> None:
    base = mapper.ResolvedPolicies("ENV-FULFILLMENT", "P", "R")
    with session_scope() as db:
        _store_presets(db)
        narrow = mapper.policies_for_product(db, _product(postage_preset="small_parcel"), base)
        untouched = mapper.policies_for_product(db, _product(), base)

    assert narrow.fulfillment_policy_id == "PRESET-SMALL"
    assert narrow.postage_preset == "small_parcel"
    assert narrow.payment_policy_id == "P"
    # No override: the very same object comes back, so a batch of plain rows costs nothing.
    assert untouched is base


def test_the_offer_payload_carries_the_preset_policy() -> None:
    settings = make_settings()
    with session_scope() as db:
        _store_presets(db)
        policies = mapper.resolve_policies(
            db, settings, product=_product(postage_preset="small_parcel")
        )

    payload = mapper.build_offer_payload(_product(), policies, settings=settings)

    assert payload["listingPolicies"]["fulfillmentPolicyId"] == "PRESET-SMALL"


# --------------------------------------------------------------------------- #
# Aspect shaping (MULTI splitting, placeholders, the 65-character ceiling)
# --------------------------------------------------------------------------- #
#: ``Features`` on category 184979: multi-valued and optional.
MULTI_FEATURES = taxonomy.AspectConstraint(
    name="Features", is_required=False, cardinality=AspectCardinality.MULTI
)
#: ``FCC ID`` is a free-text optional aspect with a format only eBay knows.
FCC_ID = taxonomy.AspectConstraint(name="FCC ID", is_required=False)


def test_a_multi_aspect_is_sent_as_separate_values() -> None:
    """Run 9 sent an 81-character comma-joined ``Features`` string as *one* value (``25002``)."""
    payload = mapper.build_inventory_item_payload(
        _product(
            item_specifics={
                "Features": "Bluetooth, 4.3in screen; Waterproof, Bluetooth",
                "Colour": "Black",
            }
        ),
        [],
        settings=make_settings(),
        aspect_constraints=(MULTI_FEATURES,),
    )

    aspects = payload["product"]["aspects"]
    assert aspects["Features"] == ["Bluetooth", "4.3in screen", "Waterproof"]
    assert aspects["Colour"] == ["Black"]


def test_a_single_cardinality_aspect_keeps_its_commas() -> None:
    constraint = taxonomy.AspectConstraint(
        name="Features", is_required=False, cardinality=AspectCardinality.SINGLE
    )

    payload = mapper.build_inventory_item_payload(
        _product(item_specifics={"Features": "Bluetooth, waterproof"}),
        [],
        settings=make_settings(),
        aspect_constraints=(constraint,),
    )

    assert payload["product"]["aspects"]["Features"] == ["Bluetooth, waterproof"]


def test_an_optional_aspect_drops_the_does_not_apply_placeholder() -> None:
    """The placeholder is eBay's wording for ``Brand``/``MPN`` only — never for a typed field."""
    durability = taxonomy.AspectConstraint(
        name="Durability Guarantee", is_required=False, data_type="NUMBER"
    )

    payload = mapper.build_inventory_item_payload(
        _product(
            item_specifics={
                "FCC ID": "Does not apply",
                "Durability Guarantee": "N/A",
                "Model": "eTrex 22x",
            }
        ),
        [],
        settings=make_settings(),
        aspect_constraints=(FCC_ID, durability),
    )

    aspects = payload["product"]["aspects"]
    assert "FCC ID" not in aspects
    assert "Durability Guarantee" not in aspects
    assert aspects["Model"] == ["eTrex 22x"]


def test_a_required_aspect_keeps_its_does_not_apply_value() -> None:
    """The required Brand/MPN pair *is* where eBay documents ``Does not apply``."""
    part_number = taxonomy.AspectConstraint(name="Manufacturer Part Number", is_required=True)

    payload = mapper.build_inventory_item_payload(
        _product(
            brand="Garmin",
            product_code=None,
            item_specifics={"Manufacturer Part Number": "Does not apply"},
        ),
        [],
        settings=make_settings(),
        aspect_constraints=(part_number,),
    )

    assert payload["product"]["aspects"]["Manufacturer Part Number"] == ["Does not apply"]
    assert payload["product"]["mpn"] == "Does not apply"


def test_a_value_over_sixty_five_characters_is_dropped_not_truncated() -> None:
    long_value = "x" * (taxonomy.MAX_ASPECT_VALUE_CHARS + 1)

    payload = mapper.build_inventory_item_payload(
        _product(item_specifics={"FCC ID": long_value, "Model": "eTrex"}),
        [],
        settings=make_settings(),
        aspect_constraints=(FCC_ID,),
    )

    aspects = payload["product"]["aspects"]
    assert "FCC ID" not in aspects
    assert aspects["Model"] == ["eTrex"]


def test_normalise_aspects_without_constraints_only_trims_dedupes_and_caps() -> None:
    """An un-cached category is never rewritten beyond what eBay refuses outright."""
    aspects = mapper.normalise_aspects(
        {"Features": " Bluetooth , Waterproof ", "Long": "y" * 70}
    )

    assert aspects["Features"] == ["Bluetooth , Waterproof"]
    assert "Long" not in aspects


# --------------------------------------------------------------------------- #
# Return policy rules (P&A, error 25123)
# --------------------------------------------------------------------------- #
PARTS_POLICY_ID = "264884816017"


def _cache_category(db: Session, category_id: str, parent: str | None) -> None:
    """One ``ebay_categories`` row, exactly as the tree sync writes it."""
    db.add(
        EbayCategory(
            category_tree_id="0",
            category_id=category_id,
            name=f"Category {category_id}",
            parent_category_id=parent,
            full_path=f"Category {category_id}",
            is_leaf=parent is None,
            marketplace_id="EBAY_US",
        )
    )
    db.flush()


def _cache_parts_chain(db: Session) -> None:
    """184979 → 139835 → 38635 → 131090 (Vehicle Parts & Accessories), as in the run 9 data."""
    for category_id, parent in (
        ("131090", None),
        ("38635", "131090"),
        ("139835", "38635"),
        ("184979", "139835"),
        ("12576", None),
        ("171229", "12576"),
    ):
        _cache_category(db, category_id, parent)


def _store_return_rule(
    db: Session, policy_id: str = PARTS_POLICY_ID, roots: tuple[str, ...] = ("131090",)
) -> None:
    from app.services import settings_service

    settings_service.set_value(
        db,
        mapper.DEFAULT_POLICIES_KEY,
        {
            "return_policy_rules": [
                {
                    "name": "P&A return policy",
                    "category_root_ids": list(roots),
                    "return_policy_id": policy_id,
                }
            ]
        },
    )


def test_a_parts_descendant_resolves_to_the_rule_policy() -> None:
    with session_scope() as db:
        _cache_parts_chain(db)
        _store_return_rule(db)
        resolved = mapper.resolve_policies(
            db, make_settings(), product=_product(category_id="184979")
        )

    assert resolved.return_policy_id == PARTS_POLICY_ID
    assert resolved.return_rule == "P&A return policy"
    # The rule touches the return policy only.
    assert resolved.fulfillment_policy_id == "ENV-FULFILLMENT"
    assert resolved.payment_policy_id == "ENV-PAYMENT"


def test_a_category_outside_the_rule_keeps_the_account_default() -> None:
    with session_scope() as db:
        _cache_parts_chain(db)
        _store_return_rule(db)
        resolved = mapper.resolve_policies(
            db, make_settings(), product=_product(category_id="171229")
        )

    assert resolved.return_policy_id == "ENV-RETURN"
    assert resolved.return_rule == ""


def test_no_configured_rules_leave_resolution_untouched() -> None:
    with session_scope() as db:
        _cache_parts_chain(db)
        resolved = mapper.resolve_policies(
            db, make_settings(), product=_product(category_id="184979")
        )

    assert resolved.return_policy_id == "ENV-RETURN"
    assert resolved.return_rules == ()


def test_an_uncached_category_falls_back_to_the_account_default() -> None:
    """No tree rows means no chain to match — the rule cannot fire and nothing breaks."""
    with session_scope() as db:
        _store_return_rule(db)
        resolved = mapper.resolve_policies(
            db, make_settings(), product=_product(category_id="184979")
        )
        chain = mapper.category_root_chain(db, "184979")

    assert resolved.return_policy_id == "ENV-RETURN"
    assert chain == ["184979"]


def test_the_rule_satisfies_a_missing_default_return_policy() -> None:
    settings = make_settings(ebay_return_policy_id="")
    with session_scope() as db:
        _cache_parts_chain(db)
        _store_return_rule(db)
        resolved = mapper.resolve_policies(db, settings, product=_product(category_id="184979"))

    assert resolved.return_policy_id == PARTS_POLICY_ID


def test_policies_for_product_applies_the_rule_per_item() -> None:
    """A bulk run resolves the account default once, then narrows per item's category."""
    with session_scope() as db:
        _cache_parts_chain(db)
        _store_return_rule(db)
        base = mapper.resolve_policies(db, make_settings())
        parts = mapper.policies_for_product(db, _product(category_id="184979"), base)
        calculators = mapper.policies_for_product(db, _product(category_id="171229"), base)

    assert base.return_policy_id == "ENV-RETURN"
    assert parts.return_policy_id == PARTS_POLICY_ID
    assert parts.return_rule == "P&A return policy"
    assert parts.fulfillment_policy_id == base.fulfillment_policy_id
    assert calculators.return_policy_id == "ENV-RETURN"
    assert calculators.return_rule == ""


def test_the_offer_payload_carries_the_rule_policy() -> None:
    settings = make_settings()
    with session_scope() as db:
        _cache_parts_chain(db)
        _store_return_rule(db)
        policies = mapper.resolve_policies(db, settings, product=_product(category_id="184979"))

    payload = mapper.build_offer_payload(_product(), policies, settings=settings)

    assert payload["listingPolicies"]["returnPolicyId"] == PARTS_POLICY_ID


def test_return_policy_rules_skip_malformed_entries() -> None:
    rules = mapper.return_policy_rules(
        {
            "return_policy_rules": [
                "nope",
                {"return_policy_id": ""},
                {"category_root_ids": ["131090"]},
                {"category_root_ids": "131090", "return_policy_id": " PA-1 "},
            ]
        }
    )

    assert [(rule.return_policy_id, rule.category_root_ids, rule.name) for rule in rules] == [
        ("PA-1", ("131090",), "")
    ]
    assert mapper.return_policy_rules({"return_policy_rules": "not-a-list"}) == []
    assert mapper.return_policy_rules(None) == []


def test_the_root_chain_walks_parents_and_stops_on_a_cycle() -> None:
    with session_scope() as db:
        _cache_category(db, "900", "901")
        _cache_category(db, "901", "900")
        chain = mapper.category_root_chain(db, "900")

    assert chain == ["900", "901"]


def _return_policy(**overrides: object) -> dict[str, object]:
    raw: dict[str, object] = {
        "returnsAccepted": True,
        "returnPeriod": {"value": 30, "unit": "DAY"},
        "returnShippingCostPayer": "SELLER",
    }
    raw.update(overrides)
    return raw


def test_return_policy_compliance_accepts_a_thirty_day_seller_paid_policy() -> None:
    assert mapper.return_policy_compliance(_return_policy()) == []


def test_return_policy_compliance_names_each_broken_term() -> None:
    short = mapper.return_policy_compliance(
        _return_policy(returnPeriod={"value": 14, "unit": "DAY"})
    )
    buyer = mapper.return_policy_compliance(_return_policy(returnShippingCostPayer="BUYER"))
    refused = mapper.return_policy_compliance(
        _return_policy(returnsAccepted=False, returnShippingCostPayer="BUYER")
    )

    assert short == ["the return window is 14 day(s) (eBay requires 30)"]
    assert buyer == ["return postage is paid by BUYER (eBay requires SELLER)"]
    assert refused == [
        "returns are not accepted",
        "return postage is paid by BUYER (eBay requires SELLER)",
    ]
    # Terms that are not a mapping are "nothing known", never a refusal.
    assert mapper.return_policy_compliance(None) == []

