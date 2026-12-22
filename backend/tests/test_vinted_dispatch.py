"""Service tests for :mod:`app.services.vinted.dispatch` — the Vinted pick rows (Phase 2B).

Zero Dotb calls, proven by construction: nothing in this module can reach a provider, and these
tests only seed rows in the local session. The rules under test:

* **The eligibility rule is an exclude-list.** ``IN_TRANSIT`` and not already ``shipped``: a
  ``packed``, unknown or missing status stays pickable, so a new Dotb status never hides work.
* **One item row is one unit.** Two lines of the same SKU on one order are two units of one
  pick row.
* **A linked product with a blank SKU still becomes a row** (the product's own code wins), while
  an item with no catalogue link becomes an :class:`UnlinkedLine` rather than a pick.
* **Picked rows are never reopened**, and stock (``products.quantity``) is never touched.
"""

from __future__ import annotations

from datetime import datetime

from app.db.base import session_scope
from app.db.enums import ProductStatus, SkuStatus, VintedOrderLifecycle
from app.models.dispatch import DispatchUnit
from app.models.product import Product
from app.models.sku import Sku
from app.models.vinted import VintedOrder, VintedOrderItem
from app.services.vinted import dispatch as vinted_dispatch
from sqlalchemy import select

ORDERED_AT = datetime(2026, 12, 10, 9, 30)


def _product(sku_code: str = "SKU-0001", *, quantity: int = 4) -> int:
    with session_scope() as db:
        sku = Sku(code=sku_code, prefix="SKU", sequence_number=1, status=SkuStatus.ASSIGNED)
        db.add(sku)
        db.flush()
        product = Product(
            sku_id=sku.id,
            sku_code=sku_code,
            status=ProductStatus.PUBLISHED,
            title="Vintage denim jacket",
            description="A seeded product for the Vinted dispatch tests.",
            category_id="15687",
            price_cents=3_500,
            quantity=quantity,
        )
        db.add(product)
        db.flush()
        return int(product.id)


def _order(
    order_ref: str,
    *,
    status: str | None = "packed",
    lifecycle: VintedOrderLifecycle = VintedOrderLifecycle.IN_TRANSIT,
    items: list[dict[str, object]] | None = None,
) -> int:
    """One mirrored Vinted order with its item rows; returns its id."""
    with session_scope() as db:
        order = VintedOrder(
            dotb_order_id=order_ref,
            account_login="seller-fr",
            buyer_name="Camille Martin",
            title="Vintage denim jacket",
            normalized_status=status,
            lifecycle_state=lifecycle,
            order_date=ORDERED_AT,
            shipping_deadline_date=datetime(2026, 12, 15, 9, 30),
            carrier_name="Mondial Relay",
            tracking_code="MR123456",
        )
        db.add(order)
        db.flush()
        for index, item in enumerate(items or [{"sku": "SKU-0001"}]):
            db.add(_item(order.id, index, item))
        db.flush()
        return int(order.id)


def _item(order_id: int, index: int, item: dict[str, object]) -> VintedOrderItem:
    return VintedOrderItem(
        order_id=order_id,
        dotb_order_item_id=f"order-{order_id}-item-{index}",
        sku=item.get("sku"),  # type: ignore[arg-type]
        product_id=item.get("product_id"),  # type: ignore[arg-type]
        title=item.get("title"),  # type: ignore[arg-type]
        thumbnail_url=item.get("thumbnail_url"),  # type: ignore[arg-type]
    )


def _units() -> list[DispatchUnit]:
    with session_scope() as db:
        return list(db.scalars(select(DispatchUnit).order_by(DispatchUnit.id)))


def _stock(product_id: int) -> int:
    with session_scope() as db:
        product = db.get(Product, product_id)
        assert product is not None
        return int(product.quantity)


