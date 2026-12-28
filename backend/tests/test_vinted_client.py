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
    ACCOUNT_ID,
    API_PREFIX,
    ITEM_ID,
    ITEM_ID_2,
    FakeDotb,
    account_payload,
    event_payload,
    item_payload,
    make_exploding_client,
    make_vinted_client,
    make_vinted_settings,
    order_payload,
    schedule_payload,
)

#: Both gates open: the only settings a Stage 2B schedule write is allowed under.
BOTH_GATES_OPEN: dict[str, Any] = {
    "vinted_write_enabled": True,
    "vinted_direct_publish_enabled": True,
}

#: The Dotb **pending-item** writes Stage 2A implements: refused by ``VINTED_WRITE_ENABLED``
#: alone, and only ever refused by it (no Vinted footprint, so no publish gate).
PENDING_ITEM_WRITES: list[tuple[str, dict[str, Any]]] = [
    ("create_item", {"payload": {"title": "x"}}),
    ("update_item", {"item_id": "item-1", "payload": {"title": "x"}}),
    ("delete_item", {"item_id": "item-1"}),
    (
        "upload_item_photo",
        {
            "item_id": "item-1",
            "filename": "front.jpg",
            "content": b"jpeg-bytes",
            "content_type": "image/jpeg",
        },
    ),
]

#: The Stage 2B **schedule** writes: they act on Vinted itself, so ``VINTED_WRITE_ENABLED``
#: alone is not enough — they need ``VINTED_DIRECT_PUBLISH_ENABLED`` too.
SCHEDULE_WRITES: list[tuple[str, dict[str, Any]]] = [
    ("schedule_publish", {"item_id": "item-1", "payload": schedule_payload()}),
    ("cancel_scheduled_publish", {"item_id": "item-1"}),
    ("schedule_bulk_publish", {"payload": {"items": [schedule_payload()]}}),
]

