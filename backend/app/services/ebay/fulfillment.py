"""Sell Fulfillment orders — the second half of "what actually sold".

``quantity_sold`` cannot be derived from the inventory feed: eBay reports *remaining* quantity
there, so a listing that started at 3 and sold 2 looks identical to one that started at 1. The
orders feed is what closes that gap, which is why sync reads it once per run (paged, one call
per 100 orders) and never per listing.

Deliberate details:

* The filter is ``creationdate:[<lookback>..<now>]`` so a long-lived account does not replay
  years of orders on every sync. ``EBAY_SALES_LOOKBACK_DAYS`` bounds it.
* Refunds are subtracted rather than counted: an order whose line item came back never sold.
* **The same order also says whether a label was bought.** ``orderFulfillmentStatus`` and
  ``lineItems[].lineItemFulfillmentStatus`` (``FULFILLED``) plus whatever ``shipments[]`` the
  feed carries inline (``shippingCarrierCode``, ``shipmentTrackingNumber``, ``shippedDate``) are
  read here, from the payload the paging walk has already paid for — there is **no**
  ``fulfillmentHrefs`` follow-up, so the label stamp costs zero extra calls. Every field is read
  defensively: a missing or unknown value degrades to ``None`` rather than a guess. ``FULFILLED``
  means *the postage is bought*, never *the parcel left*: the caller stores it as
  ``label_purchased_at`` and leaves ``dispatched_at`` to a human.
* **The buyer the sheet needs is in the same payload.** ``fulfillmentStartInstructions[]`` carries
  ``shippingStep.shipTo.fullName`` and — one level deeper, on the nested ``contactAddress``
  (an ``Address``) — the ``postalCode``; :func:`sold_line_items` reads them for free so the
  printed Pick & Pack sheet can name the parcel.
* **The one follow-up call is opt-in.** :func:`get_shipping_fulfillment` reads
  ``GET /order/{orderId}/shipping_fulfillment`` for the parcels whose order payload carried no
  ``shipments[]``. It is never called from here implicitly: the caller
  (:mod:`app.services.inventory_sync`) decides, caps and prices it.
* ``403`` is handled by the *caller* (:mod:`app.services.inventory_sync`), because reading
  orders needs ``sell.fulfillment`` and a token minted before that scope existed is a
  degraded-but-still-useful sync, not a failure.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

from app.core.config import Settings, get_settings
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayApiError
from app.services.ebay.pagination import DEFAULT_MAX_PAGES, DEFAULT_PAGE_SIZE, iter_collection

#: Sell Fulfillment order collection.
ORDERS_PATH = "/sell/fulfillment/v1/order"

#: One order's fulfillment records — the *capped, opt-in* follow-up behind the inline shipments.
SHIPPING_FULFILLMENT_PATH = "/sell/fulfillment/v1/order/{order_id}/shipping_fulfillment"

#: eBay's timestamp format inside a filter (milliseconds + ``Z``).
FILTER_DATETIME_FORMAT = "%Y-%m-%dT%H:%M:%S.000Z"

#: The one fulfillment state that means "the parcel left" — shared by the order and its lines.
#: ``PARTIALLY_FULFILLED`` is deliberately not it: that says *some* line shipped, and the line
#: items say which.
FULFILLED_STATUS = "FULFILLED"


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
    """One non-refunded ``(order, SKU)`` line — the unit "sold" and "to pick" are both built on.

    ``fulfilled`` and the carrier/tracking pair are what the *same* payload says about the
    parcel: the line that says "sold" also says "the label is bought", which is how a pick row
    ends up *label ready* without anyone tapping it. ``label_purchased_at`` is eBay's
    ``shippedDate`` when the feed sent one (``None`` otherwise — the caller stamps its own
    moment). ``buyer_name`` / ``buyer_postcode`` are the ``shipTo`` the order carried — the name
    from ``shipTo.fullName``, the postcode from the nested ``shipTo.contactAddress.postalCode``.
    """

    order_id: str
    sku: str
    quantity: int
    ordered_at: datetime | None
    fulfilled: bool = False
    carrier_name: str | None = None
    tracking_code: str | None = None
    label_purchased_at: datetime | None = None
    buyer_name: str | None = None
    buyer_postcode: str | None = None


def sold_line_items(
    orders: Iterable[Mapping[str, Any]],
    *,
    shipping_fulfillments: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
) -> list[OrderLine]:
    """Every non-refunded ``(order, SKU, quantity)`` line in ``orders``, in feed order.

    :func:`sold_units_by_sku` counts these and the dispatch pick list turns them into work, so
    "what counts as a sale" (order refunded, line refunded, blank SKU, non-positive quantity) is
    decided in exactly one place. ``order_id`` is ``""`` when eBay omitted it; such a line still
    counts as a sale but cannot become a pick-list row.

    Each line also carries the fulfillment evidence the order already holds: an order or line
    item eBay reports as ``FULFILLED``, plus the carrier and tracking number of the shipment
    that names it, plus the buyer's name and postcode. Nothing here follows
    ``fulfillmentHrefs`` — that would be a call per order. ``shipping_fulfillments`` is how a
    caller hands in the per-order fulfillment records it has *already* fetched
    (:func:`get_shipping_fulfillment`): they are used only for an order whose inline
    ``shipments[]`` named nothing, so the free answer always wins.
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
        order_fulfilled = _is_fulfilled(order.get("orderFulfillmentStatus"))
        shipments = order.get("shipments")
        shipment_rows = shipments if isinstance(shipments, list) else []
        if not shipment_rows and order_id:
            shipment_rows = list((shipping_fulfillments or {}).get(order_id, ()))
        buyer_name, buyer_postcode = _ship_to(order)
        for line_item in line_items:
            if not isinstance(line_item, Mapping) or _is_refunded(line_item):
                continue
            sku = str(line_item.get("sku") or "").strip()
            if not sku:
                continue
            quantity = _as_int(line_item.get("quantity"))
            if quantity is None or quantity <= 0:
                continue
            shipment = _shipment_for(shipment_rows, line_item)
            carrier_name, tracking_code, shipped_at = _shipment_details(shipment)
            lines.append(
                OrderLine(
                    order_id=order_id,
                    sku=sku,
                    quantity=quantity,
                    ordered_at=ordered_at,
                    # An order-level FULFILLED covers every line; otherwise the line must say
                    # so itself (a PARTIALLY_FULFILLED order ships some of its lines).
                    fulfilled=order_fulfilled
                    or _is_fulfilled(line_item.get("lineItemFulfillmentStatus")),
                    carrier_name=carrier_name,
                    tracking_code=tracking_code,
                    label_purchased_at=shipped_at,
                    buyer_name=buyer_name,
                    buyer_postcode=buyer_postcode,
                )
            )
    return lines


