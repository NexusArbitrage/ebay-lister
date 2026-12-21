"""Pure mapping rules: Dotb payload → row values and the derived money-cycle state."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from app.db.enums import VintedOrderLifecycle
from app.services.vinted.mapper import (
    clean_text,
    derive_lifecycle,
    extract_order_id_from_event,
    is_order_event,
    map_account,
    map_order,
    map_order_item,
    parse_datetime,
    to_bool,
    to_cents,
    to_int,
)

from vinted_factory import ACCOUNT_ID, order_item_payload, order_payload

NOW = datetime(2026, 12, 21, 12, 0, 0)


class _Row:
    """A stand-in for an existing order row (the mapper only reads attributes)."""

    def __init__(self, **values: object) -> None:
        self.lifecycle_state = None
        self.delivered_at = None
        self.estimated_clear_at = None
        self.cleared_at = None
        self.refunded_at = None
        self.cancelled_at = None
        self.withdrawn_at = None
        for key, value in values.items():
            setattr(self, key, value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12.50", 1250),
        ("45", 4500),
        ("0.005", 1),
        ("-3.20", -320),
        ("1,234.56", 123456),
        (12, 1200),
        (None, None),
        ("", None),
        ("   ", None),
        ("not money", None),
        (True, None),
    ],
)
def test_to_cents_parses_dotb_decimal_strings(raw: object, expected: int | None) -> None:
    assert to_cents(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2026-12-10T09:30:00Z", datetime(2026, 12, 10, 9, 30)),
        ("2026-12-10T09:30:00+01:00", datetime(2026, 12, 10, 8, 30)),
        ("2026-12-10", datetime(2026, 12, 10, 0, 0)),
        (datetime(2026, 6, 1, 7, 0), datetime(2026, 6, 1, 7, 0)),
        (None, None),
        ("", None),
        ("yesterday", None),
    ],
)
def test_parse_datetime_normalises_to_naive_utc(raw: object, expected: datetime | None) -> None:
    assert parse_datetime(raw) == expected


def test_small_coercions() -> None:
    assert to_int("12") == 12
    assert to_int(None) is None
    assert to_int("twelve") is None
    assert to_bool(True) is True
    assert to_bool("true") is True
    assert to_bool("0") is False
    assert to_bool(None) is None
    assert clean_text("  hi  ", 10) == "hi"
    assert clean_text("abcdef", 3) == "abc"
    assert clean_text("   ", 5) is None


# --------------------------------------------------------------------------- #
# derive_lifecycle — the one rule with business meaning
# --------------------------------------------------------------------------- #
def test_shipped_is_in_transit() -> None:
    assert derive_lifecycle("shipped", now=NOW) is VintedOrderLifecycle.IN_TRANSIT
    assert derive_lifecycle("label_ordering", now=NOW) is VintedOrderLifecycle.IN_TRANSIT
    assert derive_lifecycle(None, now=NOW) is VintedOrderLifecycle.IN_TRANSIT


def test_delivered_holds_until_the_clear_date_then_clears() -> None:
    future = NOW + timedelta(days=3)
    assert (
        derive_lifecycle("delivered", estimated_clear_at=future, now=NOW)
        is VintedOrderLifecycle.DELIVERED_HOLD
    )
    assert (
        derive_lifecycle("delivered", estimated_clear_at=NOW - timedelta(days=1), now=NOW)
        is VintedOrderLifecycle.CLEARED_AVAILABLE
    )
    assert (
        derive_lifecycle("completed", estimated_clear_at=future, now=NOW)
        is VintedOrderLifecycle.DELIVERED_HOLD
    )


def test_an_already_cleared_order_stays_cleared() -> None:
    assert (
        derive_lifecycle(
            "delivered", current=VintedOrderLifecycle.CLEARED_AVAILABLE, now=NOW
        )
        is VintedOrderLifecycle.CLEARED_AVAILABLE
    )
    # Dotb re-sending the order without a status must not drop it back to IN_TRANSIT.
    assert (
        derive_lifecycle(None, current=VintedOrderLifecycle.CLEARED_AVAILABLE, now=NOW)
        is VintedOrderLifecycle.CLEARED_AVAILABLE
    )
    assert (
        derive_lifecycle("delivered", cleared_at=NOW, now=NOW)
        is VintedOrderLifecycle.CLEARED_AVAILABLE
    )


def test_cancelled_and_returned_win_over_delivered() -> None:
    future = NOW + timedelta(days=3)
    assert (
        derive_lifecycle("cancelled", now=NOW, current=VintedOrderLifecycle.CLEARED_AVAILABLE)
        is VintedOrderLifecycle.CANCELLED
    )
    assert derive_lifecycle("shipped", "cancelled", now=NOW) is VintedOrderLifecycle.CANCELLED
    assert (
        derive_lifecycle("returning", now=NOW, current=VintedOrderLifecycle.CLEARED_AVAILABLE)
        is VintedOrderLifecycle.RETURNED_REFUNDED
    )
    assert (
        derive_lifecycle("delivered", "refunded", estimated_clear_at=future, now=NOW)
        is VintedOrderLifecycle.RETURNED_REFUNDED
    )


def test_withdrawn_is_reserved_and_sticky() -> None:
    assert (
        derive_lifecycle(
            "delivered",
            current=VintedOrderLifecycle.WITHDRAWN,
            estimated_clear_at=NOW - timedelta(days=1),
            now=NOW,
        )
        is VintedOrderLifecycle.WITHDRAWN
    )
    # Nothing Dotb sends maps to WITHDRAWN in Phase 1A.
    for status in ("shipped", "delivered", "completed", "packed", None):
        assert (
            derive_lifecycle(status, now=NOW, estimated_clear_at=NOW + timedelta(days=1))
            is not VintedOrderLifecycle.WITHDRAWN
        )


# --------------------------------------------------------------------------- #
# map_order / map_order_item / map_account
# --------------------------------------------------------------------------- #
def test_map_order_maps_money_identifiers_and_shipping() -> None:
    payload = order_payload()
    values = map_order(payload, now=NOW, account_row_id=7)

    assert values["dotb_order_id"] == payload["id"]
    assert values["account_id"] == 7
    assert values["account_login"] == "seller-fr"
    assert values["buyer_login"] == "camille"
    assert values["buyer_name"] == "Camille Martin"
    assert values["buyer_country_code"] == "FR"
    assert values["status"] == "Shipped"
    assert values["normalized_status"] == "shipped"
    assert values["lifecycle_state"] is VintedOrderLifecycle.IN_TRANSIT
    assert values["currency"] == "EUR"
    assert values["original_price_cents"] == 4500
    assert values["subtotal_cents"] == 3500
    assert values["subtotal_vat_cents"] == 583
    assert values["shipping_cents"] == 499
    assert values["shipping_vat_cents"] == 83
    assert values["service_fee_cents"] == 215
    assert values["payout_cents"] == 2253
    assert values["gross_profit_cents"] == 1053
    assert values["total_cost_cents"] == 1200
    assert values["vat_rate"] == "20"
    assert values["item_count"] == 1
    assert values["dotb_invoice_id"] == "DOTB-INV-1"
    assert values["vinted_transaction_id"] == 555000111
    assert values["vinted_conversation_id"] == 777
    assert values["order_date"] == datetime(2026, 12, 10, 9, 30)
    assert values["ship_name"] == "Camille Martin"
    assert values["ship_city"] == "Paris"
    assert values["ship_postal_code"] == "75001"
    assert values["ship_country_code"] == "FR"
    assert values["last_synced_at"] == NOW
    assert values["raw"]["id"] == payload["id"]
    # The caller stamps first_seen_at on insert; the mapper never invents one.
    assert "first_seen_at" not in values


def test_a_delivered_order_gets_the_hold_window() -> None:
    payload = order_payload(normalized_status="delivered", status="Delivered")

    values = map_order(payload, now=NOW, clear_hold_days=14)

    assert values["lifecycle_state"] is VintedOrderLifecycle.DELIVERED_HOLD
    # delivered_at is the order's own status_updated_at, not "now".
    assert values["delivered_at"] == datetime(2026, 12, 12, 9, 30)
    assert values["estimated_clear_at"] == datetime(2026, 12, 26, 9, 30)
    assert values["cleared_at"] is None


def test_a_long_delivered_order_maps_straight_to_cleared() -> None:
    payload = order_payload(
        normalized_status="completed",
        status="Completed",
        status_updated_at="2026-11-01T08:00:00Z",
    )

    values = map_order(payload, now=NOW, clear_hold_days=14)

    assert values["lifecycle_state"] is VintedOrderLifecycle.CLEARED_AVAILABLE
    assert values["cleared_at"] == values["estimated_clear_at"]
    assert values["cleared_at"] == datetime(2026, 11, 15, 8, 0)


def test_transition_timestamps_are_preserved_across_syncs() -> None:
    first = map_order(order_payload(normalized_status="delivered", status="Delivered"), now=NOW)
    row = _Row(
        lifecycle_state=first["lifecycle_state"],
        delivered_at=first["delivered_at"],
        estimated_clear_at=first["estimated_clear_at"],
    )

    second = map_order(
        order_payload(normalized_status="delivered", status="Delivered"),
        now=NOW + timedelta(days=20),
        current=row,
    )

    assert second["delivered_at"] == first["delivered_at"]
    assert second["estimated_clear_at"] == first["estimated_clear_at"]
    assert second["lifecycle_state"] is VintedOrderLifecycle.CLEARED_AVAILABLE
    assert second["cleared_at"] == first["estimated_clear_at"]


def test_cancelled_and_returned_stamp_their_timestamps() -> None:
    cancelled = map_order(order_payload(normalized_status="cancelled"), now=NOW)
    assert cancelled["lifecycle_state"] is VintedOrderLifecycle.CANCELLED
    assert cancelled["cancelled_at"] == NOW

    returned = map_order(order_payload(normalized_status="returning"), now=NOW)
    assert returned["lifecycle_state"] is VintedOrderLifecycle.RETURNED_REFUNDED
    assert returned["refunded_at"] == NOW


def test_a_payload_without_optional_blocks_still_maps() -> None:
    payload = order_payload()
    payload.pop("buyer")
    payload.pop("account")
    payload.pop("shipping_address")
    payload.pop("items")

    values = map_order(payload, now=NOW)

    assert values["buyer_login"] is None
    assert values["account_login"] is None
    assert values["ship_name"] is None
    assert values["item_count"] == 1


def test_map_order_item_maps_prices_and_the_product_link() -> None:
    item = order_item_payload()
    values = map_order_item(item, now=NOW, currency="EUR", product_id=42)

    assert values["dotb_order_item_id"] == item["id"]
    assert values["sku"] == "SKU-0001"
    assert values["product_id"] == 42
    assert values["original_price_cents"] == 4500
    assert values["selling_price_cents"] == 3500
    assert values["purchase_price_cents"] == 1200
    assert values["currency"] == "EUR"
    assert values["vinted_id"] == 987654321
    assert values["last_synced_at"] == NOW


def test_map_account_reads_both_connection_blocks() -> None:
    account = {
        "id": ACCOUNT_ID,
        "vinted_id": 123456789,
        "login": "seller-fr",
        "country": "FR",
        "channel": "desktop",
        "desktop": {"connected": True, "last_seen_at": "2026-12-20T10:00:00Z"},
        "bridge": {"connected": False, "last_seen_at": None, "automations": []},
    }

    values = map_account(account, now=NOW, scopes="accounts_read orders_read")

    assert values["dotb_account_id"] == ACCOUNT_ID
    assert values["channel"] == "desktop"
    assert values["desktop_connected"] is True
    assert values["desktop_last_seen_at"] == datetime(2026, 12, 20, 10, 0)
    assert values["bridge_connected"] is False
    assert values["bridge_last_seen_at"] is None
    assert values["token_scopes"] == "accounts_read orders_read"
    assert values["last_synced_at"] == NOW


def test_event_order_id_extraction_is_defensive() -> None:
    created = {"type": "order.created"}
    assert extract_order_id_from_event({**created, "data": {"order_id": "A"}}) == "A"
    assert extract_order_id_from_event({**created, "data": {"dotb_order_id": "B"}}) == "B"
    assert extract_order_id_from_event({**created, "data": {"order": {"id": "C"}}}) == "C"
    # A bare `id` is only taken for order.* events.
    claim = {"type": "order.claim_opened"}
    assert extract_order_id_from_event({**claim, "data": {"id": "D"}}) == "D"
    publish = {"type": "publish.succeeded"}
    assert extract_order_id_from_event({**publish, "data": {"id": "E"}}) is None
    assert extract_order_id_from_event({**created, "data": {}}) is None
    assert extract_order_id_from_event(created) is None
    assert extract_order_id_from_event(None) is None


def test_is_order_event() -> None:
    assert is_order_event("order.created")
    assert is_order_event("order.status_changed")
    assert not is_order_event("publish.succeeded")
    assert not is_order_event(None)
