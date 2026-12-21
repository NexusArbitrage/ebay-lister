"""The Dotb HTTP client: reads, metering, error mapping, retries and the write refusal."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from app.services.vinted.base import ORDERS_INCLUDE, VintedProvider
from app.services.vinted.dotb import DotbVintedClient
from app.services.vinted.errors import (
    VintedApiError,
    VintedAuthError,
    VintedNotConfiguredError,
    VintedScopeMissingError,
    VintedWriteDisabledError,
)

from vinted_factory import (
    API_PREFIX,
    FakeDotb,
    account_payload,
    event_payload,
    make_exploding_client,
    make_vinted_client,
    make_vinted_settings,
    order_payload,
)

WRITE_CALLS: list[tuple[str, tuple[Any, ...]]] = [
    ("create_item", ({"title": "x"},)),
    ("update_item", ("item-1", {"title": "x"})),
    ("delete_item", ("item-1",)),
    ("schedule_publish", ("item-1", {"publish": True})),
    ("cancel_scheduled_publish", ("item-1",)),
    ("schedule_bulk_publish", ({"items": []},)),
    ("pack_order", ("order-1",)),
    ("unpack_order", ("order-1",)),
    ("order_shipping_label", ("order-1",)),
    ("set_order_note", ("order-1", "a note")),
]


def test_list_accounts_sends_the_bearer_token_and_counts_one_call() -> None:
    fake = FakeDotb(accounts=[account_payload()])
    client = make_vinted_client(fake)

    accounts = client.list_accounts()

    assert accounts == [account_payload()]
    assert client.calls == 1
    assert client.calls_by_endpoint == {"/accounts": 1}
    request = fake.find("GET", f"{API_PREFIX}/accounts")[0]
    assert request.header("authorization") == "Bearer test-dotb-token"
    assert request.header("accept") == "application/json"


def test_list_orders_passes_the_window_sort_and_include() -> None:
    fake = FakeDotb(orders=[order_payload(), order_payload(order_id="other")])
    client = make_vinted_client(fake)

    page = client.list_orders(from_date="2026-10-20", limit=100, sort="order_date")

    assert len(page.data) == 2
    assert page.has_more is False
    assert page.next_cursor is None
    query = fake.find("GET", f"{API_PREFIX}/orders")[0]
    # The fake caps a page at 2 rows; the request still asks Dotb for 100.
    assert query.query_one("limit") == "100"
    assert query.query_one("from") == "2026-10-20"
    assert query.query_one("sort") == "order_date"
    assert query.query_one("include") == ORDERS_INCLUDE
    # Blank parameters are dropped rather than sent as `cursor=`.
    assert query.query_one("cursor") is None


def test_list_orders_follows_the_keyset_cursor() -> None:
    fake = FakeDotb(
        orders=[order_payload(order_id=f"order-{index}") for index in range(5)],
        max_page_size=2,
    )
    client = make_vinted_client(fake)

    page = client.list_orders(limit=100)

    assert [row["id"] for row in page.data] == ["order-0", "order-1"]
    assert page.has_more is True
    assert page.next_cursor == "2"

    second = client.list_orders(limit=100, cursor=page.next_cursor)

    assert [row["id"] for row in second.data] == ["order-2", "order-3"]
    assert client.calls == 2


def test_get_order_asks_for_the_optional_blocks() -> None:
    fake = FakeDotb(order_details={"ord-1": order_payload(order_id="ord-1")})
    client = make_vinted_client(fake)

    order = client.get_order("ord-1")

    assert order["id"] == "ord-1"
    request = fake.find("GET", f"{API_PREFIX}/orders/ord-1")[0]
    assert request.query_one("include") == ORDERS_INCLUDE


def test_list_events_passes_type_and_since() -> None:
    fake = FakeDotb(events=[event_payload()])
    client = make_vinted_client(fake)

    page = client.list_events(
        types="order.created,order.status_changed",
        since="2026-12-01T00:00:00Z",
        limit=100,
    )

    assert len(page.data) == 1
    request = fake.find("GET", f"{API_PREFIX}/events")[0]
    assert request.query_one("type") == "order.created,order.status_changed"
    assert request.query_one("since") == "2026-12-01T00:00:00Z"


def test_a_blank_token_raises_before_any_request() -> None:
    client = make_exploding_client(make_vinted_settings(dotb_api_token=""))
    with pytest.raises(VintedNotConfiguredError) as excinfo:
        client.list_accounts()

    assert excinfo.value.status_code == 422
    assert client.calls == 0


def test_401_is_an_auth_error_with_dotbs_message() -> None:
    fake = FakeDotb()
    client = make_vinted_client(fake, make_vinted_settings(dotb_api_token="wrong-token"))

    with pytest.raises(VintedAuthError) as excinfo:
        client.list_accounts()

    assert "Unauthenticated" in excinfo.value.message
    assert excinfo.value.details["http_status"] == 401
    assert client.calls == 1


def test_403_is_a_scope_error() -> None:
    fake = FakeDotb()
    fake.fail("GET", f"{API_PREFIX}/orders", status=403, message="Token cannot read orders")
    client = make_vinted_client(fake)

    with pytest.raises(VintedScopeMissingError) as excinfo:
        client.list_orders()

    assert excinfo.value.status_code == 409
    assert "orders" in excinfo.value.message


def test_other_errors_are_api_errors_with_the_endpoint_and_message() -> None:
    fake = FakeDotb()
    fake.fail("GET", f"{API_PREFIX}/accounts", status=422, message="bad params")
    client = make_vinted_client(fake)

    with pytest.raises(VintedApiError) as excinfo:
        client.list_accounts()

    error = excinfo.value
    assert error.status_code == 502
    assert error.endpoint == "/accounts"
    assert error.http_status == 422
    assert error.dotb_message == "bad params"
    assert error.details["dotb_message"] == "bad params"


def test_a_429_is_retried_then_succeeds_and_both_attempts_are_metered() -> None:
    fake = FakeDotb(accounts=[account_payload()])
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(
                429,
                json={"error": {"message": "slow down"}},
                headers={"Retry-After": "0"},
            )
        return fake.handler(request)

    settings = make_vinted_settings()
    client = DotbVintedClient(
        settings,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=2,
        retry_backoff_seconds=0.0,
    )

    accounts = client.list_accounts()

    assert accounts == [account_payload()]
    assert attempts["count"] == 2
    assert client.calls == 2


def test_retries_are_exhausted_on_persistent_5xx() -> None:
    fake = FakeDotb()
    fake.fail("GET", f"{API_PREFIX}/accounts", status=503, message="upstream down")
    client = make_vinted_client(fake, max_retries=1)

    with pytest.raises(VintedApiError):
        client.list_accounts()

    assert client.calls == 2
    assert fake.calls("GET") == 2


def test_a_connection_failure_is_an_api_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    client = DotbVintedClient(
        make_vinted_settings(),
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=1,
        retry_backoff_seconds=0.0,
    )

    with pytest.raises(VintedApiError) as excinfo:
        client.list_accounts()

    assert "Could not reach Dotb" in excinfo.value.message
    assert client.calls == 2


@pytest.mark.parametrize(("method", "args"), WRITE_CALLS)
def test_every_write_is_refused_before_the_transport_is_touched(
    method: str, args: tuple[Any, ...]
) -> None:
    for settings in (
        make_vinted_settings(),
        # Even with both gates open, Phase 1A has no write implementation: still refused.
        make_vinted_settings(vinted_write_enabled=True, vinted_direct_publish_enabled=True),
    ):
        client = make_exploding_client(settings)
        with pytest.raises(VintedWriteDisabledError) as excinfo:
            getattr(client, method)(*args)

        assert excinfo.value.status_code == 409
        assert excinfo.value.code == "VINTED_WRITE_DISABLED"
        assert excinfo.value.details["method"] == method
        assert excinfo.value.details["phase"] == "1A"
        assert client.calls == 0


def test_the_real_client_satisfies_the_provider_protocol() -> None:
    assert isinstance(make_vinted_client(FakeDotb()), VintedProvider)


def test_the_exploding_client_never_records_a_call() -> None:
    client = make_exploding_client()
    with pytest.raises(VintedWriteDisabledError):
        client.pack_order("ord-1")
    assert client.calls == 0
