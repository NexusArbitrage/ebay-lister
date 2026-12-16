"""Transport tests for :mod:`app.services.ebay.finances` — the ``apiz`` host, paging, scopes.

The fake refuses Sell Finances on the ``api`` host, requires the marketplace header and a
``filter`` on the collections, and counts every request — so the host routing, the pagination
walk and the 4-tier OAuth fallback are proven rather than assumed.
"""

from __future__ import annotations

from datetime import datetime

import pytest
from app.services.ebay import auth, finances
from app.services.ebay.errors import (
    EbayApiError,
    FinancesMarketplaceUnsupportedError,
    FinancesScopeMissingError,
)

from ebay_factory import (
    FINANCES_SCOPE,
    MARKETING_SCOPE,
    FakeEbay,
    make_client,
    make_settings,
    payout_row,
    uk_payout_transactions,
)

WINDOW_START = datetime(2026, 9, 11, 0, 0, 0)
WINDOW_END = datetime(2026, 12, 10, 0, 0, 0)


def _client(fake: FakeEbay):
    return make_client(fake, make_settings())


def test_list_payouts_pages_on_the_apiz_host_and_meters_each_page() -> None:
    fake = FakeEbay(payouts=[payout_row("PAYOUT-UK-1"), payout_row("PAYOUT-UK-2", amount="5.00")])
    client = _client(fake)

    collection = finances.list_payouts(
        client, window_start=WINDOW_START, window_end=WINDOW_END, page_size=1, max_pages=5
    )

    assert [row["payoutId"] for row in collection.items] == ["PAYOUT-UK-1", "PAYOUT-UK-2"]
    # Two full 1-item pages, then an empty page proves the end (a short page ends the walk).
    assert collection.pages == 3
    assert client.tracker.api_calls == 3
    assert {entry["host"] for entry in fake.finances_requests} == {"apiz.sandbox.ebay.com"}
    assert all(
        entry["params"]["filter"]
        == "payoutDate:[2026-09-11T00:00:00.000Z..2026-12-10T00:00:00.000Z]"
        for entry in fake.finances_requests
    )
    assert [entry["params"]["offset"] for entry in fake.finances_requests] == ["0", "1", "2"]


def test_list_transactions_filters_by_transaction_date() -> None:
    fake = FakeEbay(transactions=uk_payout_transactions())
    client = _client(fake)

    collection = finances.list_transactions(
        client, window_start=WINDOW_START, window_end=WINDOW_END, page_size=100, max_pages=5
    )

    assert len(collection.items) == 5
    assert collection.pages == 1
    assert client.tracker.api_calls == 1
    assert fake.finances_requests[0]["path"] == finances.TRANSACTIONS_PATH
    assert fake.finances_requests[0]["params"]["filter"].startswith("transactionDate:[")


def test_empty_collections_and_a_204_funds_summary_are_empty_not_errors() -> None:
    fake = FakeEbay(funds_summary_empty=True)
    client = _client(fake)

    payouts = finances.list_payouts(
        client, window_start=WINDOW_START, window_end=WINDOW_END, max_pages=2
    )
    transactions = finances.list_transactions(
        client, window_start=WINDOW_START, window_end=WINDOW_END, max_pages=2
    )
    funds = finances.seller_funds_summary(client)

    assert payouts.items == []
    assert transactions.items == []
    assert funds == {}
    assert client.tracker.api_calls == 3


def test_get_payout_is_exactly_one_call_and_rejects_an_unsafe_id() -> None:
    fake = FakeEbay(payouts=[payout_row("PAYOUT-UK-1")])
    client = _client(fake)

    payload = finances.get_payout(client, "PAYOUT-UK-1")

    assert payload["payoutId"] == "PAYOUT-UK-1"
    assert client.tracker.api_calls == 1
    assert fake.finances_requests[0]["path"] == "/sell/finances/v1/payout/PAYOUT-UK-1"
    with pytest.raises(ValueError):
        finances.get_payout(client, "PAYOUT/../evil")