def get_shipping_fulfillment(client: EbayClient, order_id: str) -> list[dict[str, Any]]:
    """The fulfillment records eBay holds for one order — **one metered call**, opt-in.

    Only ever called by :mod:`app.services.inventory_sync`, for an order whose orders payload
    carried no inline ``shipments[]``: the feed already answered for most parcels, so this is
    the exception, bounded by ``EBAY_LABEL_DETAIL_MAX_CALLS``. A ``404`` means eBay has no
    fulfillment record for that order yet, which is a state rather than an error; anything else
    raises :class:`EbayApiError` for the caller to degrade on.
    """
    ref = str(order_id or "").strip()
    if not ref:
        return []
    path = SHIPPING_FULFILLMENT_PATH.format(order_id=quote(ref, safe=""))
    try:
        payload = client.get_json(path)
    except EbayApiError as exc:
        if getattr(exc, "http_status", None) == 404:
            return []
        raise
    rows = payload.get("fulfillments") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        return []
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def _ship_to(order: Mapping[str, Any]) -> tuple[str | None, str | None]:
    """``(buyer name, postcode)`` off one order's ``fulfillmentStartInstructions``.

    eBay sends one instruction per fulfillment type; the ``SHIP_TO`` one is the label's address,
    and when eBay sends exactly one instruction without a type that is the only candidate. Every
    step is optional, so a payload with no instructions yields ``(None, None)`` rather than a
    guess. The name and the postcode are not stored at the same level — see the note at the
    bottom of this function.
    """
    instructions = order.get("fulfillmentStartInstructions")
    rows = (
        [row for row in instructions if isinstance(row, Mapping)]
        if isinstance(instructions, list)
        else []
    )
    if not rows:
        return None, None
    chosen: Mapping[str, Any] | None = next(
        (
            row
            for row in rows
            if str(row.get("fulfillmentInstructionsType") or "").strip().upper() == "SHIP_TO"
        ),
        None,
    )
    if chosen is None:
        chosen = rows[0] if len(rows) == 1 else None
    if chosen is None:
        return None, None
    step = chosen.get("shippingStep")
    if not isinstance(step, Mapping):
        return None, None
    ship_to = step.get("shipTo")
    if not isinstance(ship_to, Mapping):
        return None, None
    # eBay sends an ``ExtendedContact``: ``fullName`` sits on ``shipTo`` itself, but the postcode
    # lives on the nested ``contactAddress`` (an ``Address``) — reading ``shipTo.postalCode``
    # alone is what printed a blank postcode on the Pick & Pack sheet. A payload that flattens
    # the address is still honoured, and a missing or unreadable ``contactAddress`` yields
    # ``None`` rather than a guess.
    address = ship_to.get("contactAddress")
    contact = address if isinstance(address, Mapping) else {}
    return (
        _text(ship_to.get("fullName")) or _text(contact.get("fullName")),
        _text(contact.get("postalCode")) or _text(ship_to.get("postalCode")),
    )


