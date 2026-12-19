"""OAuth caching, headers, retries and the call meter — all against ``MockTransport``."""

from __future__ import annotations

import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from app.core.config import locale_for_body
from app.services.ebay import EbayApiError, EbayAuthError, EbayClient, EbayNotConfiguredError
from app.services.ebay.auth import SELL_SCOPES, EbayAuthManager
from app.services.ebay.client import (
    describe_api_failure,
    errors_from_payload,
    format_ebay_errors,
)
from app.services.ebay.metering import CallTracker
from app.services.ebay.transport import (
    CONNECTION_RETRIES,
    DEFAULT_TIMEOUT_SECONDS,
    LOCAL_ADDRESS,
    build_http_client,
)

from ebay_factory import (
    ACCESS_TOKEN,
    COMMERCE_SCOPE,
    INVENTORY_PATH,
    MARKETING_SCOPE,
    OFFER_CURRENCY_ERROR,
    OFFER_PATH,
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


def test_a_token_minted_without_the_commerce_scope_falls_back_to_sell_scopes() -> None:
    fake = FakeEbay(token_rejects_commerce_scope=True)
    client = make_client(fake, make_settings())

    # The older token cannot be widened, but publishing must keep working.
    assert client.auth.token() == ACCESS_TOKEN

    # Tier 1 (everything), tier 2 (marketing), tier 3 (core): all ask for Commerce; only the
    # publisher-only tier (tier 4) drops it.
    first, marketing, core, last = fake.token_request_scopes
    assert COMMERCE_SCOPE in first
    assert MARKETING_SCOPE in first
    assert COMMERCE_SCOPE in marketing and MARKETING_SCOPE in marketing
    assert COMMERCE_SCOPE in core and MARKETING_SCOPE not in core
    assert COMMERCE_SCOPE not in last
    assert last == list(SELL_SCOPES)
    assert client.tracker.auth_calls == 4
    assert client.auth.has_marketing_scope is False


def test_a_token_minted_without_the_marketing_scope_falls_back_to_the_core_scopes() -> None:
    fake = FakeEbay(token_rejects_marketing_scope=True)
    client = make_client(fake, make_settings())

    # A pre-P6 refresh token keeps publishing working; only Promoted Listings needs re-auth.
    assert client.auth.token() == ACCESS_TOKEN

    # Tier 1 (everything) and tier 2 (marketing) are refused; tier 3 (core) succeeds.
    first, marketing, core = fake.token_request_scopes
    assert MARKETING_SCOPE in first
    assert MARKETING_SCOPE in marketing
    assert MARKETING_SCOPE not in core
    assert COMMERCE_SCOPE in core
    assert client.tracker.auth_calls == 3
    assert client.auth.has_marketing_scope is False


def test_a_full_grant_reports_the_marketing_scope() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    assert client.auth.has_marketing_scope is None  # never tried yet
    client.auth.token()
    assert client.auth.has_marketing_scope is True
    assert MARKETING_SCOPE in set(client.auth.granted_scopes or ())


def test_a_token_minted_without_the_commerce_scope_explains_the_fix() -> None:
    fake = FakeEbay(token_failure_status=400, token_failure_error="invalid_scope")
    client = make_client(fake, make_settings())

    with pytest.raises(EbayAuthError) as excinfo:
        client.auth.token()

    # Both exchanges are refused, so the hint must send the owner back to the bootstrap script
    # instead of leaving them with a bare "HTTP 400".
    message = str(excinfo.value)
    assert f"minted without {COMMERCE_SCOPE}" in message
    assert "ebay_oauth_bootstrap.py" in message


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


def test_item_locale_is_the_body_spelling_of_the_content_language() -> None:
    """One value, two spellings: the header keeps the hyphen, the JSON body uses ``_``."""
    settings = make_settings(ebay_marketplace_id="EBAY_GB")

    assert settings.ebay_content_language == "en-GB"
    assert settings.ebay_item_locale == "en_GB"
    assert locale_for_body(" en-GB ") == "en_GB"
    assert locale_for_body("en") == "en"  # a bare language tag is already valid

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


# --------------------------------------------------------------------------- #
# Error bodies: eBay's own reason, never a bare status code
# --------------------------------------------------------------------------- #
def test_a_rejected_bulk_call_reports_the_error_id_messages_and_parameters() -> None:
    """A 400 from ``bulk_create_offer`` must say *what* eBay rejected, not just "HTTP 400".

    eBay nestles those details inside ``responses[].errors[]`` on a 400, so the client has to
    look there — this is the exact body sandbox returned for a GB offer priced in USD.
    """
    fake = FakeEbay(offer_failure_status=400)
    client = make_client(fake, make_settings())

    with pytest.raises(EbayApiError) as excinfo:
        client.post(OFFER_PATH, {"requests": [{"sku": "SKU-0001"}]})

    message = str(excinfo.value)
    assert message.startswith(f"eBay POST {OFFER_PATH.lstrip('/')} failed with HTTP 400: ")
    assert "25016" in message  # errorId
    assert "The Invalid currency for channel value is invalid." in message  # message
    assert "paramPath=USD" in message  # parameters
    # eBay's error objects are kept verbatim for the ledger, and there is no body fallback.
    assert excinfo.value.errors == [OFFER_CURRENCY_ERROR]
    assert "body" not in excinfo.value.details
    assert excinfo.value.details["http_status"] == 400
    assert excinfo.value.details["endpoint"] == OFFER_PATH.lstrip("/")
    # The decoded body rides along so the bulk layer can keep its per-item verdicts.
    assert excinfo.value.payload["responses"][0]["sku"] == "SKU-0001"


def test_a_failed_call_without_an_errors_array_quotes_the_body() -> None:
    """eBay (or its gateway) sometimes answers with something that is not ``errors[]``."""
    fake = FakeEbay(
        offer_failure_status=400,
        offer_failure_text="Invalid request: merchantLocationKey 'primary' does not exist",
    )
    client = make_client(fake, make_settings())

    with pytest.raises(EbayApiError) as excinfo:
        client.post(OFFER_PATH, {"requests": []})

    message = str(excinfo.value)
    assert "failed with HTTP 400" in message
    assert "merchantLocationKey 'primary' does not exist" in message
    assert excinfo.value.errors == []
    assert excinfo.value.details["body"].startswith("Invalid request")


def test_errors_are_found_inside_the_bulk_responses_envelope() -> None:
    """A 400 from a bulk endpoint carries ``responses[].errors[]``, not a top-level array."""
    payload = {
        "responses": [
            {"statusCode": 400, "sku": "SKU-0001", "errors": [{"errorId": 25016}]},
            {"statusCode": 400, "sku": "SKU-0002"},
        ]
    }

    assert errors_from_payload(payload) == [{"errorId": 25016}]


def test_many_errors_are_summarised_after_the_first_three() -> None:
    errors = [{"errorId": index, "message": f"bad item {index}"} for index in range(1, 6)]

    text = format_ebay_errors(errors)

    assert text.count("bad item") == 3
    assert text.endswith("(+2 more)")


def test_a_single_error_object_is_accepted_instead_of_an_array() -> None:
    payload = {"errors": {"errorId": 25709, "message": "Bad key."}}

    assert errors_from_payload(payload) == [{"errorId": 25709, "message": "Bad key."}]

    # With no array to format, the body itself is quoted — the reason still survives.
    response = httpx.Response(400, json=payload)
    cited = describe_api_failure("POST", "sell/inventory/v1/bulk_create_offer", response, [])
    assert "failed with HTTP 400" in cited
    assert "25709" in cited
    assert "Bad key." in cited


def test_client_accepts_a_shared_tracker() -> None:
    tracker = CallTracker()
    client = EbayClient(make_settings(), http_client=None, tracker=tracker)

    assert client.tracker is tracker
    client.close()


# --------------------------------------------------------------------------- #
# Transport (macOS IPv6 stalls) & OAuth scopes
# --------------------------------------------------------------------------- #
def _pool_local_address(client: httpx.Client) -> str | None:
    """The local address the client's connection pool binds to (``None`` = unset)."""
    pool = getattr(client._transport, "_pool", None)
    return getattr(pool, "_local_address", None)


def test_factory_pins_ipv4_and_defaults_to_a_thirty_second_timeout() -> None:
    with build_http_client() as http:
        # 0.0.0.0 forces IPv4, so a macOS box without a working IPv6 route cannot stall.
        assert _pool_local_address(http) == "0.0.0.0" == LOCAL_ADDRESS
        assert http.timeout == httpx.Timeout(30.0) == httpx.Timeout(DEFAULT_TIMEOUT_SECONDS)


def test_the_transport_retries_dropped_connections_before_the_client_sees_them() -> None:
    with build_http_client() as http:
        pool = getattr(http._transport, "_pool", None)
        assert pool is not None
        assert pool._retries == CONNECTION_RETRIES == 2


def test_get_and_get_json_pass_extra_headers_through() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())
    extra = {"X-ebay-Signature-Key": "jwe-blob", "Signature-Input": "sig1=()"}

    client.get_json(INVENTORY_PATH, extra_headers=extra)

    request = fake.requests[-1]
    assert request.headers["x-ebay-signature-key"] == "jwe-blob"
    assert request.headers["signature-input"] == "sig1=()"
    assert request.headers["authorization"] == f"Bearer {ACCESS_TOKEN}"


