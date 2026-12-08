"""Cache sync (policies, category tree, aspects) and the local category picker — offline."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import ebay_client_dependency, settings_dependency
from app.core.exceptions import ValidationAppError
from app.db.base import session_scope
from app.db.enums import AspectMode, EbayPolicyType
from app.services.ebay import account, mapper, taxonomy

from ebay_factory import (
    ASPECTS_PATH,
    FULFILLMENT_PATH,
    PAYMENT_PATH,
    RETURN_PATH,
    TREE_ID_PATH,
    FakeEbay,
    make_client,
    make_settings,
)

TREE_FETCH_PATH = "/commerce/taxonomy/v1/category_tree/0"


@pytest.fixture
def ebay(client) -> Iterator[tuple[FakeEbay, object]]:
    """App wired to the fake eBay transport for the duration of one test."""
    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    try:
        yield fake, ebay_client
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)


def _sync_all(fake: FakeEbay, settings) -> None:
    """Populate every cache directly through the services (no HTTP needed)."""
    ebay_client = make_client(fake, settings)
    with session_scope() as db:
        account.sync_policies(db, ebay_client, settings=settings)
        taxonomy.sync_categories(db, ebay_client, settings=settings)
        taxonomy.sync_category_aspects(db, ebay_client, ["15687"], settings=settings)


# --------------------------------------------------------------------------- #
# Policy sync
# --------------------------------------------------------------------------- #
def test_policy_sync_costs_three_calls_and_caches_every_type() -> None:
    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    with session_scope() as db:
        result = account.sync_policies(db, ebay_client, settings=settings)
        assert result.counts == {"FULFILLMENT": 2, "PAYMENT": 1, "RETURN": 1}
        assert result.total == 4
        # The first policy of each type becomes the default and is remembered in settings.
        assert result.defaults_applied == {
            "fulfillment": "60001",
            "payment": "70001",
            "return": "80001",
        }

    assert fake.count(FULFILLMENT_PATH) == 1
    assert fake.count(PAYMENT_PATH) == 1
    assert fake.count(RETURN_PATH) == 1
    assert ebay_client.tracker.api_calls == 3

    with session_scope() as db:
        rows = account.list_policies(db)
        assert {row.ebay_policy_id for row in rows} == {"60001", "60002", "70001", "80001"}
        defaults = {row.policy_type for row in rows if row.is_default}
        assert defaults == {
            EbayPolicyType.FULFILLMENT,
            EbayPolicyType.PAYMENT,
            EbayPolicyType.RETURN,
        }
        # And the publisher now resolves from the cache/settings instead of .env.
        resolved = mapper.resolve_policies(db, settings)
        assert resolved.fulfillment_policy_id == "60001"


def test_policy_sync_is_idempotent() -> None:
    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    with session_scope() as db:
        account.sync_policies(db, ebay_client, settings=settings)
    with session_scope() as db:
        second = account.sync_policies(db, ebay_client, settings=settings)
        assert second.defaults_applied == {}  # ids already stored
        assert len(account.list_policies(db)) == 4


# --------------------------------------------------------------------------- #
# Category tree
# --------------------------------------------------------------------------- #
def test_category_sync_flattens_the_tree_in_two_calls() -> None:
    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    with session_scope() as db:
        result = taxonomy.sync_categories(db, ebay_client, settings=settings)
        assert result.tree_id == "0"
        assert result.categories == 4
        assert result.tree_version == "134"

    # One call to discover the tree id, one to download it. Never more.
    assert fake.count(TREE_ID_PATH) == 1
    assert fake.count(TREE_FETCH_PATH) == 1
    assert ebay_client.tracker.api_calls == 2

    with session_scope() as db:
        rows, total = taxonomy.search_categories(db, None)
        by_id = {row.category_id: row for row in rows}
        assert total == 4
        assert by_id["15687"].full_path == "Clothing & Accessories > Men's T-Shirts"
        assert by_id["15687"].is_leaf is True
        assert by_id["11450"].is_leaf is False
        assert by_id["9355"].parent_category_id == "0"


# --------------------------------------------------------------------------- #
# Aspects
# --------------------------------------------------------------------------- #
def test_aspect_sync_caches_required_flags_and_allowed_values() -> None:
    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    with session_scope() as db:
        result = taxonomy.sync_category_aspects(db, ebay_client, ["15687"], settings=settings)
        assert result.aspects == 2
        assert result.per_category == {"15687": 2}

        cached = taxonomy.get_cached_aspects(db, "15687")
        aspects = {aspect.aspect_name: aspect for aspect in cached}
        brand = aspects["Brand"]
        assert brand.is_required is True
        assert brand.allowed_values == ["Nike", "Adidas"]
        assert brand.aspect_mode is AspectMode.SELECTION_ONLY
        size = aspects["Size"]
        assert size.is_required is False
        assert size.allowed_values is None

    assert fake.count(ASPECTS_PATH) == 1


def test_aspect_sync_refuses_more_than_ten_categories() -> None:
    settings = make_settings()
    ebay_client = make_client(FakeEbay(), settings)

    with session_scope() as db:
        with pytest.raises(ValidationAppError) as excinfo:
            taxonomy.sync_category_aspects(
                db, ebay_client, [str(index) for index in range(11)], settings=settings
            )

    assert excinfo.value.code == "TOO_MANY_CATEGORIES"


# --------------------------------------------------------------------------- #
# API surface
# --------------------------------------------------------------------------- #
def test_category_search_endpoint_filters_the_local_cache(client, ebay) -> None:
    fake, _ebay_client = ebay
    _sync_all(fake, make_settings())

    shirts = client.get("/api/v1/ebay/categories", params={"q": "shirt"})
    assert shirts.status_code == 200, shirts.text
    body = shirts.json()
    assert body["total"] == 1
    assert body["items"][0]["category_id"] == "15687"
    assert body["cached"] == 4

    by_id = client.get("/api/v1/ebay/categories", params={"q": "9355"})
    assert [item["category_id"] for item in by_id.json()["items"]] == ["9355"]

    empty = client.get("/api/v1/ebay/categories", params={"q": "jet ski"})
    assert empty.json()["items"] == []


def test_cached_aspects_endpoint_does_not_call_ebay(client, ebay) -> None:
    fake, _ebay_client = ebay
    _sync_all(fake, make_settings())
    calls_before = len(fake.requests)

    response = client.get("/api/v1/ebay/categories/15687/aspects")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["cached"] is True
    assert [item["aspect_name"] for item in body["items"]] == ["Brand", "Size"]
    assert body["items"][0]["allowed_values"] == ["Nike", "Adidas"]
    assert len(fake.requests) == calls_before


def test_sync_endpoints_and_policy_listing_are_wired(client, ebay) -> None:
    response = client.post("/api/v1/ebay/sync/policies")
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 4

    categories = client.post("/api/v1/ebay/sync/categories")
    assert categories.status_code == 200, categories.text
    assert categories.json()["categories"] == 4

    aspects = client.post("/api/v1/ebay/sync/aspects", json={"category_ids": ["15687"]})
    assert aspects.status_code == 200, aspects.text
    assert aspects.json()["aspects"] == 2

    policies = client.get("/api/v1/ebay/policies").json()
    assert len(policies["items"]) == 4
    assert policies["defaults"] == {
        "fulfillment": "60001",
        "payment": "70001",
        "return": "80001",
    }


def test_auth_status_reports_configuration_and_cache_freshness(client, ebay) -> None:
    fake, _ebay_client = ebay

    cold = client.get("/api/v1/ebay/auth/status")
    assert cold.status_code == 200, cold.text
    body = cold.json()
    assert body["configured"] is True
    assert body["environment"] == "sandbox"
    assert body["marketplace_id"] == "EBAY_US"
    assert body["content_language"] == "en-US"
    assert body["api_base_url"] == "https://api.sandbox.ebay.com"
    # Reading the status must never exchange a token.
    assert body["token_present"] is False
    assert fake.requests == []

    _sync_all(fake, make_settings())
    warm = client.get("/api/v1/ebay/auth/status").json()
    assert warm["policy_cache"]["items"] == 4
    assert warm["policy_cache"]["fetched_at"] is not None
    assert warm["category_cache"]["items"] == 4


def test_forced_token_refresh_is_one_call(client, ebay) -> None:
    response = client.post("/api/v1/ebay/auth/refresh")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["token_present"] is True
    assert body["seconds_remaining"] > 7000
    assert "access_token" not in body  # never leak the token to the frontend


def test_sync_aspects_requires_category_ids(client, ebay) -> None:
    response = client.post("/api/v1/ebay/sync/aspects", json={"category_ids": []})

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "NO_CATEGORIES_SELECTED"
