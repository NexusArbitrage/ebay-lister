"""Pure payload → row mapping for Vinted orders, items and accounts.

No database, no HTTP: every function here takes a Dotb payload (a plain ``dict``) and returns
the column values for one row, so the mapping rules are unit-testable in isolation.

The one rule with real business meaning is :func:`derive_lifecycle`: which money-cycle state
our mirror reports for an order. Dotb's ``normalized_status`` is the input; the clear-hold
window (``VINTED_CLEAR_HOLD_DAYS``) turns ``delivered`` / ``completed`` into
``DELIVERED_HOLD`` until ``estimated_clear_at`` passes, and then into ``CLEARED_AVAILABLE``.
``WITHDRAWN`` is reserved for Phase 2: nothing in the Dotb payload maps to it, and an order
already in it stays there.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from app.db.enums import VintedOrderLifecycle

#: Dotb ``normalized_status`` values that mean the parcel reached the buyer.
DELIVERED_STATUSES: frozenset[str] = frozenset({"delivered", "completed"})

#: Dotb ``normalized_status`` values that mean a return / refund instead of a payout.
RETURNED_STATUSES: frozenset[str] = frozenset({"returning"})

#: ``transaction_user_status`` spellings that override the normalized status.
CANCELLED_USER_STATUSES: frozenset[str] = frozenset({"cancelled", "canceled"})
REFUNDED_USER_STATUSES: frozenset[str] = frozenset({"refunded", "returned", "refunding"})


def clean_text(value: Any, limit: int) -> str | None:
    """Trimmed string capped at ``limit``; ``None`` for blank/absent values."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:limit]


def to_int(value: Any) -> int | None:
    """Best-effort integer (``None`` when absent or not numeric)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def to_bool(value: Any) -> bool | None:
    """Tri-state boolean: ``None`` when the payload does not say."""
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    lowered = str(value).strip().lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def parse_datetime(value: Any) -> datetime | None:
    """ISO-8601 (with ``Z`` or an offset) → naive UTC; ``None`` when absent or unparsable."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value
        return value.astimezone(UTC).replace(tzinfo=None)
    text = str(value).strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = f"{text[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    return parsed