def test_the_eligibility_rule_is_an_exclude_list() -> None:
    in_transit = VintedOrderLifecycle.IN_TRANSIT
    for status in ("packed", "PACKED", None, "something-new"):
        order = VintedOrder(
            dotb_order_id="x", normalized_status=status, lifecycle_state=in_transit
        )
        assert vinted_dispatch.is_pickable(order) is True, status

    for status in ("shipped", "Shipped", " shipped "):
        order = VintedOrder(
            dotb_order_id="x", normalized_status=status, lifecycle_state=in_transit
        )
        assert vinted_dispatch.is_pickable(order) is False, status

    # Any other lifecycle state is not a parcel waiting on the shelf.
    for lifecycle in (
        VintedOrderLifecycle.DELIVERED_HOLD,
        VintedOrderLifecycle.CLEARED_AVAILABLE,
        VintedOrderLifecycle.CANCELLED,
        VintedOrderLifecycle.RETURNED_REFUNDED,
    ):
        order = VintedOrder(
            dotb_order_id="x", normalized_status="packed", lifecycle_state=lifecycle
        )
        assert vinted_dispatch.is_pickable(order) is False, lifecycle


def test_two_items_of_one_sku_become_one_row_of_two_units() -> None:
    product_id = _product("SKU-0001", quantity=4)
    _order("V-1", items=[{"sku": "SKU-0001"}, {"sku": "SKU-0001"}])
    _order("V-SHIPPED", status="shipped")

    with session_scope() as db:
        outcome = vinted_dispatch.record_vinted_units(db)

    assert outcome.written == 1
    assert outcome.unlinked_count == 0
    units = _units()
    assert len(units) == 1
    unit = units[0]
    assert (unit.channel, unit.marketplace_id, unit.ebay_order_id) == ("VINTED", "VINTED", "V-1")
    assert unit.quantity == 2
    assert unit.product_id == product_id
    # The product's stock is read, never written by a derivation.
    assert _stock(product_id) == 4

    # Re-deriving what is already there writes nothing.
    with session_scope() as db:
        again = vinted_dispatch.record_vinted_units(db)
    assert again.written == 0


def test_a_linked_product_with_a_blank_sku_falls_back_to_the_product_code() -> None:
    product_id = _product("SKU-0001")
    _order("V-1", items=[{"sku": None, "product_id": product_id}])

    with session_scope() as db:
        outcome = vinted_dispatch.record_vinted_units(db)

    assert (outcome.written, outcome.unlinked_count) == (1, 0)
    assert _units()[0].sku_code == "SKU-0001"


def test_an_item_with_no_catalogue_link_is_an_unlinked_line_not_a_pick() -> None:
    _product("SKU-0001")
    _order(
        "V-1",
        items=[
            {
                "sku": "NOPE-0001",
                "title": "Unlisted table lamp",
                "thumbnail_url": "https://x/y.jpg",
            }
        ],
    )

    with session_scope() as db:
        outcome = vinted_dispatch.record_vinted_units(db)
        view = vinted_dispatch.unlinked_lines(db)

    assert (outcome.written, outcome.unlinked_count) == (0, 1)
    assert _units() == []
    assert view.count == 1
    line = view.items[0]
    assert (line.order_ref, line.sku_code) == ("V-1", "NOPE-0001")
    assert line.title == "Unlisted table lamp"
    assert line.buyer_name == "Camille Martin"
    assert line.carrier_name == "Mondial Relay"
    assert line.shipping_deadline_date == datetime(2026, 12, 15, 9, 30)
    assert line.thumbnail_url == "https://x/y.jpg"


def test_a_picked_row_is_never_reopened_or_requantified() -> None:
    _product("SKU-0001")
    order_id = _order("V-1", items=[{"sku": "SKU-0001"}])
    with session_scope() as db:
        vinted_dispatch.record_vinted_units(db)
    with session_scope() as db:
        unit = db.scalars(select(DispatchUnit)).one()
        unit.picked_at = ORDERED_AT
        db.flush()
    # A second line of the same SKU arrives on the next mirror pass.
    with session_scope() as db:
        db.add(_item(order_id, 1, {"sku": "SKU-0001"}))
        db.flush()

    with session_scope() as db:
        outcome = vinted_dispatch.record_vinted_units(db)

    assert outcome.written == 0
    unit = _units()[0]
    assert unit.picked_at == ORDERED_AT
    assert unit.quantity == 1
