"""Sell Metadata condition policies: parsing, the per-category cache and the API route.

The point of this module is the *cost* contract as much as the parsing: the Condition dropdown
must be able to ask eBay what a leaf category accepts exactly once, and publishing must then
answer that question locally.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from app.api.deps import ebay_client_dependency, settings_dependency
from app.core.exceptions import ValidationAppError
from app.services.ebay import metadata
from app.services.ebay.errors import EbayApiError

from ebay_factory import ITEM_CONDITIONS, FakeEbay, make_client, make_settings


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


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
def test_parsing_turns_ebay_ids_into_inventory_condition_enums() -> None:
    options = metadata.parse_item_conditions(ITEM_CONDITIONS)

    assert [(option.condition_id, option.condition_code, option.label) for option in options] == [
        (1000, "NEW", "New"),
        (3000, "USED_EXCELLENT", "Used"),
        (7000, "FOR_PARTS_OR_NOT_WORKING", "For parts or not working"),
    ]


def test_parsing_accepts_the_flat_shape_and_skips_grades_without_an_enum() -> None:
    """Responses vary: a bare ``itemConditions`` list, a grade eBay added later, junk."""
    options = metadata.parse_item_conditions(
        {
            "itemConditions": [
                {"conditionId": 3000},  # no description → eBay's default label for it
                {"conditionId": 3000, "conditionDescription": "Used"},  # duplicate
                {"conditionId": 9999, "conditionDescription": "Mint"},  # no ConditionEnum
                {"conditionDescription": "New"},  # no id at all
                "not-an-object",
            ]
        }
    )

    assert [(option.condition_id, option.condition_code, option.label) for option in options] == [
        (3000, "USED_EXCELLENT", "Used")
    ]


def test_parsing_an_empty_answer_is_an_empty_list() -> None:
    assert metadata.parse_item_conditions({}) == []
    assert metadata.parse_item_conditions({"itemConditionPolicies": []}) == []


# --------------------------------------------------------------------------- #
# Lookup + cache
# --------------------------------------------------------------------------- #
def test_the_lookup_costs_one_call_and_is_cached_per_marketplace_and_category() -> None:
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    first = metadata.get_item_conditions(ebay_client, "15687", settings=settings)
    assert [option.condition_code for option in first] == [
        "NEW",
        "USED_EXCELLENT",
        "FOR_PARTS_OR_NOT_WORKING",
    ]
    assert fake.condition_lookups == [{"filter": "categoryIds:15687"}]
    # The marketplace is part of the path, exactly as eBay documents it.
    assert "/sell/metadata/v1/marketplace/EBAY_GB/get_item_condition_policies" in fake.paths[-1]

    again = metadata.get_item_conditions(ebay_client, " 15687 ", settings=settings)
    assert again == first
    assert len(fake.condition_lookups) == 1  # cache hit: 0 further calls

    # A different category is a different question.
    metadata.get_item_conditions(ebay_client, "15688", settings=settings)
    assert len(fake.condition_lookups) == 2

    # So is the same category on another marketplace.
    metadata.get_item_conditions(
        ebay_client, "15687", settings=make_settings(ebay_marketplace_id="EBAY_US")
    )
    assert len(fake.condition_lookups) == 3


def test_refresh_forces_a_new_lookup() -> None:
    settings = make_settings()
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    metadata.get_item_conditions(ebay_client, "15687", settings=settings)
    metadata.get_item_conditions(ebay_client, "15687", settings=settings, refresh=True)

    assert len(fake.condition_lookups) == 2


def test_a_category_ebay_publishes_nothing_for_stays_uncached() -> None:
    settings = make_settings()
    fake = FakeEbay(item_conditions={})
    ebay_client = make_client(fake, settings)

    assert metadata.get_item_conditions(ebay_client, "15687", settings=settings) == []
    # Nothing to cache means the next visit asks again rather than believing "no conditions".
    assert metadata.cached_conditions(settings.ebay_marketplace_id, "15687") is None


def test_without_credentials_the_lookup_is_empty_and_free() -> None:
    settings = make_settings(ebay_client_id="", ebay_client_secret="", ebay_refresh_token="")
    fake = FakeEbay()

    options = metadata.get_item_conditions(
        make_client(fake, settings), "15687", settings=settings
    )

    assert options == []
    assert fake.requests == []


@pytest.mark.parametrize("category_id", ["", "   ", "shirts"])
def test_the_lookup_rejects_a_non_numeric_category_before_calling_ebay(category_id: str) -> None:
    settings = make_settings()
    fake = FakeEbay()

    with pytest.raises(ValidationAppError) as excinfo:
        metadata.get_item_conditions(make_client(fake, settings), category_id, settings=settings)

    assert excinfo.value.code == metadata.INVALID_CATEGORY_CODE
    assert fake.requests == []


def test_a_rejected_lookup_carries_ebays_reason_and_caches_nothing() -> None:
    settings = make_settings()
    fake = FakeEbay(metadata_failure_status=403)
    ebay_client = make_client(fake, settings)

    with pytest.raises(EbayApiError) as excinfo:
        metadata.get_item_conditions(ebay_client, "15687", settings=settings)

    assert excinfo.value.details["http_status"] == 403
    assert "403" in str(excinfo.value)
    assert metadata.cached_conditions(settings.ebay_marketplace_id, "15687") is None


# --------------------------------------------------------------------------- #
# API surface
# --------------------------------------------------------------------------- #
def test_conditions_endpoint_returns_ebays_labels_and_then_costs_nothing(client, ebay) -> None:
    fake, _ebay_client = ebay

    response = client.get("/api/v1/ebay/categories/15687/conditions")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["category_id"] == "15687"
    assert body["marketplace_id"] == "EBAY_US"
    assert body["cached"] is True
    assert body["items"] == [
        {"condition_id": 1000, "condition_code": "NEW", "label": "New"},
        {"condition_id": 3000, "condition_code": "USED_EXCELLENT", "label": "Used"},
        {
            "condition_id": 7000,
            "condition_code": "FOR_PARTS_OR_NOT_WORKING",
            "label": "For parts or not working",
        },
    ]
    assert fake.condition_lookups == [{"filter": "categoryIds:15687"}]

    # Every later read is served from the cache — the dropdown is free to ask again.
    calls_before = len(fake.requests)
    again = client.get("/api/v1/ebay/categories/15687/conditions")
    assert again.json()["items"] == body["items"]
    assert len(fake.requests) == calls_before


def test_conditions_endpoint_reports_a_rejected_lookup(client, ebay) -> None:
    fake, _ebay_client = ebay
    fake.metadata_failure_status = 403

    response = client.get("/api/v1/ebay/categories/15687/conditions")

    assert response.status_code == 502
    assert "403" in response.json()["error"]["message"]


def test_conditions_endpoint_is_empty_when_ebay_is_not_configured(client) -> None:
    """No credentials is not an error: the review UI keeps its preset grades."""
    settings = make_settings(ebay_client_id="", ebay_client_secret="", ebay_refresh_token="")
    fake = FakeEbay()
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: make_client(fake, settings)
    try:
        response = client.get("/api/v1/ebay/categories/15687/conditions")
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)

    assert response.status_code == 200, response.text
    assert response.json()["items"] == []
    assert response.json()["cached"] is False
    assert fake.requests == []


# --------------------------------------------------------------------------- #
# The durable cache (``ebay_category_conditions``, migration 0021)
# --------------------------------------------------------------------------- #
def test_a_lookup_with_a_session_persists_the_grades_for_the_next_process(db_session) -> None:
    """The publish worker never opens the dropdown: it must read the table, not the memory."""
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)

    options = metadata.get_item_conditions(ebay_client, "15687", settings=settings, db=db_session)
    db_session.commit()
    assert [option.condition_code for option in options] == [
        "NEW",
        "USED_EXCELLENT",
        "FOR_PARTS_OR_NOT_WORKING",
    ]

    # A restart: the in-process cache is gone, the table is not.
    metadata.reset_condition_cache()
    persisted = metadata.load_conditions(db_session, "EBAY_GB", "15687")

    assert persisted is not None
    assert [(item.condition_id, item.condition_code, item.label) for item in persisted] == [
        (1000, "NEW", "New"),
        (3000, "USED_EXCELLENT", "Used"),
        (7000, "FOR_PARTS_OR_NOT_WORKING", "For parts or not working"),
    ]
    # Warming the fast path again means a second lookup is free as well.
    assert metadata.cached_conditions("EBAY_GB", "15687") == persisted
    assert len(fake.condition_lookups) == 1


def test_the_second_process_asks_ebay_nothing(db_session) -> None:
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    fake = FakeEbay()
    ebay_client = make_client(fake, settings)
    metadata.get_item_conditions(ebay_client, "15687", settings=settings, db=db_session)
    db_session.commit()

    metadata.reset_condition_cache()
    again = metadata.get_item_conditions(
        ebay_client, "15687", settings=settings, db=db_session
    )

    assert [option.condition_id for option in again] == [1000, 3000, 7000]
    assert len(fake.condition_lookups) == 1


def test_an_empty_answer_persists_nothing_so_the_next_visit_asks_again(db_session) -> None:
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    fake = FakeEbay(item_conditions={})
    ebay_client = make_client(fake, settings)

    options = metadata.get_item_conditions(
        ebay_client, "15687", settings=settings, db=db_session
    )
    assert options == []
    db_session.commit()
    metadata.reset_condition_cache()

    assert metadata.load_conditions(db_session, "EBAY_GB", "15687") is None
    metadata.get_item_conditions(ebay_client, "15687", settings=settings, db=db_session)
    assert len(fake.condition_lookups) == 2


def test_storing_replaces_the_previous_grades_for_that_category(db_session) -> None:
    """A grade eBay stopped publishing must not linger in the table."""
    metadata.store_conditions(db_session, "EBAY_GB", "15687", _options(1000, 3000, 7000))
    metadata.store_conditions(db_session, "EBAY_GB", "15687", _options(1000, 3000))
    db_session.commit()

    persisted = metadata.load_conditions(db_session, "EBAY_GB", "15687")

    assert [item.condition_id for item in persisted or []] == [1000, 3000]
    # The other marketplace is a different question entirely.
    assert metadata.load_conditions(db_session, "EBAY_US", "15687") is None


def test_conditions_are_keyed_per_marketplace(db_session) -> None:
    metadata.store_conditions(db_session, "EBAY_GB", "15687", _options(1000))
    metadata.store_conditions(db_session, "EBAY_US", "15687", _options(1000, 3000))
    db_session.commit()

    gb = metadata.load_conditions(db_session, "ebay_gb", " 15687 ")
    us = metadata.load_conditions(db_session, "EBAY_US", "15687")

    assert [item.condition_id for item in gb or []] == [1000]
    assert [item.condition_id for item in us or []] == [1000, 3000]


def test_the_conditions_endpoint_persists_what_it_fetched(client, ebay, db_session) -> None:
    _fake, _ebay_client = ebay

    response = client.get("/api/v1/ebay/categories/15687/conditions")

    assert response.status_code == 200, response.text
    # The row is committed by the route, so it outlives this session's teardown.
    persisted = metadata.load_conditions(db_session, "EBAY_US", "15687")
    assert persisted is not None
    assert [item.condition_id for item in persisted] == [1000, 3000, 7000]


def _options(*condition_ids: int) -> list[metadata.ConditionOption]:
    """``ConditionOption`` rows for the ids given, labelled the way eBay does."""
    parsed = metadata.parse_item_conditions(ITEM_CONDITIONS)
    by_id = {option.condition_id: option for option in parsed}
    return [by_id[condition_id] for condition_id in condition_ids]