def _is_fulfilled(value: Any) -> bool:
    """``True`` only for eBay's ``FULFILLED`` (case- and whitespace-tolerant)."""
    return str(value or "").strip().upper() == FULFILLED_STATUS


def _shipment_for(
    shipments: Sequence[Any], line_item: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    """The ``shipments[]`` entry that carries this line, when the feed names one.

    eBay links a shipment to its lines through ``shipmentLineItem[].lineItemId``. When *no*
    shipment names any line at all, an order with exactly one shipment can only mean this line;
    as soon as one names its lines, a line that is not among them gets ``None`` rather than
    another parcel's tracking number.
    """
    rows = [row for row in shipments if isinstance(row, Mapping)]
    if not rows:
        return None
    line_id = _text(line_item.get("lineItemId"))
    named = False
    if line_id:
        for row in rows:
            refs = _line_refs(row)
            if refs:
                named = True
            if line_id in refs:
                return row
    if named:
        return None
    return rows[0] if len(rows) == 1 else None


def _line_refs(shipment: Mapping[str, Any]) -> set[str]:
    """The ``lineItemId``s a shipment says it carries (empty when eBay sent none)."""
    refs = shipment.get("shipmentLineItem") or shipment.get("shipmentLineItems")
    if not isinstance(refs, list):
        return set()
    return {
        line_id
        for ref in refs
        if isinstance(ref, Mapping) and (line_id := _text(ref.get("lineItemId")))
    }


def _shipment_details(
    shipment: Mapping[str, Any] | None,
) -> tuple[str | None, str | None, datetime | None]:
    """``(carrier, tracking, shipped_at)`` off one shipment; every part may be missing.

    eBay's own names come first (``shippingCarrierCode``, ``shipmentTrackingNumber``,
    ``shippedDate``); the plain spellings are accepted too because a fixture or an older
    payload may use them, and a shipment with no carrier simply yields ``None``.
    """
    if shipment is None:
        return None, None, None
    carrier = (
        _text(shipment.get("shippingCarrierCode"))
        or _text(shipment.get("carrierName"))
        or _text(shipment.get("carrierCode"))
    )
    tracking = _text(shipment.get("shipmentTrackingNumber")) or _text(
        shipment.get("trackingNumber")
    )
    shipped_at = _as_datetime(shipment.get("shippedDate") or shipment.get("shipmentDate"))
    return carrier, tracking, shipped_at


def _text(value: Any) -> str | None:
    """A trimmed, non-empty string, else ``None`` — a blank tracking number is not a value."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None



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
    "FULFILLED_STATUS",
    "ORDERS_PATH",
    "SHIPPING_FULFILLMENT_PATH",
    "OrderLine",
    "get_shipping_fulfillment",
    "iter_orders",
    "order_filter",
    "sales_window",
    "sold_line_items",
    "sold_units_by_sku",
]
