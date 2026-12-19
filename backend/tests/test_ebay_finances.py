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
    EbayDigitalSignatureError,
    FinancesMarketplaceUnsupportedError,
    FinancesScopeMissingError,
)

from ebay_factory import (
    FINANCES_SCOPE,
    MARKETING_SCOPE,
    FakeEbay,
    make_client,
    make_settings,
    make_signing_key,
    payout_row,
    uk_payout_transactions,
    verify_signature,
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


def test_a_configured_signing_key_signs_every_finances_request() -> None:
    key = make_signing_key()
    fake = FakeEbay(payouts=[payout_row()])
    client = make_client(fake, key.settings())

    finances.list_payouts(client, window_start=WINDOW_START, window_end=WINDOW_END, max_pages=1)

    entry = fake.finances_requests[0]
    headers = entry["headers"]
    assert headers["x-ebay-signature-key"] == key.jwe
    assert headers["x-ebay-enforce-signature"] == "true"
    assert headers["signature-input"].startswith('sig1=("x-ebay-signature-key"')
    assert headers["signature"].startswith("sig1=:")
    assert "content-digest" not in headers
    # The same base eBay would rebuild from the wire request verifies against the public key.
    verify_signature(key, "GET", f"https://{entry['host']}{entry['path']}", headers)


def test_without_a_signing_key_finances_requests_go_out_unsigned() -> None:
    fake = FakeEbay(payouts=[payout_row()])
    client = _client(fake)

    finances.list_payouts(client, window_start=WINDOW_START, window_end=WINDOW_END, max_pages=1)

    headers = fake.finances_requests[0]["headers"]
    assert "signature" not in headers
    assert "signature-input" not in headers
    assert "x-ebay-signature-key" not in headers


def test_signed_headers_cover_relative_paths_and_absolute_next_urls() -> None:
    key = make_signing_key()
    client = make_client(FakeEbay(), key.settings())

    relative = finances.request_url(client, finances.PAYOUTS_PATH)
    assert relative == "https://apiz.sandbox.ebay.com/sell/finances/v1/payout"
    assert finances.request_url(client, "sell/finances/v1/payout") == relative
    next_url = f"{relative}?limit=100&offset=100"
    assert finances.request_url(client, next_url) == next_url

    for url in (relative, next_url):
        headers = finances.signed_headers(client, "GET", url)
        verify_signature(key, "GET", url, headers)


def test_an_absolute_next_url_is_fetched_on_apiz_and_signed_over_its_own_path() -> None:
    key = make_signing_key()
    fake = FakeEbay(payouts=[payout_row()])
    client = make_client(fake, key.settings())
    url = f"{client.finances_base_url}{finances.PAYOUTS_PATH}"

    payload = finances._get_json(
        client,
        url,
        {
            "limit": 100,
            "offset": 0,
            "filter": finances.date_range_filter("payoutDate", WINDOW_START, WINDOW_END),
        },
    )

    assert payload["payouts"][0]["payoutId"] == "PAYOUT-UK-1"
    entry = fake.finances_requests[0]
    assert entry["host"] == "apiz.sandbox.ebay.com"
    assert entry["path"] == finances.PAYOUTS_PATH
    verify_signature(key, "GET", f"https://{entry['host']}{entry['path']}", entry["headers"])


def test_a_403_with_a_signature_error_id_is_the_digital_signature_conflict() -> None:
    fake = FakeEbay(
        finances_failure_status=403,
        finances_failure_errors=[
            {"errorId": 215001, "message": "Missing x-ebay-signature-key header."}
        ],
    )
    client = _client(fake)

    with pytest.raises(EbayDigitalSignatureError) as excinfo:
        finances.list_payouts(client, window_start=WINDOW_START, window_end=WINDOW_END)

    assert excinfo.value.code == "EBAY_DIGITAL_SIGNATURE_REQUIRED"
    assert excinfo.value.status_code == 409
    assert excinfo.value.details is not None
    assert excinfo.value.details["signing_configured"] is False


def test_a_403_whose_body_says_signature_is_not_reported_as_a_missing_scope() -> None:
    key = make_signing_key()
    fake = FakeEbay(
        finances_failure_status=403,
        finances_failure_errors=[{"message": "The request signature is invalid."}],
    )
    client = make_client(fake, key.settings())

    # The funds-summary call is the one a sync degrades on; a signature refusal there must
    # still surface (EbayDigitalSignatureError is not an EbayApiError).
    with pytest.raises(EbayDigitalSignatureError) as excinfo:
        finances.seller_funds_summary(client)

    assert excinfo.value.details is not None
    assert excinfo.value.details["signing_configured"] is True