def to_cents(value: Any) -> int | None:
    """Dotb's decimal money string (``"12.50"``) → integer cents (``1250``).

    ``None`` for absent/blank/unparsable values — never ``0`` by accident. Rounds half-up
    so ``"0.005"`` becomes 1 cent rather than banker's-zero.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value * 100
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    if not amount.is_finite():
        return None
    cents = (amount * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(cents)


def derive_lifecycle(
    normalized_status: str | None,
    transaction_user_status: str | None = None,
    *,
    current: VintedOrderLifecycle | None = None,
    estimated_clear_at: datetime | None = None,
    cleared_at: datetime | None = None,
    now: datetime | None = None,
) -> VintedOrderLifecycle:
    """The money-cycle state of one order, from Dotb's statuses plus our own timestamps.

    Precedence: cancelled, then returned/refunded, then our reserved ``WITHDRAWN``, then the
    delivered hold (``DELIVERED_HOLD`` → ``CLEARED_AVAILABLE`` once ``estimated_clear_at``
    passed or the order already cleared), else ``IN_TRANSIT``. A cleared order never slips
    back to ``IN_TRANSIT`` when Dotb re-sends it without a status.
    """
    normalized = (normalized_status or "").strip().lower()
    user_status = (transaction_user_status or "").strip().lower()
    if normalized == "cancelled" or user_status in CANCELLED_USER_STATUSES:
        return VintedOrderLifecycle.CANCELLED
    if normalized in RETURNED_STATUSES or user_status in REFUNDED_USER_STATUSES:
        return VintedOrderLifecycle.RETURNED_REFUNDED
    if current is VintedOrderLifecycle.WITHDRAWN:
        return VintedOrderLifecycle.WITHDRAWN
    if normalized in DELIVERED_STATUSES:
        if current is VintedOrderLifecycle.CLEARED_AVAILABLE or cleared_at is not None:
            return VintedOrderLifecycle.CLEARED_AVAILABLE
        moment = now or datetime.now(UTC).replace(tzinfo=None)
        if estimated_clear_at is not None and estimated_clear_at <= moment:
            return VintedOrderLifecycle.CLEARED_AVAILABLE
        return VintedOrderLifecycle.DELIVERED_HOLD
    if current is VintedOrderLifecycle.CLEARED_AVAILABLE:
        return VintedOrderLifecycle.CLEARED_AVAILABLE
    return VintedOrderLifecycle.IN_TRANSIT


def map_account(
    account: Mapping[str, Any],
    *,
    now: datetime,
    scopes: str = "",
) -> dict[str, Any]:
    """Column values for one :class:`~app.models.vinted.VintedAccount` row."""
    desktop = account.get("desktop")
    bridge = account.get("bridge")
    desktop_block = desktop if isinstance(desktop, Mapping) else {}
    bridge_block = bridge if isinstance(bridge, Mapping) else {}
    return {
        "dotb_account_id": str(account.get("id") or "").strip(),
        "login": clean_text(account.get("login"), 128),
        "vinted_id": to_int(account.get("vinted_id")),
        "country": clean_text(account.get("country"), 8),
        "channel": clean_text(account.get("channel"), 16),
        "desktop_connected": to_bool(desktop_block.get("connected")),
        "desktop_last_seen_at": parse_datetime(desktop_block.get("last_seen_at")),
        "bridge_connected": to_bool(bridge_block.get("connected")),
        "bridge_last_seen_at": parse_datetime(bridge_block.get("last_seen_at")),
        "token_scopes": clean_text(scopes, 512),
        "last_synced_at": now,
        "raw": dict(account),
    }


def map_order(
    order: Mapping[str, Any],
    *,
    now: datetime,
    account_row_id: int | None = None,
    current: Any | None = None,
    clear_hold_days: int = 14,
) -> dict[str, Any]:
    """Column values for one :class:`~app.models.vinted.VintedOrder` row.

    ``current`` is the existing row (or ``None`` for a new order): the transition timestamps
    are carried forward and only stamped the first time a transition is observed.
    """
    account = order.get("account")
    account_block = account if isinstance(account, Mapping) else {}
    buyer = order.get("buyer")
    buyer_block = buyer if isinstance(buyer, Mapping) else {}
    shipping = order.get("shipping_address")
    ship = shipping if isinstance(shipping, Mapping) else {}

    normalized = clean_text(order.get("normalized_status"), 32)
    user_status = clean_text(order.get("transaction_user_status"), 64)

    current_state: VintedOrderLifecycle | None = getattr(current, "lifecycle_state", None)
    delivered_at: datetime | None = getattr(current, "delivered_at", None)
    estimated_clear_at: datetime | None = getattr(current, "estimated_clear_at", None)
    cleared_at: datetime | None = getattr(current, "cleared_at", None)
    refunded_at: datetime | None = getattr(current, "refunded_at", None)
    cancelled_at: datetime | None = getattr(current, "cancelled_at", None)
    withdrawn_at: datetime | None = getattr(current, "withdrawn_at", None)

    if (normalized or "").lower() in DELIVERED_STATUSES:
        if delivered_at is None:
            delivered_at = parse_datetime(order.get("status_updated_at")) or now
        if estimated_clear_at is None:
            estimated_clear_at = delivered_at + timedelta(days=max(0, int(clear_hold_days)))

    lifecycle_state = derive_lifecycle(
        normalized,
        user_status,
        current=current_state,
        estimated_clear_at=estimated_clear_at,
        cleared_at=cleared_at,
        now=now,
    )
    if lifecycle_state is VintedOrderLifecycle.CANCELLED and cancelled_at is None:
        cancelled_at = now
    if lifecycle_state is VintedOrderLifecycle.RETURNED_REFUNDED and refunded_at is None:
        refunded_at = now
    if lifecycle_state is VintedOrderLifecycle.CLEARED_AVAILABLE and cleared_at is None:
        cleared_at = estimated_clear_at or now

    items = order.get("items")
    item_count = to_int(order.get("item_count"))
    if item_count is None:
        item_count = len(items) if isinstance(items, list) else 0

    return {
        "dotb_order_id": str(order.get("id") or "").strip(),
        "account_id": account_row_id,
        "account_login": clean_text(account_block.get("login"), 128),
        "buyer_login": clean_text(buyer_block.get("login"), 128),
        "buyer_name": clean_text(buyer_block.get("name"), 255),
        "buyer_country_code": clean_text(buyer_block.get("country_code"), 8),
        "customer_id": clean_text(order.get("customer_id"), 64),
        "title": clean_text(order.get("title"), 512),
        "status": clean_text(order.get("status"), 32),
        "normalized_status": normalized,
        "transaction_user_status": user_status,
        "lifecycle_state": lifecycle_state,
        "order_date": parse_datetime(order.get("order_date")),
        "status_updated_at": parse_datetime(order.get("status_updated_at")),
        "shipping_deadline_date": parse_datetime(order.get("shipping_deadline_date")),
        "ready_for_pickup_at": parse_datetime(order.get("ready_for_pickup_at")),
        "delivered_at": delivered_at,
        "estimated_clear_at": estimated_clear_at,
        "cleared_at": cleared_at,
        "refunded_at": refunded_at,
        "cancelled_at": cancelled_at,
        "withdrawn_at": withdrawn_at,
        "currency": clean_text(order.get("currency"), 8),
        "original_price_cents": to_cents(order.get("original_price")),
        "subtotal_cents": to_cents(order.get("subtotal")),
        "subtotal_vat_cents": to_cents(order.get("subtotal_vat")),
        "shipping_cents": to_cents(order.get("shipping")),
        "shipping_vat_cents": to_cents(order.get("shipping_vat")),
        "service_fee_cents": to_cents(order.get("service_fee")),
        "vat_rate": clean_text(order.get("vat_rate"), 16),
        "payout_cents": to_cents(order.get("payout")),
        "gross_profit_cents": to_cents(order.get("gross_profit")),
        "total_cost_cents": to_cents(order.get("total_cost")),
        "item_count": item_count,
        "dotb_invoice_id": clean_text(order.get("invoice_id"), 64),
        "vinted_order_uuid": clean_text(order.get("vinted_order_uuid"), 64),
        "vinted_transaction_id": to_int(order.get("vinted_transaction_id")),
        "vinted_conversation_uuid": clean_text(order.get("vinted_conversation_uuid"), 64),
        "vinted_conversation_id": to_int(order.get("vinted_conversation_id")),
        "carrier_name": clean_text(order.get("carrier_name"), 64),
        "tracking_code": clean_text(order.get("tracking_code"), 128),
        "tracking_url": clean_text(order.get("tracking_url"), 512),
        "shipping_label_url": clean_text(order.get("shipping_label_url"), 1024),
        "note": clean_text(order.get("note"), 500),
        "ship_name": clean_text(ship.get("name"), 128),
        "ship_line1": clean_text(ship.get("line1"), 255),
        "ship_line2": clean_text(ship.get("line2"), 255),
        "ship_city": clean_text(ship.get("city"), 128),
        "ship_postal_code": clean_text(ship.get("postal_code"), 32),
        "ship_country_code": clean_text(ship.get("country_code"), 8),
        "last_synced_at": now,
        "raw": dict(order),
    }


def map_order_item(
    item: Mapping[str, Any],
    *,
    now: datetime,
    currency: str | None = None,
    product_id: int | None = None,
) -> dict[str, Any]:
    """Column values for one :class:`~app.models.vinted.VintedOrderItem` row."""
    return {
        "dotb_order_item_id": str(item.get("id") or "").strip(),
        "vinted_item_id": clean_text(item.get("vinted_item_id"), 64),
        "vinted_id": to_int(item.get("vinted_id")),
        "title": clean_text(item.get("title"), 512),
        "catalog_id": to_int(item.get("catalog_id")),
        "sku": clean_text(item.get("sku"), 64),
        "product_id": product_id,
        "location": clean_text(item.get("location"), 64),
        "thumbnail_url": clean_text(item.get("thumbnail_url"), 1024),
        "supplier_link": clean_text(item.get("supplier_link"), 1024),
        "original_price_cents": to_cents(item.get("original_price")),
        "selling_price_cents": to_cents(item.get("selling_price")),
        "purchase_price_cents": to_cents(item.get("purchase_price")),
        "currency": currency,
        "last_synced_at": now,
    }


def is_order_event(event_type: str | None) -> bool:
    """``order.created`` / ``order.status_changed`` / ``order.claim_opened`` — not ``publish.*``."""
    return bool(event_type) and str(event_type).strip().lower().startswith("order.")


def extract_order_id_from_event(payload: Mapping[str, Any] | None) -> str | None:
    """The Dotb order uuid an event refers to, when the payload carries one.

    Dotb documents ``data`` as an open object, so this reads it defensively: ``order_id`` /
    ``dotb_order_id`` first, then a nested ``order.id``, then the bare ``id`` of an
    ``order.*`` event. Anything else returns ``None`` (the event is stored and ignored).

    Live payloads resolve through that last branch: a real ``order.created`` delivery put the
    whole order object under ``data`` with no ``order_id``, ``dotb_order_id`` or ``order`` key,
    so the id came from ``data.id`` alone. Keep the ``is_order_event`` branch in any refactor —
    drop it and every live event reads as "carries no order id" and is stored ``IGNORED``.
    """
    if not isinstance(payload, Mapping):
        return None
    event_type = str(payload.get("type") or "")
    data = payload.get("data")
    if not isinstance(data, Mapping):
        return None
    for key in ("order_id", "dotb_order_id"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    nested = data.get("order")
    if isinstance(nested, Mapping):
        value = nested.get("id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    if is_order_event(event_type):
        # The live ``order.created`` shape: the whole order object under ``data`` (see docstring).
        value = data.get("id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


__all__ = [
    "CANCELLED_USER_STATUSES",
    "DELIVERED_STATUSES",
    "REFUNDED_USER_STATUSES",
    "RETURNED_STATUSES",
    "clean_text",
    "derive_lifecycle",
    "extract_order_id_from_event",
    "is_order_event",
    "map_account",
    "map_order",
    "map_order_item",
    "parse_datetime",
    "to_bool",
    "to_cents",
    "to_int",
]
