"""Service tests for :mod:`app.services.dispatch_service` — the pick list behind a sale.

The rules these tests exist to protect:

* **One pick per bin walk.** eBay may split a SKU over two line items of one order, but the
  picker still walks to the bin once, so the row is keyed by ``(order, SKU)`` and the
  quantities are summed.
* **A sale we cannot act on is not an error.** Orders for untracked SKUs, a feed that omitted
  ``orderId`` and refunded lines are skipped here — the same lines the sales count ignores.
* **Picked is a stamp.** Marking twice keeps the first moment, and a later sync never puts a
  pulled unit back on the list.
* **``available`` is read, not stored.** It follows the product's current quantity, so a short
  pick is visible before the operator walks to the shelf.

Rows are seeded straight into the session: a service test starts from data, not from a publish run.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from app.core.exceptions import NotFoundError
from app.db.enums import ProductStatus, SkuStatus
from app.models.dispatch import DISPATCH_CHANNELS, DispatchUnit
from app.models.product import Product
from app.models.sku import Sku
from app.services import dispatch_service
from sqlalchemy import select
from sqlalchemy.orm import Session

MARKETPLACE = "EBAY_US"
ORDERED_AT = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)


def _product(
    db: Session,
    *,
    sku: str,
    quantity: int = 1,
    sequence: int = 1,
    storage_bin: str | None = None,
) -> Product:
    """One catalogue product — what the pick list joins each row against."""
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=ProductStatus.PUBLISHED,
        title=f"Item {sku}",
        description="A described item for the dispatch tests.",
        category_id="15687",
        price_cents=2_450,
        quantity=quantity,
        storage_bin=storage_bin,
    )
    db.add(product)
    db.flush()
    return product


def _order(order_id: str, *lines: tuple[str, int], created: datetime | None = ORDERED_AT) -> dict:
    """One ``GET /order`` entry; ``lines`` are ``(sku, quantity)`` pairs."""
    order: dict = {
        "orderId": order_id,
        "lineItems": [{"sku": sku, "quantity": quantity} for sku, quantity in lines],
    }
    if created is not None:
        order["creationDate"] = created.isoformat().replace("+00:00", "Z")
    return order


def _units(db: Session) -> list[DispatchUnit]:
    return list(db.scalars(select(DispatchUnit).order_by(DispatchUnit.id)))


# --------------------------------------------------------------------------- #
# Feed → work
# --------------------------------------------------------------------------- #
def test_duplicate_line_items_of_one_sku_become_a_single_pick(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", storage_bin="A-12")

    written = dispatch_service.record_units(
        db_session,
        [_order("O-1", ("SKU-0001", 2), ("SKU-0001", 1))],
        marketplace_id=MARKETPLACE,
    )

    assert written == 1
    units = _units(db_session)
    assert len(units) == 1
    unit = units[0]
    assert (unit.ebay_order_id, unit.sku_code) == ("O-1", "SKU-0001")
    # The picker walks to the bin once, so the two line items are summed.
    assert unit.quantity == 3
    assert unit.product_id == product.id
    assert unit.marketplace_id == MARKETPLACE
    assert unit.picked_at is None
    assert unit.ordered_at is not None


def test_orders_nothing_can_be_picked_for_are_skipped(db_session) -> None:
    _product(db_session, sku="SKU-0001")

    written = dispatch_service.record_units(
        db_session,
        [
            # A refunded order never became a parcel.
            {
                "orderId": "O-1",
                "orderPaymentStatus": "FULLY_REFUNDED",
                "lineItems": [{"sku": "SKU-0001", "quantity": 1}],
            },
            # A SKU outside the catalogue has no shelf position to send anyone to.
            _order("O-2", ("SKU-9999", 1)),
            # No order id: the line cannot name a parcel.
            {"lineItems": [{"sku": "SKU-0001", "quantity": 1}]},
            # Blank SKU: nothing to pull.
            _order("O-4", ("", 1)),
        ],
        marketplace_id=MARKETPLACE,
    )

    assert written == 0
    assert _units(db_session) == []


def test_a_second_sync_refreshes_an_unpicked_row(db_session) -> None:
    _product(db_session, sku="SKU-0001")

    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
    )
    later = ORDERED_AT + timedelta(minutes=5)
    changed = dispatch_service.record_units(
        db_session,
        [_order("O-1", ("SKU-0001", 2), created=later)],
        marketplace_id=MARKETPLACE,
    )

    assert changed == 1
    units = _units(db_session)
    assert len(units) == 1
    assert units[0].quantity == 2
    assert units[0].ordered_at is not None
    assert units[0].ordered_at.replace(tzinfo=UTC) == later

    # Re-reading the same feed is not a change, so nothing is reported as written.
    unchanged = dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 2), created=later)], marketplace_id=MARKETPLACE
    )
    assert unchanged == 0


# --------------------------------------------------------------------------- #
# Work → the list
# --------------------------------------------------------------------------- #
def test_open_picks_reports_what_to_pull_and_what_is_left(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=1, storage_bin="A-12")
    _product(db_session, sku="SKU-0002", quantity=5, sequence=2, storage_bin="B-03")
    dispatch_service.record_units(
        db_session,
        [_order("O-1", ("SKU-0001", 2)), _order("O-2", ("SKU-0002", 1))],
        marketplace_id=MARKETPLACE,
    )

    picks = dispatch_service.open_picks(db_session)

    assert picks.total == 2
    assert picks.units == 3
    assert picks.orders == 2
    # SKU-0001 wants 2 and only 1 is on the shelf — the row worth fixing before packing.
    assert picks.short_rows == 1
    by_sku = {row.sku_code: row for row in picks.rows}
    assert by_sku["SKU-0001"].to_pick == 2
    assert by_sku["SKU-0001"].available == 1
    assert by_sku["SKU-0001"].short is True
    assert by_sku["SKU-0001"].storage_bin == "A-12"
    assert by_sku["SKU-0002"].available == 5
    assert by_sku["SKU-0002"].short is False
    assert by_sku["SKU-0002"].title == "Item SKU-0002"


def test_available_follows_the_current_quantity(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=1)
    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 2))], marketplace_id=MARKETPLACE
    )
    assert dispatch_service.open_picks(db_session).short_rows == 1

    # Restocking fixes the short pick without touching the pick row: `available` is a read.
    product.quantity = 6
    db_session.flush()

    picks = dispatch_service.open_picks(db_session)
    assert picks.rows[0].available == 6
    assert picks.short_rows == 0


def test_open_picks_puts_the_oldest_parcel_first(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=10)
    dispatch_service.record_units(
        db_session,
        [
            _order("O-NEW", ("SKU-0001", 1), created=ORDERED_AT + timedelta(days=2)),
            _order("O-OLD", ("SKU-0001", 1), created=ORDERED_AT),
            # A feed that omitted `creationDate` cannot age the row, so it sorts last.
            _order("O-NODATE", ("SKU-0001", 1), created=None),
        ],
        marketplace_id=MARKETPLACE,
    )

    picks = dispatch_service.open_picks(db_session)

    assert [row.unit.ebay_order_id for row in picks.rows] == ["O-OLD", "O-NEW", "O-NODATE"]


def test_open_picks_walks_in_natural_bin_order_with_unassigned_last(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=10, sequence=1, storage_bin="B-10")
    _product(db_session, sku="SKU-0002", quantity=10, sequence=2, storage_bin="B-2")
    _product(db_session, sku="SKU-0003", quantity=10, sequence=3, storage_bin="A-1")
    _product(db_session, sku="SKU-0004", quantity=10, sequence=4, storage_bin=None)
    _product(db_session, sku="SKU-0005", quantity=10, sequence=5, storage_bin="   ")
    dispatch_service.record_units(
        db_session,
        [
            _order("O-1", ("SKU-0001", 1)),
            _order("O-2", ("SKU-0002", 1)),
            _order("O-3", ("SKU-0003", 1)),
            _order("O-4", ("SKU-0004", 1)),
            _order("O-5", ("SKU-0005", 1)),
        ],
        marketplace_id=MARKETPLACE,
    )

    picks = dispatch_service.open_picks(db_session)

    assert [row.unit.sku_code for row in picks.rows] == [
        "SKU-0003",  # A-1
        "SKU-0002",  # B-2 (natural order: before B-10)
        "SKU-0001",  # B-10
        "SKU-0004",  # no bin
        "SKU-0005",  # whitespace-only reads as unassigned, so it also comes last
    ]
    assert picks.rows[4].storage_bin is None


def test_open_picks_keeps_the_oldest_parcel_first_within_a_bin(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=10, storage_bin="A-1")
    dispatch_service.record_units(
        db_session,
        [
            # "O-NEW" sorts before "O-OLD" by order id, so only the order date can put
            # the older parcel first.
            _order("O-NEW", ("SKU-0001", 1), created=ORDERED_AT + timedelta(days=1)),
            _order("O-OLD", ("SKU-0001", 1), created=ORDERED_AT),
        ],
        marketplace_id=MARKETPLACE,
    )

    picks = dispatch_service.open_picks(db_session)

    assert [row.unit.ebay_order_id for row in picks.rows] == ["O-OLD", "O-NEW"]


def test_open_picks_caps_the_number_of_rows(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=50)
    dispatch_service.record_units(
        db_session,
        [_order(f"O-{index}", ("SKU-0001", 1)) for index in range(5)],
        marketplace_id=MARKETPLACE,
    )

    picks = dispatch_service.open_picks(db_session, limit=3)

    # It is a to-do list, so the totals describe the rows it returned rather than a long archive.
    assert picks.total == 3
    assert dispatch_service.open_picks(db_session).total == 5


# --------------------------------------------------------------------------- #
# Picked is a stamp
# --------------------------------------------------------------------------- #
def test_mark_picked_stamps_once_and_clears_the_list(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=2)
    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
    )
    unit = _units(db_session)[0]

    first = dispatch_service.mark_picked(db_session, unit.id)

    assert first.already_picked is False
    assert first.row.unit.picked_at is not None
    stamped_at = first.row.unit.picked_at
    assert dispatch_service.open_picks(db_session).total == 0

    # Tapping "Picked" twice on a bad connection keeps the first moment.
    second = dispatch_service.mark_picked(db_session, unit.id)

    assert second.already_picked is True
    assert second.row.unit.picked_at == stamped_at


def test_a_later_sync_never_reopens_a_picked_row(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=2)
    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
    )
    unit = _units(db_session)[0]
    dispatch_service.mark_picked(db_session, unit.id)
    stamped_at = unit.picked_at

    written = dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 9))], marketplace_id=MARKETPLACE
    )

    assert written == 0
    assert unit.quantity == 1
    assert unit.picked_at == stamped_at
    assert dispatch_service.open_picks(db_session).total == 0


def test_mark_picked_rejects_an_unknown_unit(db_session) -> None:
    with pytest.raises(NotFoundError):
        dispatch_service.mark_picked(db_session, 424_242)


# --------------------------------------------------------------------------- #
# Phase 2B — channels, unpick, the recent-picked window and the cap
# --------------------------------------------------------------------------- #
NOW = datetime(2026, 12, 20, 12, 0)


def _vinted_unit(
    db: Session,
    product: Product,
    *,
    order_ref: str = "V-1",
    sku: str = "SKU-0001",
    quantity: int = 1,
    ordered_at: datetime | None = ORDERED_AT,
) -> DispatchUnit:
    """One Vinted pick row, written the way the Vinted derivation writes it."""
    unit = DispatchUnit(
        product_id=product.id,
        sku_code=sku,
        channel="VINTED",
        ebay_order_id=order_ref,
        marketplace_id="VINTED",
        quantity=quantity,
        ordered_at=ordered_at,
    )
    db.add(unit)
    db.flush()
    return unit


def test_the_same_order_and_sku_can_exist_on_both_channels(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=5)
    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
    )
    _vinted_unit(db_session, product, order_ref="O-1")

    # The legacy list is eBay-only, so a Vinted row never leaks into that contract.
    ebay_only = dispatch_service.open_picks(db_session)
    assert [row.channel for row in ebay_only.rows] == ["EBAY"]
    assert dispatch_service.open_count(db_session) == 1

    # The unified queue reads both channels, and the two rows are distinct picks.
    both = dispatch_service.open_picks(db_session, channels=DISPATCH_CHANNELS)
    assert both.total == 2
    assert both.by_channel == {"EBAY": 1, "VINTED": 1}
    assert {row.order_ref for row in both.rows} == {"O-1"}
    assert both.units == 2
    assert both.orders == 2  # one parcel per channel, same order id
    assert dispatch_service.open_count(db_session, channels=DISPATCH_CHANNELS) == 2


def test_a_channel_scoped_pick_does_not_see_the_other_channel(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=5)
    unit = _vinted_unit(db_session, product)

    # The legacy eBay route passes channel="EBAY": a Vinted id reads as "no such unit".
    with pytest.raises(NotFoundError):
        dispatch_service.mark_picked(db_session, unit.id, channel="EBAY")
    with pytest.raises(NotFoundError):
        dispatch_service.unpick(db_session, unit.id, channel="EBAY")

    # The unified queue leaves the channel open and stamps it.
    picked = dispatch_service.mark_picked(db_session, unit.id)
    assert picked.already_picked is False
    assert unit.picked_at is not None
    # Picking never touches stock.
    assert product.quantity == 5


def test_unpick_puts_a_picked_row_back_and_is_idempotent(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=2)
    unit = _vinted_unit(db_session, product, order_ref="V-1")
    dispatch_service.mark_picked(db_session, unit.id)
    assert dispatch_service.open_count(db_session, channels=DISPATCH_CHANNELS) == 0

    undone = dispatch_service.unpick(db_session, unit.id)

    assert undone.already_open is False
    assert undone.row.unit.picked_at is None
    assert dispatch_service.open_count(db_session, channels=DISPATCH_CHANNELS) == 1

    # Unpicking an open row is a no-op that says so.
    again = dispatch_service.unpick(db_session, unit.id)
    assert again.already_open is True
    assert again.row.unit.picked_at is None


def test_unpick_rejects_an_unknown_unit(db_session) -> None:
    with pytest.raises(NotFoundError):
        dispatch_service.unpick(db_session, 424_242)


def test_include_picked_keeps_only_the_last_week_and_sorts_them_last(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=10)
    _vinted_unit(db_session, product, order_ref="V-OPEN")
    recent = _vinted_unit(db_session, product, order_ref="V-RECENT")
    stale = _vinted_unit(db_session, product, order_ref="V-STALE")
    dispatch_service.mark_picked(db_session, recent.id, now=NOW - timedelta(days=1))
    dispatch_service.mark_picked(db_session, stale.id, now=NOW - timedelta(days=8))

    default = dispatch_service.open_picks(db_session, channels=DISPATCH_CHANNELS, now=NOW)
    assert [row.order_ref for row in default.rows] == ["V-OPEN"]
    assert default.picked_rows == 0
    assert default.open_total == 1

    with_picked = dispatch_service.open_picks(
        db_session, channels=DISPATCH_CHANNELS, include_picked=True, now=NOW
    )
    # The open row leads, the recent pick trails it, the stale pick has aged out.
    assert [row.order_ref for row in with_picked.rows] == ["V-OPEN", "V-RECENT"]
    assert with_picked.picked_rows == 1
    # The work totals describe open rows only, and open_total ignores the toggle.
    assert with_picked.units == 1
    assert with_picked.orders == 1
    assert with_picked.open_total == 1


def test_limit_caps_after_the_walk_and_reports_the_cap(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=50)
    dispatch_service.record_units(
        db_session,
        [_order(f"O-{index}", ("SKU-0001", 1)) for index in range(5)],
        marketplace_id=MARKETPLACE,
    )

    picks = dispatch_service.open_picks(db_session, limit=3)

    assert picks.total == 3
    assert picks.excluded == 2
    assert picks.truncated is True
    # The cap never hides how much work is actually waiting.
    assert picks.open_total == 5
    assert dispatch_service.open_picks(db_session).truncated is False


def test_record_units_writes_the_named_channel_without_touching_ebay_rows(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=5)

    assert (
        dispatch_service.record_units(
            db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
        )
        == 1
    )
    assert (
        dispatch_service.record_units(
            db_session,
            [_order("O-1", ("SKU-0001", 2))],
            marketplace_id="VINTED",
            channel="VINTED",
        )
        == 1
    )

    units = _units(db_session)
    assert [(unit.channel, unit.quantity, unit.marketplace_id) for unit in units] == [
        ("EBAY", 1, MARKETPLACE),
        ("VINTED", 2, "VINTED"),
    ]

    # Re-reading the Vinted feed refreshes its own row and leaves the eBay row alone.
    assert (
        dispatch_service.record_units(
            db_session,
            [_order("O-1", ("SKU-0001", 2))],
            marketplace_id="VINTED",
            channel="VINTED",
        )
        == 0
    )

