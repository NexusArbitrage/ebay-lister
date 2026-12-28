"""The Vinted mirror sync: accounts, orders, items, events, the sweep and its failure modes."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx
import pytest
from app.db.base import session_scope
from app.db.enums import (
    SyncRunStatus,
    SyncTrigger,
    VintedEventStatus,
    VintedOrderLifecycle,
)
from app.models.dispatch import DispatchUnit
from app.models.vinted import (
    VintedAccount,
    VintedEvent,
    VintedOrder,
    VintedOrderItem,
    VintedSyncRun,
)
from app.services.vinted.dotb import DotbVintedClient
from app.services.vinted.errors import VintedApiError, VintedNotConfiguredError
from app.services.vinted.sync import sync_vinted
from sqlalchemy import func, select

from vinted_factory import (
    ACCOUNT_ID,
    EVENT_ID,
    EVENT_ID_2,
    ORDER_ID,
    ORDER_ID_2,
    ORDER_ITEM_ID,
    ORDER_ITEM_ID_2,
    FakeDotb,
    event_payload,
    make_vinted_client,
    make_vinted_settings,
    order_item_payload,
    order_payload,
    seed_product,
)

NOW = datetime(2026, 12, 21, 12, 0, 0)


def _sync(db, fake: FakeDotb, **settings_overrides: object):
    settings = make_vinted_settings(**settings_overrides)
    client = make_vinted_client(fake, settings)
    return sync_vinted(db, client, settings=settings, now=NOW)


def _count(db, model) -> int:
    return int(db.scalar(select(func.count()).select_from(model)) or 0)


def test_a_sync_mirrors_accounts_orders_items_and_events(db_session) -> None:
    product_id = seed_product("SKU-0001")
    detail = order_payload(
        flow_events=[
            {"type": "label_ordered", "created_at": "2026-12-11T08:00:00Z"},
            {"type": "shipped_message_sent", "created_at": "2026-12-12T08:00:00Z"},
        ]
    )
    fake = FakeDotb(
        orders=[order_payload()],
        order_details={ORDER_ID: detail},
    )

    outcome = _sync(db_session, fake)

    assert outcome.status == "COMPLETED"
    assert outcome.accounts_synced == 1
    assert outcome.orders_fetched == 1
    assert outcome.orders_created == 1
    assert outcome.orders_upserted == 1
    assert outcome.items_upserted == 1
    assert outcome.products_linked == 1
    assert outcome.errors == ()
    # accounts + orders list + one order refresh + events poll.
    assert outcome.dotb_calls == 4

    account = db_session.scalar(select(VintedAccount))
    assert account is not None
    assert account.dotb_account_id == ACCOUNT_ID
    assert account.login == "seller-fr"
    assert account.channel == "bridge"
    assert account.bridge_connected is True
    assert account.desktop_connected is False
    assert account.token_scopes == "accounts_read orders_read items_read"

    order = db_session.scalar(select(VintedOrder))
    assert order is not None
    assert order.dotb_order_id == ORDER_ID
    assert order.account_id == account.id
    assert order.account_login == "seller-fr"
    assert order.buyer_login == "camille"
    assert order.lifecycle_state is VintedOrderLifecycle.IN_TRANSIT
    assert order.payout_cents == 2253
    assert order.currency == "EUR"
    assert order.item_count == 1
    assert order.first_seen_at == NOW
    assert order.last_synced_at == NOW
    assert order.estimated_clear_at is None
    assert order.raw["id"] == ORDER_ID

    item = db_session.scalar(select(VintedOrderItem))
    assert item is not None
    assert item.dotb_order_item_id == ORDER_ITEM_ID
    assert item.order_id == order.id
    assert item.sku == "SKU-0001"
    assert item.product_id == product_id
    assert item.currency == "EUR"
    assert item.selling_price_cents == 3500

    events = list(db_session.scalars(select(VintedEvent).order_by(VintedEvent.id)))
    assert [event.event_type for event in events] == ["order.flow", "order.flow"]
    assert {event.status for event in events} == {VintedEventStatus.PROCESSED}
    assert {event.dotb_order_id for event in events} == {ORDER_ID}
    assert {event.payload["flow_type"] for event in events} == {
        "label_ordered",
        "shipped_message_sent",
    }

    run = db_session.scalar(select(VintedSyncRun))
    assert run is not None
    assert run.id == outcome.run_id
    assert run.status is SyncRunStatus.COMPLETED
    assert run.trigger is SyncTrigger.MANUAL
    assert run.dotb_calls == 4
    assert run.orders_created == 1
    assert run.errors is None
    assert run.finished_at is not None


def test_a_second_sync_is_idempotent_and_skips_the_order_refresh(db_session) -> None:
    seed_product("SKU-0001")
    detail = order_payload(
        flow_events=[{"type": "label_ordered", "created_at": "2026-12-11T08:00:00Z"}]
    )
    fake = FakeDotb(orders=[order_payload()], order_details={ORDER_ID: detail})

    _sync(db_session, fake)
    second = _sync(db_session, fake)

    assert second.status == "COMPLETED"
    assert second.orders_fetched == 1
    assert second.orders_created == 0
    assert second.orders_upserted == 1
    # No detail refresh (the status did not move): accounts + list + events.
    assert second.dotb_calls == 3
    assert _count(db_session, VintedOrder) == 1
    assert _count(db_session, VintedOrderItem) == 1
    # The flow event was stored once and not duplicated by the re-read.
    assert _count(db_session, VintedEvent) == 1
    assert fake.calls("GET") == 7


def test_a_status_change_triggers_a_refresh_and_updates_the_lifecycle(db_session) -> None:
    fake = FakeDotb(
        orders=[order_payload()],
        order_details={
            ORDER_ID: order_payload(
                flow_events=[{"type": "label_ordered", "created_at": "2026-12-11T08:00:00Z"}]
            )
        },
    )
    _sync(db_session, fake)

    # Dotb now reports the order delivered, with a newer status_updated_at.
    delivered = order_payload(
        normalized_status="delivered",
        status="Delivered",
        transaction_user_status="delivered",
        status_updated_at="2026-12-20T09:00:00Z",
        flow_events=[
            {"type": "label_ordered", "created_at": "2026-12-11T08:00:00Z"},
            {"type": "completion_thanks_sent", "created_at": "2026-12-20T09:05:00Z"},
        ],
    )
    fake.orders = [
        order_payload(normalized_status="delivered", status_updated_at="2026-12-20T09:00:00Z")
    ]
    fake.order_details = {ORDER_ID: delivered}

    outcome = _sync(db_session, fake)

    db_session.expire_all()
    order = db_session.scalar(select(VintedOrder).where(VintedOrder.dotb_order_id == ORDER_ID))
    assert order is not None
    assert order.lifecycle_state is VintedOrderLifecycle.DELIVERED_HOLD
    assert order.normalized_status == "delivered"
    assert order.delivered_at == datetime(2026, 12, 20, 9, 0)
    assert order.estimated_clear_at == datetime(2027, 1, 3, 9, 0)
    assert order.cleared_at is None
    assert outcome.dotb_calls == 4
    assert _count(db_session, VintedEvent) == 2


def test_the_sweep_clears_delivered_holds_past_their_date(db_session) -> None:
    stale_clear = NOW - timedelta(days=2)
    with session_scope() as db:
        db.add(
            VintedOrder(
                dotb_order_id="stale-order",
                normalized_status="delivered",
                lifecycle_state=VintedOrderLifecycle.DELIVERED_HOLD,
                delivered_at=NOW - timedelta(days=16),
                estimated_clear_at=stale_clear,
                first_seen_at=NOW - timedelta(days=16),
                last_synced_at=NOW - timedelta(days=16),
                currency="EUR",
            )
        )
        db.add(
            VintedOrder(
                dotb_order_id="fresh-order",
                normalized_status="delivered",
                lifecycle_state=VintedOrderLifecycle.DELIVERED_HOLD,
                delivered_at=NOW - timedelta(days=2),
                estimated_clear_at=NOW + timedelta(days=12),
                first_seen_at=NOW - timedelta(days=2),
                last_synced_at=NOW - timedelta(days=2),
                currency="EUR",
            )
        )
    fake = FakeDotb()

    outcome = _sync(db_session, fake)

    assert outcome.orders_cleared == 1
    db_session.expire_all()
    stale = db_session.scalar(select(VintedOrder).where(VintedOrder.dotb_order_id == "stale-order"))
    fresh = db_session.scalar(select(VintedOrder).where(VintedOrder.dotb_order_id == "fresh-order"))
    assert stale is not None and fresh is not None
    assert stale.lifecycle_state is VintedOrderLifecycle.CLEARED_AVAILABLE
    assert stale.cleared_at == stale_clear
    assert fresh.lifecycle_state is VintedOrderLifecycle.DELIVERED_HOLD
    assert fresh.cleared_at is None


def test_items_are_upserted_in_place_and_removed_items_are_deleted(db_session) -> None:
    seed_product("SKU-0001")
    two_items = order_payload(
        items=[
            order_item_payload(),
            order_item_payload(id=ORDER_ITEM_ID_2, title="Second item", sku="SKU-NOPE"),
        ]
    )
    fake = FakeDotb(orders=[two_items], order_details={ORDER_ID: two_items})

    first = _sync(db_session, fake)

    assert first.items_upserted == 2
    assert first.items_removed == 0
    assert first.products_linked == 1
    assert _count(db_session, VintedOrderItem) == 2

    # The next refresh shows only one item and a changed title on it.
    one_item = order_payload(
        status_updated_at="2026-12-18T09:00:00Z",
        items=[order_item_payload(title="Renamed item")],
    )
    fake.orders = [
        order_payload(status_updated_at="2026-12-18T09:00:00Z", items=[order_item_payload()])
    ]
    fake.order_details = {ORDER_ID: one_item}

    second = _sync(db_session, fake)

    assert second.items_upserted == 1
    assert second.items_removed == 1
    db_session.expire_all()
    items = list(db_session.scalars(select(VintedOrderItem)))
    assert [item.dotb_order_item_id for item in items] == [ORDER_ITEM_ID]
    assert items[0].title == "Renamed item"


def test_blank_sku_preserves_the_product_link_and_a_new_sku_rederives_it(
    db_session,
) -> None:
    product_id = seed_product("SKU-0001")
    fake = FakeDotb(orders=[order_payload()], order_details={ORDER_ID: order_payload()})
    _sync(db_session, fake)

    # Dotb stops sending the SKU: the existing product link must survive.
    fake.orders = [
        order_payload(status_updated_at="2026-12-15T09:00:00Z", items=[order_item_payload()])
    ]
    fake.order_details = {
        ORDER_ID: order_payload(
            status_updated_at="2026-12-15T09:00:00Z", items=[order_item_payload(sku="")]
        )
    }
    _sync(db_session, fake)
    db_session.expire_all()
    item = db_session.scalar(select(VintedOrderItem))
    assert item is not None
    assert item.sku is None
    assert item.product_id == product_id

    # A non-blank SKU that matches nothing re-derives the link to NULL.
    fake.orders = [
        order_payload(status_updated_at="2026-12-16T09:00:00Z", items=[order_item_payload()])
    ]
    fake.order_details = {
        ORDER_ID: order_payload(
            status_updated_at="2026-12-16T09:00:00Z", items=[order_item_payload(sku="SKU-NOPE")]
        )
    }
    _sync(db_session, fake)
    db_session.expire_all()
    item = db_session.scalar(select(VintedOrderItem))
    assert item is not None
    assert item.sku == "SKU-NOPE"
    assert item.product_id is None

    # ...and back to a known SKU links it again.
    fake.orders = [
        order_payload(status_updated_at="2026-12-17T09:00:00Z", items=[order_item_payload()])
    ]
    fake.order_details = {ORDER_ID: order_payload(status_updated_at="2026-12-17T09:00:00Z")}
    _sync(db_session, fake)
    db_session.expire_all()
    item = db_session.scalar(select(VintedOrderItem))
    assert item is not None
    assert item.product_id == product_id


def test_events_are_polled_processed_and_deduplicated(db_session) -> None:
    fake = FakeDotb(
        orders=[],
        order_details={ORDER_ID_2: order_payload(order_id=ORDER_ID_2, title="Event order")},
        events=[
            event_payload(event_id=EVENT_ID, event_type="order.created", order_id=ORDER_ID_2),
            event_payload(event_id=EVENT_ID_2, event_type="publish.succeeded", order_id=None),
        ],
    )

    outcome = _sync(db_session, fake)

    assert outcome.events_fetched == 2
    assert outcome.events_processed == 1
    assert outcome.events_ignored == 1
    assert outcome.events_failed == 0
    # accounts + orders list + events poll + the event's order refresh.
    assert outcome.dotb_calls == 4

    order_event = db_session.scalar(
        select(VintedEvent).where(VintedEvent.event_id == EVENT_ID)
    )
    publish_event = db_session.scalar(
        select(VintedEvent).where(VintedEvent.event_id == EVENT_ID_2)
    )
    assert order_event is not None and publish_event is not None
    assert order_event.source == "POLL"
    assert order_event.status is VintedEventStatus.PROCESSED
    assert order_event.dotb_order_id == ORDER_ID_2
    assert order_event.attempts == 1
    assert order_event.processed_at == NOW
    assert publish_event.status is VintedEventStatus.IGNORED
    assert "not an order event" in (publish_event.error or "")

    # The event's order refresh created the order row.
    order = db_session.scalar(select(VintedOrder).where(VintedOrder.dotb_order_id == ORDER_ID_2))
    assert order is not None
    assert order.title == "Event order"

    # A second poll re-fetches the same events but stores and processes nothing new.
    second = _sync(db_session, fake)
    assert second.events_fetched == 0
    assert second.events_processed == 0
    assert second.events_ignored == 0
    assert _count(db_session, VintedEvent) == 2
    assert second.dotb_calls == 3


def test_a_webhook_stored_event_is_processed_by_the_next_sync_and_deduped(db_session) -> None:
    payload = event_payload(event_id=EVENT_ID, event_type="order.status_changed", order_id=ORDER_ID)
    with session_scope() as db:
        db.add(
            VintedEvent(
                event_id=EVENT_ID,
                source="WEBHOOK",
                event_type="order.status_changed",
                dotb_order_id=ORDER_ID,
                created_at=datetime(2026, 12, 20, 9, 0),
                received_at=NOW,
                status=VintedEventStatus.PENDING,
                payload=payload,
            )
        )
    # The poller sees the same event id: it must dedupe on it, not insert a second row.
    fake = FakeDotb(
        orders=[],
        order_details={ORDER_ID: order_payload(title="From the webhook event")},
        events=[payload],
    )

    outcome = _sync(db_session, fake)

    assert outcome.events_fetched == 0  # the polled copy already existed
    assert outcome.events_processed == 1
    assert outcome.events_ignored == 0
    assert _count(db_session, VintedEvent) == 1
    db_session.expire_all()
    event = db_session.scalar(select(VintedEvent).where(VintedEvent.event_id == EVENT_ID))
    assert event is not None
    assert event.source == "WEBHOOK"
    assert event.status is VintedEventStatus.PROCESSED
    order = db_session.scalar(select(VintedOrder).where(VintedOrder.dotb_order_id == ORDER_ID))
    assert order is not None
    assert order.title == "From the webhook event"


def test_the_refresh_budget_caps_detail_calls_and_paginates_the_list(db_session) -> None:
    orders = [
        order_payload(
            order_id=f"order-{index}",
            items=[order_item_payload(id=f"item-{index}", sku="SKU-0001")],
        )
        for index in range(3)
    ]
    fake = FakeDotb(orders=orders, order_details={}, max_page_size=2)

    outcome = _sync(db_session, fake, vinted_max_order_refreshes=1)

    assert outcome.orders_fetched == 3
    assert outcome.orders_created == 3
    # accounts + 2 list pages + 1 detail refresh (the budget) + events.
    assert outcome.dotb_calls == 5
    detail_calls = [path for path in fake.paths("GET") if path.startswith("/api/public/v1/orders/")]
    assert len(detail_calls) == 1
    assert _count(db_session, VintedOrder) == 3


def test_a_failed_refresh_falls_back_to_the_list_payload(db_session) -> None:
    fake = FakeDotb(orders=[order_payload()])
    fake.fail("GET", f"/api/public/v1/orders/{ORDER_ID}", status=404, message="Order not found")

    outcome = _sync(db_session, fake)

    assert outcome.status == "COMPLETED_WITH_ERRORS"
    assert outcome.orders_created == 1
    assert any("refresh failed" in error for error in outcome.errors)
    order = db_session.scalar(select(VintedOrder))
    assert order is not None
    assert order.dotb_order_id == ORDER_ID
    run = db_session.scalar(select(VintedSyncRun))
    assert run is not None
    assert run.status is SyncRunStatus.COMPLETED_WITH_ERRORS
    assert run.errors
    assert "Order not found" in run.errors[0]


def test_a_failed_event_refresh_marks_the_event_failed(db_session) -> None:
    fake = FakeDotb(
        orders=[],
        events=[event_payload(event_id=EVENT_ID, order_id=ORDER_ID)],
        order_details={},
    )
    fake.fail("GET", f"/api/public/v1/orders/{ORDER_ID}", status=404, message="Order not found")

    outcome = _sync(db_session, fake)

    assert outcome.events_failed == 1
    assert outcome.status == "COMPLETED_WITH_ERRORS"
    event = db_session.scalar(select(VintedEvent).where(VintedEvent.event_id == EVENT_ID))
    assert event is not None
    assert event.status is VintedEventStatus.FAILED
    assert event.attempts == 1
    assert "Order not found" in (event.error or "")


def test_the_running_row_is_committed_before_the_first_outbound_call(db_session) -> None:
    seen: list[str] = []
    fake = FakeDotb(orders=[order_payload()])

    def handler(request: httpx.Request) -> httpx.Response:
        with session_scope() as other:
            latest = other.scalar(select(VintedSyncRun).order_by(VintedSyncRun.id.desc()).limit(1))
            seen.append(latest.status.value if latest is not None else "missing")
        return fake.handler(request)

    settings = make_vinted_settings()
    settings_client = DotbVintedClient(
        settings,
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
        max_retries=0,
        retry_backoff_seconds=0.0,
    )

    sync_vinted(db_session, settings_client, settings=settings, now=NOW)

    # Every outbound call observed the RUNNING row already committed by another session.
    assert seen
    assert len(set(seen)) == 1
    assert seen[0] == "RUNNING"


def test_a_top_level_failure_marks_the_run_failed_and_reraises(db_session) -> None:
    fake = FakeDotb(orders=[order_payload()])
    fake.fail("GET", "/api/public/v1/orders", status=500, message="Dotb is down")

    with pytest.raises(VintedApiError):
        _sync(db_session, fake, vinted_max_order_refreshes=50)

    runs = list(db_session.scalars(select(VintedSyncRun)))
    assert len(runs) == 1
    run = runs[0]
    assert run.status is SyncRunStatus.FAILED
    assert run.finished_at is not None
    assert run.errors is not None
    assert any("Dotb is down" in error or "HTTP 500" in error for error in run.errors)
    # accounts (1) + the failed orders list (1).
    assert run.dotb_calls == 2


def test_a_blank_token_refuses_before_any_run_row_is_written(db_session) -> None:
    settings = make_vinted_settings(dotb_api_token="")
    client = make_vinted_client(FakeDotb(), settings)

    with pytest.raises(VintedNotConfiguredError):
        sync_vinted(db_session, client, settings=settings, now=NOW)

    assert _count(db_session, VintedSyncRun) == 0
    assert client.calls == 0


def test_a_worker_trigger_is_recorded_on_the_run(db_session) -> None:
    settings = make_vinted_settings()
    client = make_vinted_client(FakeDotb(), settings)

    outcome = sync_vinted(
        db_session,
        client,
        settings=settings,
        triggered_by=SyncTrigger.WORKER,
        lookback_days=7,
        now=NOW,
    )

    assert outcome.trigger == "WORKER"
    run = db_session.scalar(select(VintedSyncRun))
    assert run is not None
    assert run.trigger is SyncTrigger.WORKER
    assert run.window_start == NOW - timedelta(days=7)
    assert run.window_end == NOW
    # The `from` sent to Dotb includes the 2-day overlap.
    request = [r for r in client.calls_by_endpoint.items()]
    assert request == [("/accounts", 1), ("/orders", 1), ("/events", 1)]


def test_a_missing_order_row_is_not_invented_by_a_blank_payload(db_session) -> None:
    # A detail refresh that returns no id falls back to the list payload (never writes junk).
    fake = FakeDotb(orders=[order_payload()], order_details={ORDER_ID: {}})

    outcome = _sync(db_session, fake)

    assert outcome.orders_created == 1
    order = db_session.scalar(select(VintedOrder))
    assert order is not None
    assert order.dotb_order_id == ORDER_ID
    assert _count(db_session, VintedOrder) == 1


def test_a_cancelled_order_lands_in_the_cancelled_lifecycle(db_session) -> None:
    cancelled = order_payload(
        normalized_status="cancelled", status="Cancelled", transaction_user_status="cancelled"
    )
    fake = FakeDotb(orders=[cancelled], order_details={ORDER_ID: cancelled})

    outcome = _sync(db_session, fake)

    assert outcome.orders_created == 1
    order = db_session.scalar(select(VintedOrder))
    assert order is not None
    assert order.lifecycle_state is VintedOrderLifecycle.CANCELLED
    assert order.cancelled_at == NOW
    assert order.cleared_at is None


def test_a_sync_derives_the_vinted_pick_rows_for_free(db_session) -> None:
    """Phase 2B: the sync is the Dotb caller; deriving the pick rows costs 0 extra calls."""
    seed_product("SKU-0001")
    packed = order_payload(
        normalized_status="packed", status="Packed", transaction_user_status="packed"
    )
    shipped = order_payload(
        order_id=ORDER_ID_2,
        items=[order_item_payload(id=ORDER_ITEM_ID_2, sku="SKU-0001")],
        order_date="2026-12-14T09:30:00Z",
        status_updated_at="2026-12-19T09:30:00Z",
    )
    fake = FakeDotb(orders=[packed, shipped])

    outcome = _sync(db_session, fake)

    # Only the packed order is work; the shipped one has already left the seller.
    assert outcome.dispatch_units_recorded == 1
    units = list(db_session.scalars(select(DispatchUnit)))
    assert [(unit.channel, unit.marketplace_id, unit.ebay_order_id) for unit in units] == [
        ("VINTED", "VINTED", ORDER_ID)
    ]
    assert units[0].quantity == 1
    assert units[0].picked_at is None

    # A second sync re-derives the same rows and reports nothing new (still 0 extra calls).
    again = _sync(db_session, fake)
    assert again.dispatch_units_recorded == 0
    assert _count(db_session, DispatchUnit) == 1

