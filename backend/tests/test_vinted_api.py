"""HTTP contract for ``/api/v1/vinted`` (Phase 1A: read-only mirror + dormant webhook sink)."""

from __future__ import annotations

import json
import time
from collections.abc import Iterator
from typing import Any

import pytest
from app.api.deps import settings_dependency, vinted_client_dependency
from app.db.enums import VintedEventStatus, VintedOrderLifecycle
from app.models.vinted import VintedEvent
from sqlalchemy import func, select

from vinted_factory import (
    ACCOUNT_ID,
    EVENT_ID,
    EVENT_ID_2,
    ORDER_ID,
    ORDER_ID_2,
    ORDER_ITEM_ID_2,
    FakeDotb,
    event_payload,
    make_vinted_client,
    make_vinted_settings,
    order_item_payload,
    order_payload,
    seed_product,
    webhook_headers,
)

VINTED = "/api/v1/vinted"
WEBHOOK = f"{VINTED}/webhooks/dotb"


@pytest.fixture
def dotb(client) -> Iterator[FakeDotb]:
    """Wire the app to a fake Dotb and put the overrides back afterwards."""
    settings = make_vinted_settings()
    seed_product("SKU-0001")
    fake = FakeDotb(
        orders=[
            order_payload(),
            order_payload(
                order_id=ORDER_ID_2,
                normalized_status="delivered",
                status="Delivered",
                transaction_user_status="delivered",
                buyer={
                    "login": "luc",
                    "name": "Luc Bernard",
                    "email": "luc@example.test",
                    "vinted_id": 43,
                    "country_code": "BE",
                },
                items=[order_item_payload(id=ORDER_ITEM_ID_2, sku="SKU-0001")],
                order_date="2026-12-14T09:30:00Z",
                status_updated_at="2026-12-19T09:30:00Z",
            ),
        ],
        order_details={
            ORDER_ID: order_payload(
                flow_events=[{"type": "label_ordered", "created_at": "2026-12-11T08:00:00Z"}]
            ),
            ORDER_ID_2: order_payload(
                order_id=ORDER_ID_2,
                normalized_status="delivered",
                status="Delivered",
                transaction_user_status="delivered",
                buyer={
                    "login": "luc",
                    "name": "Luc Bernard",
                    "email": "luc@example.test",
                    "vinted_id": 43,
                    "country_code": "BE",
                },
                status_updated_at="2026-12-19T09:30:00Z",
                order_date="2026-12-14T09:30:00Z",
                items=[order_item_payload(id=ORDER_ITEM_ID_2, sku="SKU-0001")],
            ),
        },
        events=[event_payload(event_id=EVENT_ID, event_type="order.created", order_id=ORDER_ID)],
    )
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[vinted_client_dependency] = lambda: make_vinted_client(fake, settings)
    try:
        yield fake
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(vinted_client_dependency, None)


