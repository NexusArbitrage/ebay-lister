"""OAuth caching, headers, retries and the call meter — all against ``MockTransport``."""

from __future__ import annotations

import pytest
from app.services.ebay import EbayApiError, EbayAuthError, EbayClient, EbayNotConfiguredError
from app.services.ebay.metering import CallTracker

from ebay_factory import (
    ACCESS_TOKEN,
    INVENTORY_PATH,
    TOKEN_PATH,
    FakeEbay,
    make_client,
    make_settings,
)


# --------------------------------------------------------------------------- #
# Auth
# --------------------------------------------------------------------------- #
def test_token_is_exchanged_once_and_reused() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    assert client.auth.token() == ACCESS_TOKEN
    assert client.auth.token() == ACCESS_TOKEN

    assert fake.count(TOKEN_PATH) == 1
    assert client.tracker.auth_calls == 1
    # An auth call is not a publish call, so the ledger's API counter stays clean.
    assert client.tracker.api_calls == 0


def test_force_refresh_spends_one_more_auth_call() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    client.auth.token()
    client.auth.token(force=True)

    assert fake.count(TOKEN_PATH) == 2
    assert client.tracker.auth_calls == 2


def test_missing_credentials_raise_before_any_request() -> None:
    fake = FakeEbay()
    settings = make_settings(ebay_client_id="", ebay_client_secret="", ebay_refresh_token="")
    client = make_client(fake, settings)

    with pytest.raises(EbayNotConfiguredError) as excinfo:
        client.auth.token()

    assert excinfo.value.code == "EBAY_NOT_CONFIGURED"
    assert fake.requests == []


def test_rejected_refresh_token_is_reported_with_the_reason() -> None:
    fake = FakeEbay(token_failure_status=400)
    client = make_client(fake, make_settings())

    with pytest.raises(EbayAuthError) as excinfo:
        client.auth.token()

    assert "invalid_grant" in str(excinfo.value.details["body"])
    assert excinfo.value.details["environment"] == "sandbox"


def test_token_expiry_is_margin_adjusted() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())
    client.auth.token()

    token = client.auth.cached
    assert token is not None
    assert token.lifetime_seconds == 7200
    # Usable now, and reported with a useful remaining lifetime.
    assert token.is_expired() is False
    assert token.seconds_remaining() > 7000


# --------------------------------------------------------------------------- #
# Headers
# --------------------------------------------------------------------------- #
def test_headers_carry_bearer_token_and_marketplace_language() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings(ebay_marketplace_id="EBAY_US"))

    client.get("/sell/account/v1/fulfillment_policy", params={"marketplace_id": "EBAY_US"})

    sent = fake.requests[-1].headers
    assert sent["authorization"] == f"Bearer {ACCESS_TOKEN}"
    assert sent["content-language"] == "en-US"
    assert sent["x-ebay-c-marketplace-id"] == "EBAY_US"


def test_content_language_follows_the_marketplace() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings(ebay_marketplace_id="EBAY_GB"))

    client.get("/sell/account/v1/payment_policy")

    assert fake.requests[-1].headers["content-language"] == "en-GB"


def test_sandbox_and_production_use_different_hosts() -> None:
    sandbox = make_client(FakeEbay(), make_settings(ebay_env="sandbox"))
    production = make_client(FakeEbay(), make_settings(ebay_env="production"))

    assert sandbox.base_url == "https://api.sandbox.ebay.com"
    assert production.base_url == "https://api.ebay.com"


# --------------------------------------------------------------------------- #
# Retries & the meter
# --------------------------------------------------------------------------- #
def test_rate_limited_call_is_retried_and_both_attempts_are_metered() -> None:
    fake = FakeEbay(status_sequence=[429])
    client = make_client(fake, make_settings(ebay_max_retries=1))

    response = client.post(INVENTORY_PATH, {"requests": []})

    assert response.status_code == 200
    assert fake.count(INVENTORY_PATH) == 2
    assert client.tracker.api_calls == 2
    assert client.tracker.calls_to(INVENTORY_PATH.lstrip("/")) == 2


def test_server_error_is_retried_once_then_succeeds() -> None:
    fake = FakeEbay(status_sequence=[503])
    client = make_client(fake, make_settings(ebay_max_retries=1))

    response = client.post(INVENTORY_PATH, {"requests": []})

    assert response.status_code == 200
    assert fake.count(INVENTORY_PATH) == 2
    assert client.tracker.api_calls == 2


def test_retries_are_bounded_then_the_error_surfaces() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings(ebay_max_retries=0))

    # A raw 400 (not a per-item bulk error) must surface as EbayApiError, never be retried.
    fake.status_sequence = [400]
    with pytest.raises(EbayApiError) as excinfo:
        client.post(INVENTORY_PATH, {"requests": []})

    assert excinfo.value.http_status == 400
    assert excinfo.value.errors[0]["errorId"] == 1001
    assert fake.count(INVENTORY_PATH) == 1


def test_client_accepts_a_shared_tracker() -> None:
    tracker = CallTracker()
    client = EbayClient(make_settings(), http_client=None, tracker=tracker)

    assert client.tracker is tracker
    client.close()