def test_seller_funds_summary_is_one_call_with_the_marketplace_header() -> None:
    fake = FakeEbay()
    client = _client(fake)

    payload = finances.seller_funds_summary(client)

    assert payload["availableFunds"]["value"] == "412.37"
    assert client.tracker.api_calls == 1
    request = fake.requests[-1]
    assert request.headers["x-ebay-c-marketplace-id"] == "EBAY_US"
    assert request.headers["authorization"] == "Bearer fake-access-token"


def test_the_api_host_refuses_finances_paths() -> None:
    """A wrong base (``api`` instead of ``apiz``) is what production would 404 on."""
    fake = FakeEbay(payouts=[payout_row()])
    client = _client(fake)

    with pytest.raises(EbayApiError) as excinfo:
        client.get_json(finances.PAYOUTS_PATH)

    assert excinfo.value.http_status == 404
    assert fake.finances_count() == 1  # the request reached the fake, on the wrong host


def test_a_finances_403_is_a_typed_scope_conflict() -> None:
    fake = FakeEbay(finances_failure_status=403)
    client = _client(fake)

    with pytest.raises(FinancesScopeMissingError) as excinfo:
        finances.list_payouts(client, window_start=WINDOW_START, window_end=WINDOW_END)

    assert excinfo.value.code == "FINANCES_SCOPE_MISSING"
    assert excinfo.value.status_code == 409


def test_the_marketplace_guard_refuses_what_finances_does_not_serve() -> None:
    assert finances.supported_marketplace(make_settings(ebay_marketplace_id="EBAY_GB")) == "EBAY_GB"
    with pytest.raises(FinancesMarketplaceUnsupportedError) as excinfo:
        finances.supported_marketplace(make_settings(ebay_marketplace_id="EBAY_PL"))
    assert excinfo.value.code == "FINANCES_MARKETPLACE_UNSUPPORTED"
    assert excinfo.value.status_code == 422


def test_the_scope_tiers_keep_marketing_above_core() -> None:
    assert auth.FINANCES_SCOPE == FINANCES_SCOPE
    assert FINANCES_SCOPE in auth.OAUTH_SCOPES
    assert MARKETING_SCOPE in auth.OAUTH_SCOPES
    assert auth.MARKETING_SCOPES == (*auth.CORE_SCOPES, auth.MARKETING_SCOPE)
    assert auth.SCOPE_TIERS == (
        auth.OAUTH_SCOPES,
        auth.MARKETING_SCOPES,
        auth.CORE_SCOPES,
        auth.SELL_SCOPES,
    )


def test_a_token_with_marketing_but_no_finances_falls_back_to_the_marketing_tier() -> None:
    """The new tier is the point: falling past Marketing would silently drop Promoted Listings."""
    fake = FakeEbay(token_rejects_finances_scope=True)
    client = _client(fake)

    client.auth.token()

    # Tier 1 (everything, incl. Finances) refused; tier 2 (core + marketing) accepted.
    assert fake.token_request_scopes == [
        list(auth.OAUTH_SCOPES),
        list(auth.MARKETING_SCOPES),
    ]
    assert client.auth.has_marketing_scope is True
    assert client.auth.has_finances_scope is False
    assert client.auth.granted_scopes == auth.MARKETING_SCOPES


def test_the_scope_guard_refuses_before_spending_a_call() -> None:
    fake = FakeEbay(token_rejects_finances_scope=True)
    client = _client(fake)
    client.auth.token()
    calls_before = client.tracker.api_calls

    with pytest.raises(FinancesScopeMissingError):
        finances.scope_guard(client)

    assert client.tracker.api_calls == calls_before
    assert fake.finances_count() == 0


def test_a_marketing_only_token_keeps_falling_back_to_core() -> None:
    """The pre-P9 Marketing tier is tried before the core tier (regression guard)."""
    fake = FakeEbay(token_rejects_marketing_scope=True)
    client = _client(fake)

    client.auth.token()

    assert fake.token_request_scopes == [
        list(auth.OAUTH_SCOPES),
        list(auth.MARKETING_SCOPES),
        list(auth.CORE_SCOPES),
    ]
    assert client.auth.has_marketing_scope is False
    assert client.auth.has_finances_scope is False