def _sync(client, **body: Any) -> dict[str, Any]:
    response = client.post(f"{VINTED}/sync", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_status_is_unconfigured_and_free_when_the_token_is_blank(client) -> None:
    fake = FakeDotb()
    settings = make_vinted_settings(dotb_api_token="", dotb_webhook_secret="")
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[vinted_client_dependency] = lambda: make_vinted_client(fake, settings)
    try:
        response = client.get(f"{VINTED}/sync/status")
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(vinted_client_dependency, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is False
    assert body["webhook_configured"] is False
    assert body["write_enabled"] is False
    assert body["direct_publish_enabled"] is False
    assert body["base_url"] == "https://dotb.test/api/public/v1"
    assert body["scopes"] == ["accounts_read", "orders_read", "items_read"]
    assert body["orders"] == 0
    assert body["events_pending"] == 0
    assert body["last_run"] is None
    assert fake.requests == []


def test_a_sync_fills_the_mirror_and_every_read_after_is_free(client, dotb: FakeDotb) -> None:
    synced = _sync(client, lookback_days=30)

    assert synced["status"] == "COMPLETED"
    assert synced["run_id"] is not None
    assert synced["accounts_synced"] == 1
    assert synced["orders_fetched"] == 2
    assert synced["orders_created"] == 2
    # Two items from the list pass, plus ORDER_ID re-upserted by its order.created event.
    assert synced["items_upserted"] == 3
    assert synced["products_linked"] == 2
    # accounts + orders list + 2 detail refreshes + events poll + the event's order refresh.
    assert synced["dotb_calls"] == 6
    assert synced["errors"] == []
    assert synced["window_start"] and synced["window_end"]
    calls_after_sync = len(dotb.requests)
    # Phase 1A never writes: every request the sync made was a GET.
    assert {request.method for request in dotb.requests} == {"GET"}

    accounts = client.get(f"{VINTED}/accounts")
    assert accounts.status_code == 200, accounts.text
    account_rows = accounts.json()["items"]
    assert [row["dotb_account_id"] for row in account_rows] == [ACCOUNT_ID]
    assert account_rows[0]["login"] == "seller-fr"
    assert account_rows[0]["token_scopes"] == "accounts_read orders_read items_read"

    orders = client.get(f"{VINTED}/orders")
    assert orders.status_code == 200, orders.text
    page = orders.json()
    assert page["total"] == 2
    assert page["limit"] == 50
    assert page["offset"] == 0
    assert [row["dotb_order_id"] for row in page["items"]] == [ORDER_ID_2, ORDER_ID]
    delivered = page["items"][0]
    assert delivered["lifecycle_state"] == "DELIVERED_HOLD"
    assert delivered["buyer_login"] == "luc"
    assert delivered["payout_cents"] == 2253
    assert delivered["currency"] == "EUR"
    assert delivered["delivered_at"] is not None
    assert delivered["estimated_clear_at"] is not None

    detail = client.get(f"{VINTED}/orders/{ORDER_ID}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["order"]["dotb_order_id"] == ORDER_ID
    assert body["order"]["lifecycle_state"] == "IN_TRANSIT"
    assert [item["dotb_order_item_id"] for item in body["items"]] == [order_item_payload()["id"]]
    assert body["items"][0]["sku"] == "SKU-0001"
    assert body["items"][0]["product_id"] is not None
    assert [event["event_type"] for event in body["events"]] == ["order.created", "order.flow"]

    events = client.get(f"{VINTED}/events")
    assert events.status_code == 200, events.text
    event_page = events.json()
    assert event_page["total"] == 2
    assert {row["event_type"] for row in event_page["items"]} == {"order.flow", "order.created"}
    assert {row["status"] for row in event_page["items"]} == {"PROCESSED"}

    status = client.get(f"{VINTED}/sync/status")
    assert status.status_code == 200, status.text
    status_body = status.json()
    assert status_body["configured"] is True
    assert status_body["write_enabled"] is False
    assert status_body["orders"] == 2
    assert status_body["by_lifecycle"][VintedOrderLifecycle.DELIVERED_HOLD.value] == 1
    assert status_body["by_lifecycle"][VintedOrderLifecycle.IN_TRANSIT.value] == 1
    assert status_body["last_run"]["status"] == "COMPLETED"
    assert status_body["last_run"]["dotb_calls"] == 6
    # None of the reads above touched Dotb.
    assert len(dotb.requests) == calls_after_sync


def test_the_sync_body_is_optional_and_validated(client, dotb: FakeDotb) -> None:
    no_body = client.post(f"{VINTED}/sync")
    assert no_body.status_code == 200, no_body.text
    assert no_body.json()["orders_created"] == 2

    bad_lookback = client.post(f"{VINTED}/sync", json={"lookback_days": 0})
    assert bad_lookback.status_code == 422
    too_long = client.post(f"{VINTED}/sync", json={"lookback_days": 400})
    assert too_long.status_code == 422
    unknown = client.post(f"{VINTED}/sync", json={"days": 30})
    assert unknown.status_code == 422


def test_list_filters_by_lifecycle_status_buyer_window_and_account(
    client, dotb: FakeDotb
) -> None:
    _sync(client)

    delivered = client.get(f"{VINTED}/orders", params={"lifecycle_state": "DELIVERED_HOLD"})
    assert delivered.status_code == 200, delivered.text
    assert [row["dotb_order_id"] for row in delivered.json()["items"]] == [ORDER_ID_2]

    by_status = client.get(f"{VINTED}/orders", params={"status": "shipped"})
    assert [row["dotb_order_id"] for row in by_status.json()["items"]] == [ORDER_ID]

    by_buyer = client.get(f"{VINTED}/orders", params={"q": "luc"})
    assert [row["dotb_order_id"] for row in by_buyer.json()["items"]] == [ORDER_ID_2]

    by_sku = client.get(f"{VINTED}/orders", params={"q": "SKU-0001"})
    assert by_sku.json()["total"] == 2

    by_window = client.get(f"{VINTED}/orders", params={"from": "2026-12-12", "to": "2026-12-31"})
    assert [row["dotb_order_id"] for row in by_window.json()["items"]] == [ORDER_ID_2]

    by_account = client.get(f"{VINTED}/orders", params={"account_id": ACCOUNT_ID})
    assert by_account.json()["total"] == 2
    other_account = client.get(
        f"{VINTED}/orders", params={"account_id": "11111111-1111-1111-1111-222222222222"}
    )
    assert other_account.json()["total"] == 0

    paged = client.get(f"{VINTED}/orders", params={"limit": 1, "offset": 1})
    assert paged.json()["total"] == 2
    assert paged.json()["limit"] == 1
    assert paged.json()["offset"] == 1
    assert [row["dotb_order_id"] for row in paged.json()["items"]] == [ORDER_ID]

    bad_lifecycle = client.get(f"{VINTED}/orders", params={"lifecycle_state": "NOPE"})
    assert bad_lifecycle.status_code == 422


def test_an_unknown_order_is_a_404_envelope(client, dotb: FakeDotb) -> None:
    response = client.get(f"{VINTED}/orders/does-not-exist")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_events_filter_by_status_and_type(client, dotb: FakeDotb) -> None:
    _sync(client)

    processed = client.get(f"{VINTED}/events", params={"status": "PROCESSED"})
    assert processed.status_code == 200, processed.text
    assert processed.json()["total"] == 2

    ignored = client.get(f"{VINTED}/events", params={"status": "IGNORED"})
    assert ignored.json()["total"] == 0

    order_created = client.get(f"{VINTED}/events", params={"event_type": "order.created"})
    assert [row["event_id"] for row in order_created.json()["items"]] == [EVENT_ID]

    bad_status = client.get(f"{VINTED}/events", params={"status": "NOPE"})
    assert bad_status.status_code == 422


def test_the_webhook_receiver_stores_a_verified_delivery_once(client, dotb: FakeDotb) -> None:
    payload = event_payload(event_id=EVENT_ID, event_type="order.created", order_id=ORDER_ID)
    body = json.dumps(payload).encode()
    headers = webhook_headers(body, event_id=EVENT_ID)

    first = client.post(WEBHOOK, content=body, headers=headers)

    assert first.status_code == 200, first.text
    assert first.json() == {
        "status": "accepted",
        "event_id": EVENT_ID,
        "event_type": "order.created",
    }
    # The receiver is dormant: it makes no Dotb call.
    assert dotb.requests == []
    row = _event_row(client, EVENT_ID)
    assert row is not None
    assert row.source == "WEBHOOK"
    assert row.status is VintedEventStatus.PENDING
    assert row.dotb_order_id == ORDER_ID
    assert row.attempts == 0

    # A redelivery of the same event is acknowledged as a duplicate, not stored twice.
    second = client.post(WEBHOOK, content=body, headers=headers)
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "duplicate"
    assert _event_count(client) == 1


def test_the_webhook_event_id_falls_back_to_the_webhook_id_header(client, dotb: FakeDotb) -> None:
    payload = event_payload(event_id=EVENT_ID, event_type="order.status_changed")
    payload.pop("id")
    body = json.dumps(payload).encode()
    headers = webhook_headers(body, event_id=EVENT_ID_2)

    response = client.post(WEBHOOK, content=body, headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["event_id"] == EVENT_ID_2
    row = _event_row(client, EVENT_ID_2)
    assert row is not None
    assert row.event_type == "order.status_changed"


def test_a_webhook_with_a_bad_signature_is_a_401(client, dotb: FakeDotb) -> None:
    payload = event_payload(event_id=EVENT_ID)
    body = json.dumps(payload).encode()
    headers = webhook_headers(body, event_id=EVENT_ID)
    headers["webhook-signature"] = "v1,AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="

    response = client.post(WEBHOOK, content=body, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "VINTED_WEBHOOK_SIGNATURE_INVALID"
    assert _event_count(client) == 0


def test_a_stale_webhook_delivery_is_refused(client, dotb: FakeDotb) -> None:
    payload = event_payload(event_id=EVENT_ID)
    body = json.dumps(payload).encode()
    headers = webhook_headers(body, event_id=EVENT_ID, timestamp=int(time.time()) - 3600)

    response = client.post(WEBHOOK, content=body, headers=headers)

    assert response.status_code == 401
    assert response.json()["error"]["details"]["reason"] == "stale_timestamp"
    assert _event_count(client) == 0


def test_the_webhook_receiver_is_dormant_without_a_secret(client, dotb: FakeDotb) -> None:
    settings = make_vinted_settings(dotb_webhook_secret="")
    fake = FakeDotb()
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[vinted_client_dependency] = lambda: make_vinted_client(fake, settings)
    body = json.dumps(event_payload(event_id=EVENT_ID)).encode()
    try:
        response = client.post(WEBHOOK, content=body, headers=webhook_headers(body))
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(vinted_client_dependency, None)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "DOTB_WEBHOOK_NOT_CONFIGURED"
    assert _event_count(client) == 0


def test_a_sync_without_a_token_is_a_422_and_makes_no_calls(client) -> None:
    settings = make_vinted_settings(dotb_api_token="")
    fake = FakeDotb()
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[vinted_client_dependency] = lambda: make_vinted_client(fake, settings)
    try:
        response = client.post(f"{VINTED}/sync")
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(vinted_client_dependency, None)

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "DOTB_NOT_CONFIGURED"
    assert fake.requests == []


def _event_row(client, event_id: str) -> VintedEvent | None:
    from app.db.base import get_session_factory

    with get_session_factory()() as session:
        return session.scalar(select(VintedEvent).where(VintedEvent.event_id == event_id))


def _event_count(client) -> int:
    from app.db.base import get_session_factory

    with get_session_factory()() as session:
        return int(session.scalar(select(func.count()).select_from(VintedEvent)) or 0)
