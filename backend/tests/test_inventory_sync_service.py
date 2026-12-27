"""Service-level tests for :mod:`app.services.inventory_sync`.

The HTTP layer is covered in ``test_inventory_api.py``; these tests call the service directly so
they can prove the two properties the module exists for:

* **Call shape** — one page of inventory items, one offer lookup per SKU (eBay refuses to page
  the offer collection without a ``sku``), one page of orders, and a hard stop at
  ``EBAY_SYNC_MAX_PAGES``.
* **State rules** — a sold-out listing becomes ``SOLD``, even when the bulk item collection
  still reports a stale ``1``, an ended offer becomes ``ENDED``, a quantity eBay omitted is
  lookup is reported without costing the rest of the run.

Rows are seeded straight into the session (a product, its SKU and its listing) because a service
test starts from data, not from a publish run.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from app.db.enums import OfferStatus, ProductStatus, SkuStatus
from app.models.dispatch import DispatchUnit
from app.models.ebay import ProductListing
from app.models.product import Product
from app.models.sku import Sku
from app.services import inventory_sync
from sqlalchemy import select
from sqlalchemy.orm import Session

from ebay_factory import (
    INVENTORY_ITEM_PATH,
    OFFERS_PATH,
    ORDERS_PATH,
    FakeEbay,
    make_client,
    make_settings,
    ship_to_contact,
)

MARKETPLACE = "EBAY_US"


@pytest.fixture
def fake() -> FakeEbay:
    return FakeEbay()


@pytest.fixture
def sync_client(fake: FakeEbay) -> Iterator[tuple[Any, Any]]:
    """``(settings, client)`` wired to the fake transport, with no retry sleeps."""
    settings = make_settings()
    yield settings, make_client(fake, settings)


def _seed(
    db: Session,
    *,
    sku: str,
    sequence: int = 1,
    quantity: int = 1,
    price_cents: int = 2_450,
    status: ProductStatus = ProductStatus.PUBLISHED,
    offer_status: OfferStatus = OfferStatus.PUBLISHED,
) -> Product:
    """A published product with one listing row, the way a publish run leaves them."""
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=status,
        title=f"Item {sku}",
        description="A described item for the sync tests.",
        category_id="15687",
        price_cents=price_cents,
        quantity=quantity,
    )
    db.add(product)
    db.flush()
    db.add(
        ProductListing(
            product_id=product.id,
            marketplace_id=MARKETPLACE,
            ebay_offer_id=f"OFFER-{sku}",
            ebay_listing_id=f"LISTING-OFFER-{sku}",
            offer_status=offer_status,
            quantity=quantity,
            price_cents=price_cents,
        )
    )
    db.flush()
    return product


def _item(sku: str, quantity: int | None) -> dict[str, Any]:
    """One ``GET /inventory_item`` row (``quantity=None`` omits the availability block)."""
    item: dict[str, Any] = {"sku": sku, "product": {"title": f"Item {sku}"}}
    if quantity is not None:
        item["availability"] = {"shipToLocationAvailability": {"quantity": quantity}}
    return item


def _offer(
    sku: str,
    *,
    status: str = "PUBLISHED",
    price: str = "24.50",
    available_quantity: int | None = None,
    listing_status: str | None = None,
    sold_quantity: int | None = None,
) -> dict[str, Any]:
    """One ``GET /offer`` row.

    ``available_quantity`` / ``listing_status`` / ``sold_quantity`` model what eBay answers for
    a listing that sold out: the offer stays ``PUBLISHED`` at ``availableQuantity: 0`` with
    ``listing.listingStatus: "OUT_OF_STOCK"`` and ``listing.soldQuantity`` beside it.
    """
    listing: dict[str, Any] = {"listingId": f"LISTING-OFFER-{sku}"}
    if listing_status is not None:
        listing["listingStatus"] = listing_status
    if sold_quantity is not None:
        listing["soldQuantity"] = sold_quantity
    offer: dict[str, Any] = {
        "offerId": f"OFFER-{sku}",
        "sku": sku,
        "status": status,
        "marketplaceId": MARKETPLACE,
        "pricingSummary": {"price": {"value": price, "currency": "USD"}},
        "listing": listing,
    }
    if available_quantity is not None:
        offer["availableQuantity"] = available_quantity
    return offer


def _listing_row(db: Session, product: Product) -> ProductListing:
    row = db.scalar(select(ProductListing).where(ProductListing.product_id == product.id))
    assert row is not None
    return row


# --------------------------------------------------------------------------- #
# Call shape
# --------------------------------------------------------------------------- #
def test_sync_pages_items_once_and_looks_up_each_sku(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    for index in range(1, 4):
        _seed(db_session, sku=f"SKU-{index:04d}", sequence=index)
    fake.inventory_items = [_item(f"SKU-{index:04d}", 2) for index in range(1, 4)]
    fake.all_offers = [_offer(f"SKU-{index:04d}") for index in range(1, 4)]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.products_scanned == 3
    assert outcome.products_updated == 3
    assert outcome.offers_seen == 3
    # 1 item page + 1 offer lookup per SKU + 1 orders page. eBay refuses to page the offer
    # collection (25707 without a sku), so the SKU list is what bounds the cost.
    assert outcome.ebay_calls == 5
    assert fake.count(INVENTORY_ITEM_PATH) == 1
    assert fake.count(ORDERS_PATH) == 1
    assert [row["sku"] for row in fake.offer_lookups] == ["SKU-0001", "SKU-0002", "SKU-0003"]


def test_sync_stops_at_max_pages(db_session, fake, sync_client) -> None:
    settings = make_settings(ebay_sync_page_size=2, ebay_sync_max_pages=1)
    client = make_client(fake, settings)

    for index in range(1, 4):
        _seed(db_session, sku=f"SKU-{index:04d}", sequence=index)
    fake.inventory_items = [_item(f"SKU-{index:04d}", 2) for index in range(1, 4)]
    fake.all_offers = [_offer(f"SKU-{index:04d}") for index in range(1, 4)]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    # Only the first page of two records was read, and nothing walked a second page.
    assert outcome.inventory_items == 2
    assert fake.count(INVENTORY_ITEM_PATH) == 1
    # Our own SKUs are still asked about — the page cap bounds eBay's feed, not our stock.
    assert fake.count(OFFERS_PATH) == 3
    assert outcome.ebay_calls == 5


def test_sync_skips_untracked_skus_by_default(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    _seed(db_session, sku="SKU-0001")
    # SKU-9999 exists on eBay but not in our catalogue: by default no offer lookup is spent on
    # it (include_untracked=False), which keeps a catalogue sync bounded to app-linked SKUs.
    fake.inventory_items = [_item("SKU-0001", 2), _item("SKU-9999", 1)]
    fake.all_offers = [_offer("SKU-0001")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert [row["sku"] for row in fake.offer_lookups] == ["SKU-0001"]
    assert outcome.inventory_items == 2
    assert outcome.products_scanned == 1


def test_sync_asks_about_a_sku_only_ebay_knows_when_opted_in(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    _seed(db_session, sku="SKU-0001")
    fake.inventory_items = [_item("SKU-0001", 2), _item("SKU-9999", 1)]
    fake.all_offers = [_offer("SKU-0001")]

    outcome = inventory_sync.sync_inventory(
        db_session, client, settings=settings, include_untracked=True
    )

    assert [row["sku"] for row in fake.offer_lookups] == ["SKU-0001", "SKU-9999"]
    assert outcome.products_scanned == 1
    # One item page + two offer lookups + one orders page.
    assert outcome.ebay_calls == 4


def test_sync_matches_a_sku_through_surrounding_whitespace(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    # A label scan can leave a trailing space in sku_code; the lookup must still be exact.
    product = _seed(db_session, sku=" SKU-0001 ")
    fake.inventory_items = [_item("SKU-0001", 5)]
    fake.all_offers = [_offer("SKU-0001")]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert [row["sku"] for row in fake.offer_lookups] == ["SKU-0001"]
    assert product.quantity == 5


# --------------------------------------------------------------------------- #
# Per-SKU offer lookups
# --------------------------------------------------------------------------- #
def test_sync_reads_an_offer_less_item_as_not_listed(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    # A run that died before publishing leaves a CREATED offer on a PUBLISHING product — not
    # a refresh_pending row (those are PUBLISHED/ENDED), so sync still reads the item.
    product = _seed(
        db_session,
        sku="SKU-0001",
        status=ProductStatus.PUBLISHING,
        offer_status=OfferStatus.CREATED,
    )
    # The inventory item exists but no offer was ever created: eBay answers 404, which is a
    # state (NOT_LISTED), not a problem worth reporting.
    fake.inventory_items = [_item("SKU-0001", 3)]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.errors == ()
    assert outcome.offers_seen == 0
    assert product.quantity == 3
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.CREATED
    assert listing.last_sync_error is None


def test_sync_isolates_a_sku_whose_offer_lookup_is_rejected(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    healthy = _seed(db_session, sku="SKU-0001")
    caught = _seed(db_session, sku="SKU-0002", sequence=2)
    fake.inventory_items = [_item("SKU-0001", 4)]
    fake.all_offers = [_offer("SKU-0001")]
    # A malformed local SKU: eBay rejects that one lookup with 25707 and the run carries on.
    fake.rejected_offer_lookup_skus = {"SKU-0002"}

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    # The healthy row synced.
    assert healthy.quantity == 4
    assert outcome.products_scanned == 2
    # The refused one kept everything it had and carries the reason instead.
    assert len(outcome.errors) == 1
    assert outcome.errors[0].startswith("SKU-0002: eBay refused the offer lookup (25707")
    listing = _listing_row(db_session, caught)
    assert listing.last_sync_error is not None
    assert listing.last_sync_error.startswith("eBay refused the offer lookup")
    # A refused lookup is not evidence that eBay has never heard of the SKU.
    assert inventory_sync.NO_EBAY_RECORD_ERROR not in listing.last_sync_error


# --------------------------------------------------------------------------- #
# State rules
# --------------------------------------------------------------------------- #
def test_sync_marks_a_sold_out_listing_as_sold(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 0)]
    fake.all_offers = [_offer("SKU-0001")]
    fake.orders = [
        {"orderId": "O-1", "lineItems": [{"sku": "SKU-0001", "quantity": 1}]},
    ]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.SOLD
    assert product.sold_at is not None
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.SOLD
    assert listing.quantity == 0
    assert listing.quantity_sold == 1
    assert outcome.sold_skus == 1


def test_sync_marks_a_sold_out_listing_as_sold_when_the_item_omits_availability(
    db_session, fake, sync_client
) -> None:
    """The item has no ``availability`` block; the offer already proves the sale."""
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", None)]
    # Exactly what a sold-out test sale left behind: PUBLISHED at 0, OUT_OF_STOCK, one sold.
    fake.all_offers = [
        _offer("SKU-0001", available_quantity=0, listing_status="OUT_OF_STOCK", sold_quantity=1)
    ]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.SOLD
    assert product.sold_at is not None
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.SOLD
    assert listing.quantity == 0
    assert listing.quantity_sold == 1


def test_sync_marks_a_sold_out_listing_as_sold_when_the_bulk_item_count_is_stale(
    db_session, fake, sync_client
) -> None:
    """The bulk item collection still says ``1``; the offer the same run fetched knows better."""
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 1)]
    # Exactly what a sold-out test sale left behind: PUBLISHED at 0, OUT_OF_STOCK, one sold.
    fake.all_offers = [
        _offer("SKU-0001", available_quantity=0, listing_status="OUT_OF_STOCK", sold_quantity=1)
    ]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.SOLD
    assert product.sold_at is not None
    # Sold out means no units are left to advertise, whatever the stale count said.
    assert product.quantity == 0
    assert outcome.products_updated == 1
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.SOLD
    assert listing.quantity == 0
    assert listing.quantity_sold == 1


def test_a_second_catalogue_sync_keeps_a_sold_out_row_sold_with_a_stale_item_count(
    db_session, fake, sync_client
) -> None:
    """Run twice: the second catalogue sync must not undo the sale the first one recorded."""
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 1)]
    fake.all_offers = [
        _offer("SKU-0001", available_quantity=0, listing_status="OUT_OF_STOCK", sold_quantity=1)
    ]

    inventory_sync.sync_inventory(db_session, client, settings=settings)
    assert product.status is ProductStatus.SOLD

    second = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert second.changes_recorded == 0
    assert second.conflicts == 0
    assert product.status is ProductStatus.SOLD
    assert product.quantity == 0
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.SOLD
    assert listing.quantity == 0
    assert listing.quantity_sold == 1


def test_sync_never_republishes_a_sold_row_from_a_stale_item_count(
    db_session, fake, sync_client
) -> None:
    """An offer that says nothing about stock leaves a SOLD row exactly where it is."""
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        quantity=0,
        status=ProductStatus.SOLD,
        offer_status=OfferStatus.SOLD,
    )
    # The bulk collection claims a unit back, but it also carries no availableQuantity and no
    # listing status: nothing here proves the listing is sellable again.
    fake.inventory_items = [_item("SKU-0001", 1)]
    fake.all_offers = [_offer("SKU-0001", sold_quantity=1)]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.SOLD
    assert product.quantity == 0
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.SOLD
    assert listing.quantity == 0


def test_sync_republishes_a_sold_row_when_the_offer_reports_stock_back(
    db_session, fake, sync_client
) -> None:
    """The one thing that may publish a SOLD row again is the offer carrying stock."""
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        quantity=0,
        status=ProductStatus.SOLD,
        offer_status=OfferStatus.SOLD,
    )
    # The seller restocked on eBay: the offer itself now advertises two units.
    fake.inventory_items = [_item("SKU-0001", 2)]
    fake.all_offers = [
        _offer("SKU-0001", available_quantity=2, listing_status="ACTIVE", sold_quantity=1)
    ]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.PUBLISHED
    assert product.quantity == 2
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.PUBLISHED
    assert listing.quantity == 2
    assert listing.quantity_sold == 1


@pytest.mark.parametrize(
    ("item_quantity", "offer_quantity", "expected"),
    [
        (1, 0, 0),  # A stale bulk count can never inflate stock above the offer's own count.
        (3, 5, 3),  # Neither side can raise the other: the smaller of the two wins.
        (5, None, 5),  # Only the item block answered.
        (None, 4, 4),  # Only the offer answered.
        (None, None, None),  # eBay told us nothing, so nothing is written.
    ],
)
def test_ebay_quantity_reconciles_the_item_block_with_the_offer(
    item_quantity: int | None, offer_quantity: int | None, expected: int | None
) -> None:
    assert (
        inventory_sync._ebay_quantity(
            _item("SKU-0001", item_quantity), _offer("SKU-0001", available_quantity=offer_quantity)
        )
        == expected
    )


def test_sync_reads_the_quantity_from_the_offer_when_the_item_omits_it(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", None)]
    fake.all_offers = [_offer("SKU-0001", available_quantity=4)]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    # The offer's own count is the fallback, so stock still reconciles with 0 extra calls.
    assert product.quantity == 4
    assert _listing_row(db_session, product).quantity == 4
    assert product.status is ProductStatus.PUBLISHED


def test_sync_never_marks_an_out_of_stock_listing_with_no_sales_as_sold(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", None)]
    # Out of stock with nothing sold is an ended stock position, not a sale: it must not be SOLD.
    fake.all_offers = [
        _offer("SKU-0001", available_quantity=0, listing_status="OUT_OF_STOCK", sold_quantity=0)
    ]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.PUBLISHED
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.PUBLISHED
    assert listing.quantity == 0
    assert listing.quantity_sold == 0


def test_sync_trusts_the_listing_sold_count_when_the_orders_window_missed_the_sale(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=5)
    fake.inventory_items = [_item("SKU-0001", 4)]
    # No orders in the lookback window: the sale is older than EBAY_SALES_LOOKBACK_DAYS.
    fake.all_offers = [_offer("SKU-0001", available_quantity=4, sold_quantity=3)]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    listing = _listing_row(db_session, product)
    assert listing.quantity_sold == 3
    assert listing.sold_at is not None
    assert outcome.sold_skus == 0
    # Stock is still there, so the listing is not SOLD — only the sold count was recovered.
    assert product.status is ProductStatus.PUBLISHED


def _fulfilled_order(
    order_id: str,
    sku: str = "SKU-0001",
    *,
    shipments: list[dict[str, Any]] | None = None,
    ship_to: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """One ``GET /order`` entry eBay reports ``FULFILLED`` (the label is bought).

    ``ship_to`` is the whole ``shippingStep.shipTo`` — build it with
    :func:`ebay_factory.ship_to_contact` so the postcode sits on ``contactAddress`` the way eBay
    really sends it.
    """
    order: dict[str, Any] = {
        "orderId": order_id,
        "orderFulfillmentStatus": "FULFILLED",
        "lineItems": [
            {
                "lineItemId": "LI-1",
                "sku": sku,
                "quantity": 1,
                "lineItemFulfillmentStatus": "FULFILLED",
            }
        ],
    }
    if shipments is not None:
        order["shipments"] = shipments
    if ship_to is not None:
        order["fulfillmentStartInstructions"] = [
            {
                "fulfillmentInstructionsType": "SHIP_TO",
                "shippingStep": {"shipTo": ship_to},
            }
        ]
    return order


def _inline_shipment(tracking: str = "RM123456789GB") -> dict[str, Any]:
    """The ``shipments[]`` entry eBay sends inline when the payload carries one."""
    return {
        "shippingCarrierCode": "RoyalMail",
        "shipmentTrackingNumber": tracking,
        "shippedDate": "2026-12-02T10:00:00.000Z",
        "shipmentLineItem": [{"lineItemId": "LI-1"}],
    }


def test_sync_records_a_label_without_dispatching_the_parcel(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 0)]
    fake.all_offers = [_offer("SKU-0001")]
    fake.orders = [
        _fulfilled_order(
            "O-SENT",
            shipments=[_inline_shipment()],
            ship_to=ship_to_contact("A Buyer", "SW1A 1AA"),
        )
    ]

    # The pick row, the label stamp and the buyer all come from the same feed: 0 extra calls.
    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.dispatch_units == 1
    assert outcome.label_calls == 0
    assert fake.shipping_fulfillment_requests == []
    unit = db_session.scalar(select(DispatchUnit))
    assert unit is not None
    # A bought label is not a dispatch: the parcel is still on the queue.
    assert unit.stage == "OPEN"
    assert unit.label_purchased_at is not None
    assert (unit.picked_at, unit.packed_at, unit.dispatched_at) == (None, None, None)
    assert (unit.carrier_name, unit.tracking_code) == ("RoyalMail", "RM123456789GB")
    assert (unit.buyer_name, unit.buyer_postcode) == ("A Buyer", "SW1A 1AA")


def test_sync_follows_up_a_silent_fulfilled_order_once(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 0)]
    fake.all_offers = [_offer("SKU-0001")]
    fake.orders = [_fulfilled_order("O-SILENT")]
    fake.shipping_fulfillments["O-SILENT"] = [_inline_shipment("RM-FOLLOW-UP")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    # Exactly one capped follow-up call, spent on the one order that named no shipment.
    assert outcome.label_calls == 1
    assert fake.shipping_fulfillment_requests == ["O-SILENT"]
    unit = db_session.scalar(select(DispatchUnit))
    assert unit is not None
    assert (unit.carrier_name, unit.tracking_code) == ("RoyalMail", "RM-FOLLOW-UP")
    assert unit.label_purchased_at is not None
    assert unit.stage == "OPEN"


def test_a_second_sync_does_not_re_fetch_an_order_it_already_tracked(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 0)]
    fake.all_offers = [_offer("SKU-0001")]
    fake.orders = [_fulfilled_order("O-SILENT")]
    fake.shipping_fulfillments["O-SILENT"] = [_inline_shipment("RM-FOLLOW-UP")]

    inventory_sync.sync_inventory(db_session, client, settings=settings)
    again = inventory_sync.sync_inventory(db_session, client, settings=settings)

    # The tracking number is already stored, so the second pass spends nothing on it.
    assert fake.shipping_fulfillment_requests == ["O-SILENT"]
    assert again.label_calls == 0


def test_the_label_follow_ups_are_capped(db_session, fake, sync_client) -> None:
    _settings, client = sync_client
    capped = make_settings(ebay_label_detail_max_calls=1)
    _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 0)]
    fake.all_offers = [_offer("SKU-0001")]
    fake.orders = [
        _fulfilled_order("O-1", "SKU-0001"),
        _fulfilled_order("O-2", "SKU-0001"),
    ]
    for order_id in ("O-1", "O-2"):
        fake.shipping_fulfillments[order_id] = [_inline_shipment(f"RM-{order_id}")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=capped)

    # Two silent fulfilled orders, one allowed call: the cap holds.
    assert outcome.label_calls == 1
    assert fake.shipping_fulfillment_requests == ["O-1"]


def test_the_label_follow_ups_can_be_switched_off(db_session, sync_client) -> None:
    _settings, _client = sync_client
    off = make_settings(ebay_label_detail_enabled=False)
    _seed(db_session, sku="SKU-0001", quantity=1)
    fresh = FakeEbay()
    fresh.inventory_items = [_item("SKU-0001", 0)]
    fresh.all_offers = [_offer("SKU-0001")]
    fresh.orders = [_fulfilled_order("O-3", "SKU-0001")]
    fresh.shipping_fulfillments["O-3"] = [_inline_shipment("RM-O-3")]

    outcome = inventory_sync.sync_inventory(
        db_session, make_client(fresh, off), settings=off
    )

    assert outcome.label_calls == 0
    assert fresh.shipping_fulfillment_requests == []
    # The inline payload is still read, so the row exists — just without tracking.
    unit = db_session.scalar(select(DispatchUnit))
    assert unit is not None
    assert unit.label_purchased_at is not None
    assert unit.tracking_code is None


def test_a_refused_label_lookup_degrades_the_run_instead_of_failing_it(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 0)]
    fake.all_offers = [_offer("SKU-0001")]
    fake.orders = [_fulfilled_order("O-1")]
    fake.shipping_fulfillment_failure_status = 500

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    # The order still became a pick row with its label stamp; only the tracking is missing.
    assert outcome.dispatch_units == 1
    unit = db_session.scalar(select(DispatchUnit))
    assert unit is not None
    assert unit.label_purchased_at is not None
    assert unit.tracking_code is None


def test_plan_prices_the_label_follow_ups_against_the_open_untracked_rows(
    db_session, sync_client
) -> None:
    settings, _client = sync_client
    _seed(db_session, sku="SKU-0001", quantity=1)
    _seed(db_session, sku="SKU-0002", sequence=2, quantity=1)
    product = db_session.scalar(select(Product).where(Product.sku_code == "SKU-0001"))
    assert product is not None
    # One open eBay parcel with no tracking: the only row the follow-up could be spent on.
    db_session.add(
        DispatchUnit(
            product_id=product.id,
            sku_code="SKU-0001",
            channel="EBAY",
            ebay_order_id="O-1",
            marketplace_id=MARKETPLACE,
            quantity=1,
        )
    )
    db_session.flush()

    plan = inventory_sync.plan_sync(db_session, settings=settings)

    assert plan.label_calls == 1
    assert plan.ebay_calls == plan.inventory_calls + plan.offer_lookups + plan.orders_calls + 1
    # Switched off (or capped at zero) the estimate drops the pass entirely.
    assert inventory_sync.plan_sync(
        db_session, settings=make_settings(ebay_label_detail_enabled=False)
    ).label_calls == 0
    assert inventory_sync.plan_sync(
        db_session, settings=make_settings(ebay_label_detail_max_calls=0)
    ).label_calls == 0


def test_sync_marks_an_ended_offer_as_ended(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)
    fake.inventory_items = [_item("SKU-0001", 0)]
    fake.all_offers = [_offer("SKU-0001", status="ENDED")]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.ENDED
    assert product.ended_at is not None
    assert _listing_row(db_session, product).offer_status is OfferStatus.ENDED


def test_sync_keeps_the_stored_quantity_when_ebay_omits_it(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=5)
    fake.inventory_items = [_item("SKU-0001", None)]
    fake.all_offers = [_offer("SKU-0001", price="31.00")]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    # An omitted quantity means "unknown", never zero — and the price did update.
    assert product.quantity == 5
    assert _listing_row(db_session, product).quantity == 5
    assert product.price_cents == 3_100


def test_sync_counts_only_real_sales(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=3)
    fake.inventory_items = [_item("SKU-0001", 2)]
    fake.all_offers = [_offer("SKU-0001")]
    fake.orders = [
        {"orderId": "O-1", "lineItems": [{"sku": "SKU-0001", "quantity": 2}]},
        # Refunded orders never sold, so they must not inflate quantity_sold.
        {
            "orderId": "O-2",
            "orderPaymentStatus": "FULLY_REFUNDED",
            "lineItems": [{"sku": "SKU-0001", "quantity": 1}],
        },
        {"orderId": "O-3", "lineItems": [{"sku": "", "quantity": 1}]},
    ]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert _listing_row(db_session, product).quantity_sold == 2
    assert product.status is ProductStatus.PUBLISHED


def test_sync_reports_a_product_ebay_no_longer_knows(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", quantity=1)

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.errors == (f"SKU-0001: {inventory_sync.NO_EBAY_RECORD_ERROR}",)
    listing = _listing_row(db_session, product)
    assert listing.last_sync_error == inventory_sync.NO_EBAY_RECORD_ERROR
    assert listing.last_synced_at is not None
    # Nothing was guessed: the stored numbers survive an empty eBay answer.
    assert product.quantity == 1

