"""HTTP contract for the P5 comps routes: the free sold link and the 1-call asking snapshot.

The link route must never touch eBay (asserted against the fake's recorded requests) and the
snapshot route must spend exactly one Browse call — including when it degrades, because a
degraded answer still reports what it spent.
"""

from __future__ import annotations

from collections.abc import Iterator
from urllib.parse import parse_qs, urlparse

import pytest
from app.api.deps import (
    ebay_client_dependency,
    object_storage_dependency,
    settings_dependency,
)

from ebay_factory import (
    BROWSE_SEARCH_PATH,
    FakeEbay,
    comp_row,
    make_client,
    make_settings,
    make_storage,
)
from product_factory import make_product

COMPS = "/api/v1/ebay/comps"
LINK = f"{COMPS}/link"


@pytest.fixture
def ebay(client) -> Iterator[FakeEbay]:
    """Wire the app to the fake eBay and put the overrides back afterwards."""
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    storage = make_storage()

    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    overrides[object_storage_dependency] = lambda: storage
    try:
        yield fake
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)
        overrides.pop(object_storage_dependency, None)


def test_the_sold_link_is_built_locally_and_spends_nothing(client, inbox, ebay) -> None:
    product = make_product(
        client,
        inbox,
        title="Vintage 1994 Band Graphic T-Shirt, Black!",
        brand="Screen Stars",
        product_code="BIN-000123",
    )

    response = client.get(LINK, params={"product_id": product.product_id})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["product_id"] == product.product_id
    # Brand plus the opening title words: concise, and without the internal product code.
    assert body["query"] == "screen stars vintage 1994 band graphic t shirt"
    assert body["default_query"] == body["query"]
    assert "bin" not in body["query"] and "000123" not in body["query"]
    parsed = urlparse(body["url"])
    assert f"{parsed.netloc}{parsed.path}" == "www.ebay.co.uk/sch/i.html"
    params = parse_qs(parsed.query)
    assert params["_nkw"] == [body["query"]]
    assert params["LH_Sold"] == ["1"] and params["LH_Complete"] == ["1"]
    assert params["_sacat"] == ["15687"]
    assert "sold" in body["note"]
    assert ebay.requests == []


