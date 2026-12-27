"""Pure-function tests for :mod:`app.services.ebay.fulfillment` — what one order payload says.

Two questions are answered here, both from the **same** payload the orders walk already paid for:

* **Is a label bought?** ``orderFulfillmentStatus`` / ``lineItems[].lineItemFulfillmentStatus``
  (``FULFILLED``) plus the inline ``shipments[]`` carrier, tracking number and ``shippedDate``.
  ``FULFILLED`` is a *label*, never a dispatch (migration 0025).
* **Who is it for?** ``fulfillmentStartInstructions[].shippingStep.shipTo`` — an
  ``ExtendedContact`` whose ``fullName`` sits on it directly and whose ``postalCode`` lives one
  level down on ``shipTo.contactAddress`` (an ``Address``): what the printed Pick & Pack sheet
  puts on the parcel.

:func:`get_shipping_fulfillment` is the one opt-in follow-up call; it is exercised against the
offline fake so a wrong path, a wrong key or a swallowed ``404`` would fail here.
"""

from __future__ import annotations

from datetime import datetime

from app.services.ebay import fulfillment

from ebay_factory import FakeEbay, make_client, make_settings, ship_to_contact


def _order(
    order_id: str = "O-1",
    *,
    quantity: int = 1,
    status: str | None = None,
    line_status: str | None = None,
    shipments: list | None = None,
    ship_to: dict | None = None,
) -> dict:
    """One ``GET /order`` entry, with only the parts a test asked for."""
    line: dict = {"lineItemId": "LI-1", "sku": "SKU-0001", "quantity": quantity}
    if line_status is not None:
        line["lineItemFulfillmentStatus"] = line_status
    order: dict = {
        "orderId": order_id,
        "creationDate": "2026-12-01T09:30:00.000Z",
        "lineItems": [line],
    }
    if status is not None:
        order["orderFulfillmentStatus"] = status
    if shipments is not None:
        order["shipments"] = shipments
    if ship_to is not None:
        order["fulfillmentStartInstructions"] = [
            {"fulfillmentInstructionsType": "SHIP_TO", "shippingStep": {"shipTo": ship_to}}
        ]
    return order


def test_fulfilled_order_is_label_ready_with_its_shipment_details() -> None:
    lines = fulfillment.sold_line_items(
        [
            _order(
                status="FULFILLED",
                shipments=[
                    {
                        "shippingCarrierCode": "RoyalMail",
                        "shipmentTrackingNumber": "RM123GB",
                        "shippedDate": "2026-12-02T10:00:00.000Z",
                        "shipmentLineItem": [{"lineItemId": "LI-1"}],
                    }
                ],
            )
        ]
    )

    assert len(lines) == 1
    line = lines[0]
    assert line.fulfilled is True
    assert (line.carrier_name, line.tracking_code) == ("RoyalMail", "RM123GB")
    # ``shippedDate`` is the label date, not a dispatch: FULFILLED never means "it left".
    assert line.label_purchased_at == datetime(2026, 12, 2, 10, 0)


def test_the_buyer_and_postcode_come_from_the_ship_to_instruction() -> None:
    """``fullName`` on ``shipTo`` and the postcode on the nested ``contactAddress``."""
    lines = fulfillment.sold_line_items(
        [_order(status="FULFILLED", ship_to=ship_to_contact("A Buyer", "SW1A 1AA"))]
    )

    assert (lines[0].buyer_name, lines[0].buyer_postcode) == ("A Buyer", "SW1A 1AA")


def test_a_flattened_postcode_on_ship_to_is_still_honoured() -> None:
    """A payload that puts ``postalCode`` straight on ``shipTo`` reads the same, not ``None``."""
    lines = fulfillment.sold_line_items(
        [_order(status="FULFILLED", ship_to={"fullName": "A Buyer", "postalCode": "SW1A 1AA"})]
    )

    assert (lines[0].buyer_name, lines[0].buyer_postcode) == ("A Buyer", "SW1A 1AA")


