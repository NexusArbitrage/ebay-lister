"""HTTP contract for ``/api/v1/pricing`` — assumptions, quote, and the zero-call promise.

The app is the real one; only the eBay client and settings boundaries are swapped for the fake
transport. Every response is then checked *and* the fake's recorded requests must stay empty:
a margin is arithmetic over one stored row, so a price preview that quietly fetched something
would be a bug, not a slow path.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import ebay_client_dependency, settings_dependency

from ebay_factory import FakeEbay, make_client, make_settings

PRICING = "/api/v1/pricing"
SETTINGS = "/api/v1/settings"

POSTAGE_SLUGS = ["large_letter", "small_parcel", "medium_parcel", "tracked"]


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


def _defaults(client) -> dict:
    response = client.get(f"{PRICING}/defaults")
    assert response.status_code == 200, response.text
    return response.json()


def _quote(client, **body: object) -> dict:
    response = client.post(f"{PRICING}/quote", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_defaults_are_seeded_and_labelled_from_the_postage_document(client, ebay) -> None:
    body = _defaults(client)

    assert body["currency"] == "GBP"
    assert body["final_value_fee_percent"] == 12.8
    assert body["fixed_fee_cents"] == 30
    assert body["ad_rate_percent"] == 0.0
    assert body["default_preset"] == "small_parcel"
    assert body["description"].startswith("UK margin assumptions")
    # One row per parcel class, in the order P3's document lists them, with P3's labels.
    assert [item["preset"] for item in body["postage"]] == POSTAGE_SLUGS
    assert {item["preset"]: item["label"] for item in body["postage"]}["small_parcel"] == (
        "Small Parcel"
    )
    assert [item["is_default"] for item in body["postage"]] == [False, True, False, False]
    assert ebay.requests == []


def test_saving_the_assumptions_round_trips(client, ebay) -> None:
    response = client.put(
        f"{PRICING}/defaults",
        json={
            "final_value_fee_percent": 15,
            "fixed_fee_cents": 35,
            "ad_rate_percent": 2.5,
            "postage": [
                {"preset": "small_parcel", "cost_cents": 320, "charged_cents": 350},
            ],
        },
    )
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved["final_value_fee_percent"] == 15.0
    assert saved["fixed_fee_cents"] == 35
    assert saved["ad_rate_percent"] == 2.5
    postage = {item["preset"]: item for item in saved["postage"]}
    assert postage["small_parcel"]["cost_cents"] == 320
    assert postage["small_parcel"]["charged_cents"] == 350
    # The built-ins the card did not send survive, so a lookup cannot miss them.
    assert sorted(postage) == sorted(POSTAGE_SLUGS)
    assert postage["large_letter"]["cost_cents"] == 165
    assert _defaults(client)["final_value_fee_percent"] == 15.0
    assert ebay.requests == []


def test_an_extra_parcel_class_survives_a_rates_only_save(client, ebay) -> None:
    document = _defaults(client)
    document["postage"].append(
        {"preset": "pallet", "label": "Pallet", "cost_cents": 4500, "charged_cents": 4900}
    )
    put = client.put(f"{SETTINGS}/pricing.margin_defaults", json={"value": _as_document(document)})
    assert put.status_code == 200, put.text

    response = client.put(
        f"{PRICING}/defaults",
        json={"final_value_fee_percent": 11.0, "fixed_fee_cents": 30, "ad_rate_percent": 0},
    )
    assert response.status_code == 200, response.text
    assert "pallet" in {item["preset"] for item in response.json()["postage"]}


def _as_document(body: dict) -> dict:
    """The GET payload rewritten as the stored JSON document."""
    return {
        "currency": body["currency"],
        "final_value_fee_percent": body["final_value_fee_percent"],
        "fixed_fee_cents": body["fixed_fee_cents"],
        "ad_rate_percent": body["ad_rate_percent"],
        "postage": {
            item["preset"]: {
                "cost_cents": item["cost_cents"],
                "charged_cents": item["charged_cents"],
            }
            for item in body["postage"]
        },
    }


def test_a_percentage_outside_zero_to_hundred_is_rejected(client, ebay) -> None:
    response = client.put(
        f"{PRICING}/defaults",
        json={"final_value_fee_percent": 150, "fixed_fee_cents": 30, "ad_rate_percent": 0},
    )
    assert response.status_code == 422
    assert _defaults(client)["final_value_fee_percent"] == 12.8


def test_negative_pence_is_rejected(client, ebay) -> None:
    response = client.put(
        f"{PRICING}/defaults",
        json={"final_value_fee_percent": 12.8, "fixed_fee_cents": -1, "ad_rate_percent": 0},
    )
    assert response.status_code == 422


def test_the_settings_table_can_still_write_the_raw_row(client, ebay) -> None:
    document = _as_document(_defaults(client))
    document["final_value_fee_percent"] = 13.0

    response = client.put(f"{SETTINGS}/pricing.margin_defaults", json={"value": document})
    assert response.status_code == 200, response.text
    assert _defaults(client)["final_value_fee_percent"] == 13.0



def test_quote_prices_one_item_with_zero_ebay_calls(client, ebay) -> None:
    body = _quote(client, price_cents=2000, cost_cents=400, postage_preset="small_parcel")

    assert body["gross_cents"] == 2295
    assert body["final_value_fee_cents"] == 294
    assert body["total_fees_cents"] == 324
    assert body["postage_cost_cents"] == 295
    assert body["net_profit_cents"] == 1276
    assert body["margin_percent"] == 55.6
    assert body["roi_percent"] == 319.0
    assert body["break_even_price_cents"] == 536
    assert ebay.requests == []


def test_quote_without_a_cost_reports_unknown_not_zero(client, ebay) -> None:
    body = _quote(client, price_cents=2000, postage_preset="small_parcel")

    assert body["cost_cents"] is None
    assert body["cost_known"] is False
    assert body["total_fees_cents"] == 324
    assert body["net_profit_cents"] is None
    assert body["margin_percent"] is None
    assert body["roi_percent"] is None


def test_quote_without_a_price_still_offers_a_break_even(client, ebay) -> None:
    body = _quote(client, cost_cents=400, postage_preset="small_parcel")

    assert body["gross_cents"] is None
    assert body["total_fees_cents"] is None
    assert body["net_profit_cents"] is None
    assert body["break_even_price_cents"] == 536


def test_quote_uses_the_stored_assumptions(client, ebay) -> None:
    client.put(
        f"{PRICING}/defaults",
        json={"final_value_fee_percent": 0, "fixed_fee_cents": 0, "ad_rate_percent": 0},
    )
    body = _quote(client, price_cents=2000, cost_cents=400, postage_preset="small_parcel")

    # No fees at all now, so net is gross minus postage and COGS.
    assert body["total_fees_cents"] == 0
    assert body["net_profit_cents"] == 2295 - 295 - 400


def test_quote_without_a_preset_prices_under_the_account_default(client, ebay) -> None:
    body = _quote(client, price_cents=2000, cost_cents=400)

    assert body["postage_preset"] == "small_parcel"
    assert body["postage_cost_source"] == "preset"


def test_quote_honours_a_product_postage_estimate(client, ebay) -> None:
    body = _quote(client, price_cents=2000, cost_cents=400, postage_cost_cents=700)

    assert body["postage_cost_source"] == "product"
    assert body["postage_cost_cents"] == 700
    assert body["net_profit_cents"] == 1276 - (700 - 295)


def test_quote_rejects_a_negative_price(client, ebay) -> None:
    response = client.post(f"{PRICING}/quote", json={"price_cents": -1, "cost_cents": 0})
    assert response.status_code == 422
    assert ebay.requests == []