def test_the_sold_link_accepts_an_owner_typed_query(client, inbox, ebay) -> None:
    product = make_product(client, inbox, title="Cordless drill body only", brand="Makita")

    response = client.get(
        LINK, params={"product_id": product.product_id, "q": "  DHP482 — Makita, 18V  "}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query"] == "dhp482 makita 18v"
    # The generated phrase survives so the panel's Reset can go back to it.
    assert body["default_query"] == "makita cordless drill body only"
    assert parse_qs(urlparse(body["url"]).query)["_nkw"] == ["dhp482 makita 18v"]
    assert ebay.requests == []


@pytest.mark.parametrize("blank", ["", "   ", "!!!", "the of"])
def test_a_blank_or_symbol_only_override_falls_back_to_the_default(
    client, inbox, ebay, blank: str
) -> None:
    product = make_product(client, inbox, title="Vintage band tee", brand=None)

    body = client.get(LINK, params={"product_id": product.product_id, "q": blank}).json()

    assert body["query"] == body["default_query"] == "vintage band tee"
    assert body["url"] is not None

    snapshot = client.post(
        COMPS, params={"product_id": product.product_id}, json={"query": blank}
    ).json()
    assert snapshot["query"] == "vintage band tee"
    assert ebay.requests[-1].url.params["q"] == "vintage band tee"


def test_the_sold_link_for_an_untitled_draft_is_null_with_a_query(client, inbox, ebay) -> None:
    product = make_product(client, inbox, title=None, brand=None)

    body = client.get(LINK, params={"product_id": product.product_id}).json()

    assert body["query"] == ""
    assert body["default_query"] == ""
    assert body["url"] is None
    assert ebay.requests == []


def test_an_untitled_draft_can_still_be_searched_with_an_override(client, inbox, ebay) -> None:
    """No title, no brand — but the owner can type what to look for, on both routes."""
    product = make_product(client, inbox, title=None, brand=None)
    ebay.comp_items = [comp_row("Vintage band tee small", "18.00")]

    link = client.get(
        LINK, params={"product_id": product.product_id, "q": "Vintage Band Tee"}
    ).json()
    assert link["query"] == "vintage band tee"
    assert link["default_query"] == ""
    assert link["url"] is not None
    assert ebay.requests == []

    response = client.post(
        COMPS, params={"product_id": product.product_id}, json={"query": "Vintage Band Tee"}
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["available"] is True
    assert body["ebay_calls"] == 1
    assert body["query"] == "vintage band tee"
    assert body["link"]["url"] is not None
    assert ebay.requests[-1].url.params["q"] == "vintage band tee"


def test_the_sold_link_for_an_unknown_product_is_a_404(client, ebay) -> None:
    assert client.get(LINK, params={"product_id": 999_999}).status_code == 404


def test_a_snapshot_spends_one_browse_call_and_labels_the_prices(client, inbox, ebay) -> None:
    product = make_product(client, inbox, title="Vintage band tee", brand=None)
    ebay.comp_items = [
        comp_row("Vintage band tee small", "18.00"),
        comp_row("Vintage band tee medium", "24.99"),
        comp_row("Vintage band tee large", "31.50"),
    ]

    response = client.post(COMPS, params={"product_id": product.product_id, "limit": 10})

    assert response.status_code == 200, response.text
    body = response.json()
    assert ebay.count(BROWSE_SEARCH_PATH) == 1
    assert body["ebay_calls"] == 1
    assert body["available"] is True
    assert body["error"] is None
    assert body["kind"] == "active"
    assert "asking prices, not sold prices" in body["notice"]
    assert body["query"] == "vintage band tee"
    assert body["marketplace_id"] == "EBAY_GB"
    assert [item["price_cents"] for item in body["items"]] == [1800, 2499, 3150]
    assert body["median_price_cents"] == 2499
    assert body["low_price_cents"] == 1800
    assert body["high_price_cents"] == 3150
    assert body["items"][0]["condition"] == "Used"
    assert body["link"]["url"].startswith("https://www.ebay.co.uk/sch/i.html?_nkw=")
    # The search itself carried the fixed-price filter and the requested limit.
    params = ebay.requests[-1].url.params
    assert params["limit"] == "10"
    assert params["filter"] == "buyingOptions:{FIXED_PRICE}"


def test_a_snapshot_uses_the_query_override_for_the_search_and_the_link(
    client, inbox, ebay
) -> None:
    product = make_product(client, inbox, title="Cordless drill body only", brand="Makita")
    ebay.comp_items = [comp_row("Makita DHP482 18V body", "54.99")]

    response = client.post(
        COMPS,
        params={"product_id": product.product_id},
        json={"query": "  DHP482 — Makita, 18V  "},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["query"] == "dhp482 makita 18v"
    assert body["link"]["query"] == "dhp482 makita 18v"
    assert body["link"]["default_query"] == "makita cordless drill body only"
    assert body["ebay_calls"] == 1
    assert ebay.count(BROWSE_SEARCH_PATH) == 1
    assert ebay.requests[-1].url.params["q"] == "dhp482 makita 18v"
    assert parse_qs(urlparse(body["link"]["url"]).query)["_nkw"] == ["dhp482 makita 18v"]


def test_a_snapshot_body_only_accepts_query(client, inbox, ebay) -> None:
    product = make_product(client, inbox, title="Vintage band tee", brand=None)

    response = client.post(
        COMPS, params={"product_id": product.product_id}, json={"q": "vintage band tee"}
    )

    assert response.status_code == 422, response.text
    assert ebay.requests == []


def test_a_refused_browse_call_degrades_but_keeps_the_sold_link(client, inbox, ebay) -> None:
    """No Browse approval must not take the panel down — the sold link still answers."""
    product = make_product(client, inbox, title="Vintage band tee", brand=None)
    ebay.comps_failure_status = 403

    response = client.post(COMPS, params={"product_id": product.product_id})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["available"] is False
    assert body["error"]
    assert body["items"] == []
    assert body["median_price_cents"] is None
    # The attempt is metered (the tracker records before the request goes out).
    assert body["ebay_calls"] == 1
    assert ebay.count(BROWSE_SEARCH_PATH) == 1
    assert body["link"]["url"] is not None


def test_an_untitled_product_spends_no_call_and_says_why(client, inbox, ebay) -> None:
    product = make_product(client, inbox, title=None, brand=None)

    response = client.post(COMPS, params={"product_id": product.product_id})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["available"] is False
    assert "title" in body["error"]
    assert body["ebay_calls"] == 0
    assert ebay.requests == []


def test_the_snapshot_for_an_unknown_product_is_a_404(client, ebay) -> None:
    response = client.post(COMPS, params={"product_id": 999_999})

    assert response.status_code == 404
    assert ebay.requests == []