def test_a_contact_address_without_a_postcode_yields_no_postcode() -> None:
    """An address eBay sent half-filled is a missing value, never a guess."""
    missing = fulfillment.sold_line_items(
        [
            _order(
                status="FULFILLED",
                ship_to={"fullName": "A Buyer", "contactAddress": {"city": "London"}},
            )
        ]
    )
    unreadable = fulfillment.sold_line_items(
        [_order(status="FULFILLED", ship_to={"fullName": "A Buyer", "contactAddress": "nope"})]
    )

    assert (missing[0].buyer_name, missing[0].buyer_postcode) == ("A Buyer", None)
    assert (unreadable[0].buyer_name, unreadable[0].buyer_postcode) == ("A Buyer", None)


def test_the_ship_to_instruction_wins_over_another_fulfillment_type() -> None:
    """eBay sends one instruction per type; only ``SHIP_TO`` names the label's recipient."""
    order = _order(status="FULFILLED")
    order["fulfillmentStartInstructions"] = [
        {
            "fulfillmentInstructionsType": "IN_STORE_PICKUP",
            "shippingStep": {"shipTo": ship_to_contact("Shop Collection", "ZZ1 1ZZ")},
        },
        {
            "fulfillmentInstructionsType": "SHIP_TO",
            "shippingStep": {"shipTo": ship_to_contact("A Buyer", "SW1A 1AA")},
        },
    ]

    line = fulfillment.sold_line_items([order])[0]

    assert (line.buyer_name, line.buyer_postcode) == ("A Buyer", "SW1A 1AA")


def test_a_payload_without_a_ship_to_yields_no_buyer_rather_than_a_guess() -> None:
    line = fulfillment.sold_line_items([_order(status="FULFILLED")])[0]

    assert (line.buyer_name, line.buyer_postcode) == (None, None)
    assert line.label_purchased_at is None


def test_a_fetched_fulfillment_is_used_only_when_the_feed_named_no_shipment() -> None:
    fetched = {
        "O-1": [
            {
                "shipmentTrackingNumber": "RM-FETCHED",
                "shippingCarrierCode": "RoyalMail",
                "shippedDate": "2026-12-02T10:00:00.000Z",
            }
        ]
    }
    silent = fulfillment.sold_line_items(
        [_order(status="FULFILLED")], shipping_fulfillments=fetched
    )
    inline = fulfillment.sold_line_items(
        [
            _order(
                status="FULFILLED",
                shipments=[{"shipmentTrackingNumber": "RM-INLINE"}],
            )
        ],
        shipping_fulfillments=fetched,
    )

    assert silent[0].tracking_code == "RM-FETCHED"
    # The free answer always wins: the paid one is never allowed to overwrite it.
    assert inline[0].tracking_code == "RM-INLINE"


def test_get_shipping_fulfillment_reads_one_order_and_treats_404_as_nothing() -> None:
    fake = FakeEbay()
    fake.shipping_fulfillments["O-1"] = [
        {"shipmentTrackingNumber": "RM1", "shippingCarrierCode": "RoyalMail"}
    ]
    client = make_client(fake, make_settings())

    found = fulfillment.get_shipping_fulfillment(client, "O-1")
    missing = fulfillment.get_shipping_fulfillment(client, "O-404")

    assert [row["shipmentTrackingNumber"] for row in found] == ["RM1"]
    assert missing == []
    # One call per order, and the path is the per-order collection — never a feed walk.
    assert fake.shipping_fulfillment_requests == ["O-1", "O-404"]
    assert fulfillment.SHIPPING_FULFILLMENT_PATH.endswith("/shipping_fulfillment")


def test_get_shipping_fulfillment_skips_a_blank_order_id() -> None:
    fake = FakeEbay()
    client = make_client(fake, make_settings())

    assert fulfillment.get_shipping_fulfillment(client, "   ") == []
    assert fake.shipping_fulfillment_requests == []