def test_client_and_auth_manager_both_use_the_pinned_transport() -> None:
    settings = make_settings(ebay_request_timeout_seconds=30)
    client = EbayClient(settings)
    manager = EbayAuthManager(settings)

    try:
        assert _pool_local_address(client._http) == LOCAL_ADDRESS
        assert client._http.timeout == httpx.Timeout(30.0)
        # An auth manager built standalone must not fall back to plain httpx either.
        assert _pool_local_address(manager._http) == LOCAL_ADDRESS
        assert manager._http is not client._http
    finally:
        client.close()
        manager._http.close()


def test_timeout_setting_overrides_the_default() -> None:
    client = EbayClient(make_settings(ebay_request_timeout_seconds=7))

    try:
        assert client._http.timeout == httpx.Timeout(7.0)
    finally:
        client.close()


def test_injected_client_is_used_verbatim_so_tests_stay_offline() -> None:
    fake = FakeEbay()
    injected = httpx.Client(transport=httpx.MockTransport(fake.handler))
    client = EbayClient(make_settings(), http_client=injected)

    # No second client is built and the injected transport is left exactly as it was.
    assert client._http is injected
    assert _pool_local_address(injected) is None
    client.get(INVENTORY_PATH)
    assert fake.count(INVENTORY_PATH) == 1
    assert client._owns_http is False


