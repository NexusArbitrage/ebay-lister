"""Sell Fulfillment orders — the second half of "what actually sold".

``quantity_sold`` cannot be derived from the inventory feed: eBay reports *remaining* quantity
there, so a listing that started at 3 and sold 2 looks identical to one that started at 1. The
orders feed is what closes that gap, which is why sync reads it once per run (paged, one call
per 100 orders) and never per listing.

Deliberate details:

* The filter is ``creationdate:[<lookback>..<now>]`` so a long-lived account does not replay
  years of orders on every sync. ``EBAY_SALES_LOOKBACK_DAYS`` bounds it.
* Refunds are subtracted rather than counted: an order whose line item came back never sold.
* ``403`` is handled by the *caller* (:mod:`app.services.inventory_sync`), because reading
  orders needs ``sell.fulfillment`` and a token minted before that scope existed is a
  degraded-but-still-useful sync, not a failure.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from app.core.config import Settings, get_settings
from app.services.ebay.client import EbayClient
from app.services.ebay.pagination import DEFAULT_MAX_PAGES, DEFAULT_PAGE_SIZE, iter_collection

#: Sell Fulfillment order collection.
ORDERS_PATH = "/sell/fulfillment/v1/order"

#: eBay's timestamp format inside a filter (milliseconds + ``Z``).
FILTER_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"


def iter_orders(
    client: EbayClient,
    *,
    since: datetime,
    until: datetime | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
) -> Iterator[dict[str, Any]]:
    """Every order created in ``[since, until]``, one metered call per page."""
    window_end = until or datetime.now(UTC)
    return iter_collection(
        client,
        ORDERS_PATH,
        key="orders",
        params={"filter": order_filter(since, window_end)},
        page_size=page_size,
        max_pages=max_pages,
    )


def sales_window(settings: Settings | None = None) -> tuple[datetime, datetime]:
    """``(since, until)`` for the configured lookback, in UTC."""
    resolved = settings or get_settings()
    until = datetime.now(UTC)
    days = max(0, int(resolved.ebay_sales_lookback_days))
    return until - timedelta(days=days), until


def order_filter(since: datetime, until: datetime) -> str:
    """``creationdate:[2026-10-01T00:00:00.000Z..2026-12-10T12:00:00.000Z]``."""
    return f"creationdate:[{_ebay_datetime(since)}..{_ebay_datetime(until)}]"


def _ebay_datetime(value: datetime) -> str:
    """Naive timestamps are UTC (how SQLite stores them); eBay wants milliseconds + ``Z``."""
    moment = value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    return moment.strftime(FILTER_DATETIME_FORMAT)


def sold_units_by_sku(orders: Iterable[Mapping[str, Any]]) -> dict[str, int]:
    """Units sold per SKU across ``orders`` (refunded line items are not sales).

    An order that eBay reports as fully refunded, or a line item eBay reports as refunded,
    contributes nothing: ``quantity_sold`` is meant to answer "how many of these left the shelf
    for good", and a returned item did not.
    """
    sold: dict[str, int] = {}
    for line in sold_line_items(orders):
        sold[line.sku] = sold.get(line.sku, 0) + line.quantity
    return sold


@dataclass(frozen=True, slots=True)
class OrderLine:
    """One non-refunded ``(order, SKU)`` line — the unit "sold" and "to pick" are both built on."""

    order_id: str
    sku: str
    quantity: int
    ordered_at: datetime | None


def sold_line_items(orders: Iterable[Mapping[str, Any]]) -> list[OrderLine]:
    """Every non-refunded ``(order, SKU, quantity)`` line in ``orders``, in feed order.

    :func:`sold_units_by_sku` counts these and the dispatch pick list turns them into work, so
    "what counts as a sale" (order refunded, line refunded, blank SKU, non-positive quantity) is
    decided in exactly one place. ``order_id`` is ``""`` when eBay omitted it; such a line still
    counts as a sale but cannot become a pick-list row.
    """
    lines: list[OrderLine] = []
    for order in orders:
        if not isinstance(order, Mapping) or _is_refunded(order):
            continue
        line_items = order.get("lineItems")
        if not isinstance(line_items, list):
            continue
        order_id = str(order.get("orderId") or "").strip()
        ordered_at = _as_datetime(order.get("creationDate"))
        for line_item in line_items:
            if not isinstance(line_item, Mapping) or _is_refunded(line_item):
                continue
            sku = str(line_item.get("sku") or "").strip()
            if not sku:
                continue
            quantity = _as_int(line_item.get("quantity"))
            if quantity is None or quantity <= 0:
                continue
            lines.append(
                OrderLine(
                    order_id=order_id,
                    sku=sku,
                    quantity=quantity,
                    ordered_at=ordered_at,
                )
            )
    return lines


def _is_refunded(entry: Mapping[str, Any]) -> bool:
    """``True`` for a fully refunded order/line item (partial refunds still count as sales)."""
    for field in ("orderPaymentStatus", "lineItemPaymentStatus"):
        status = str(entry.get(field) or "").strip().upper()
        if status == "FULLY_REFUNDED":
            return True
    return False


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_datetime(value: Any) -> datetime | None:
    """``2026-12-10T14:03:00.000Z`` → naive UTC (the way SQLite stores every timestamp)."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC).replace(tzinfo=None) if parsed.tzinfo else parsed


__all__ = [
    "FILTER_DATETIME_FORMAT",
    "ORDERS_PATH",
    "OrderLine",
    "iter_orders",
    "order_filter",
    "sales_window",
    "sold_line_items",
    "sold_units_by_sku",
]