#: The order actions: still unimplemented, so refused even with both gates open (``phase``
#: says which stage will ship them).
UNIMPLEMENTED_WRITES: list[tuple[str, dict[str, Any]]] = [
    ("pack_order", {"order_id": "order-1"}),
    ("unpack_order", {"order_id": "order-1"}),
    ("order_shipping_label", {"order_id": "order-1"}),
    ("set_order_note", {"order_id": "order-1", "note": "a note"}),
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


def test_the_pending_item_writes_send_one_call_each_and_never_schedule() -> None:
    fake = FakeDotb()
    client = make_vinted_client(fake, make_vinted_settings(vinted_write_enabled=True))

    created = client.create_item({"title": "Vintage denim jacket", "vinted_account_id": ACCOUNT_ID})
    item_id = created["id"]
    assert created["vinted_id"] is None

    patched = client.update_item(item_id, {"title": "Renamed jacket"})
    assert patched["title"] == "Renamed jacket"

    uploaded = client.upload_item_photo(
        item_id, filename="front.jpg", content=b"jpeg-bytes", content_type="image/jpeg"
    )
    assert [photo["filename"] for photo in uploaded["photos"]] == ["front.jpg"]

    client.delete_item(item_id)

    assert [(row.method, row.path) for row in fake.requests] == [
        ("POST", f"{API_PREFIX}/items"),
        ("PATCH", f"{API_PREFIX}/items/{item_id}"),
        ("POST", f"{API_PREFIX}/items/{item_id}/photos"),
        ("DELETE", f"{API_PREFIX}/items/{item_id}"),
    ]
    assert client.calls == 4
    assert fake.items == {}


def test_a_photo_slot_conflict_is_retried_and_the_second_upload_lands() -> None:
    fake = FakeDotb(items={ITEM_ID: item_payload()})
    fake.photo_conflicts = 1
    client = make_vinted_client(
        fake, make_vinted_settings(vinted_write_enabled=True), max_retries=1
    )

    item = client.upload_item_photo(
        ITEM_ID, filename="front.jpg", content=b"jpeg-bytes", content_type="image/jpeg"
    )

    assert [photo["filename"] for photo in item["photos"]] == ["front.jpg"]
    assert len(fake.find("POST", f"{API_PREFIX}/items/{ITEM_ID}/photos")) == 2
    assert client.calls == 2


def test_a_persistent_photo_slot_conflict_is_surfaced_as_an_api_error() -> None:
    fake = FakeDotb(items={ITEM_ID: item_payload()})
    fake.photo_conflicts = 5
    client = make_vinted_client(
        fake, make_vinted_settings(vinted_write_enabled=True), max_retries=1
    )

    with pytest.raises(VintedApiError) as excinfo:
        client.upload_item_photo(
            ITEM_ID, filename="front.jpg", content=b"jpeg-bytes", content_type="image/jpeg"
        )

    assert excinfo.value.http_status == 409
    assert client.calls == 2
    assert fake.items[ITEM_ID]["photos"] == []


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


@pytest.mark.parametrize(("method", "kwargs"), PENDING_ITEM_WRITES)
def test_pending_item_writes_are_refused_by_the_write_gate(
    method: str, kwargs: dict[str, Any]
) -> None:
    client = make_exploding_client(make_vinted_settings())
    with pytest.raises(VintedWriteDisabledError) as excinfo:
        getattr(client, method)(**kwargs)

    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "VINTED_WRITE_DISABLED"
    assert excinfo.value.details["method"] == method
    assert excinfo.value.details["gate"] == "write"
    assert excinfo.value.details["write_enabled"] is False
    assert "phase" not in excinfo.value.details
    assert client.calls == 0


@pytest.mark.parametrize(("method", "kwargs"), SCHEDULE_WRITES)
def test_schedule_writes_need_both_gates(method: str, kwargs: dict[str, Any]) -> None:
    """The write gate alone is not enough: the publish gate is the one that refuses."""
    client = make_exploding_client(make_vinted_settings(vinted_write_enabled=True))
    with pytest.raises(VintedWriteDisabledError) as excinfo:
        getattr(client, method)(**kwargs)

    assert excinfo.value.status_code == 409
    assert excinfo.value.code == "VINTED_WRITE_DISABLED"
    assert excinfo.value.details["method"] == method
    assert excinfo.value.details["gate"] == "publish"
    assert excinfo.value.details["direct_publish_enabled"] is False
    assert "phase" not in excinfo.value.details
    assert client.calls == 0


def test_the_schedule_writes_send_one_call_each_and_never_order() -> None:
    fake = FakeDotb(items={ITEM_ID: item_payload(), ITEM_ID_2: item_payload(id=ITEM_ID_2)})
    client = make_vinted_client(fake, make_vinted_settings(**BOTH_GATES_OPEN))

    job = client.schedule_publish(ITEM_ID, schedule_payload())
    assert job["schedule_id"] == "sched-0001"
    assert fake.schedules[ITEM_ID]["scheduled_at"] == "2026-12-28T09:30:00+00:00"

    assert client.cancel_scheduled_publish(ITEM_ID)["cancelled"] is True
    assert fake.schedules == {}

    batch = client.schedule_bulk_publish({"items": [schedule_payload()]})
    assert [row["schedule_id"] for row in batch["data"]] == ["sched-0002"]

    assert [(row.method, row.path) for row in fake.requests] == [
        ("POST", f"{API_PREFIX}/items/{ITEM_ID}/schedule"),
        ("DELETE", f"{API_PREFIX}/items/{ITEM_ID}/schedule"),
        ("POST", f"{API_PREFIX}/items/schedule"),
    ]
    assert client.calls == 3


@pytest.mark.parametrize(("method", "kwargs"), UNIMPLEMENTED_WRITES)
def test_order_actions_stay_unimplemented_after_stage_2b(
    method: str, kwargs: dict[str, Any]
) -> None:
    for settings in (
        make_vinted_settings(),
        # Even with both gates open there is no implementation for these: still refused.
        make_vinted_settings(**BOTH_GATES_OPEN),
    ):
        client = make_exploding_client(settings)
        with pytest.raises(VintedWriteDisabledError) as excinfo:
            getattr(client, method)(**kwargs)

        assert excinfo.value.status_code == 409
        assert excinfo.value.code == "VINTED_WRITE_DISABLED"
        assert excinfo.value.details["method"] == method
        assert excinfo.value.details["gate"] == "unimplemented"
        assert excinfo.value.details["phase"] == "orders"
        assert client.calls == 0


def test_the_real_client_satisfies_the_provider_protocol() -> None:
    assert isinstance(make_vinted_client(FakeDotb()), VintedProvider)


def test_the_exploding_client_never_records_a_call() -> None:
    client = make_exploding_client()
    with pytest.raises(VintedWriteDisabledError):
        client.pack_order("ord-1")
    assert client.calls == 0