def test_refresh_exchange_asks_for_the_commerce_scope() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    client.auth.token()

    token_request = next(r for r in fake.requests if r.url.path.endswith(TOKEN_PATH))
    scope = parse_qs(token_request.content.decode())["scope"][0]
    granted = scope.split()

    # The bare api_scope is what the Taxonomy endpoints (tree + aspects) require.
    assert "https://api.ebay.com/oauth/api_scope" in granted
    assert "https://api.ebay.com/oauth/api_scope/sell.inventory" in granted
    assert "https://api.ebay.com/oauth/api_scope/sell.account" in granted
    assert "https://api.ebay.com/oauth/api_scope/sell.fulfillment" in granted


def test_bootstrap_consent_url_requests_the_same_scopes() -> None:
    backend_root = str(Path(__file__).resolve().parents[1])
    if backend_root not in sys.path:
        sys.path.insert(0, backend_root)

    from app.services.ebay.auth import OAUTH_SCOPES
    from scripts.ebay_oauth_bootstrap import SCOPES, build_consent_url

    # One source of truth: the consent screen and the refresh exchange cannot diverge.
    assert SCOPES == OAUTH_SCOPES
    assert SCOPES[0] == "https://api.ebay.com/oauth/api_scope"

    url = build_consent_url(make_settings(ebay_env="sandbox"))
    parsed = urlparse(url)
    assert parsed.netloc == "auth.sandbox.ebay.com"
    assert parse_qs(parsed.query)["scope"][0].split() == list(SCOPES)
