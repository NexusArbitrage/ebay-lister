"""Service tests for :mod:`app.services.dispatch_service` — the pick list behind a sale.

The rules these tests exist to protect:

* **One pick per bin walk.** eBay may split a SKU over two line items of one order, but the
  picker still walks to the bin once, so the row is keyed by ``(order, SKU)`` and the
  quantities are summed.
* **A sale we cannot act on is not an error.** Orders for untracked SKUs, a feed that omitted
  ``orderId`` and refunded lines are skipped here — the same lines the sales count ignores.
* **Picked is a stamp.** Marking twice keeps the first moment, and a later sync never puts a
  pulled unit back on the list.
* **Every stage is a stamp and the row stays on screen (migration 0023).** The default list is
  every parcel that has not been dispatched, so *Picked* → *Packed* → *Dispatched* each leave
  the row visible with its next action; the stamps always read ``picked_at <= packed_at <=
  dispatched_at``.
* **The eBay orders feed marks a label, not a dispatch (migration 0025).** A ``FULFILLED``
  order or line stamps ``label_purchased_at`` and carries the carrier, tracking number and buyer
  the same payload held — 0 extra calls. ``dispatched_at`` stays the operator's, and no undo
  (``unpick``/``unpack``/``undispatch``) clears a label.
* **"Dispatch all packed" moves only packed rows.** ``dispatch_packed`` stamps every ``PACKED``
  parcel, counts the rest and reports the parcels that went out without a label.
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


def _labelled_order(
    order_id: str,
    sku: str,
    *,
    carrier: str | None = "RoyalMail",
    tracking: str | None = "RM123456789GB",
    shipped_at: datetime | None = datetime(2026, 12, 2, 10, 0),
    order_status: str = "FULFILLED",
    buyer: str | None = None,
    postcode: str | None = None,
) -> dict:
    """One ``GET /order`` entry eBay reports ``FULFILLED``, with its ``shipments[]`` inline.

    ``FULFILLED`` means *the label is bought*: the payload carries the carrier, the tracking
    number, the ship date and (when ``buyer``/``postcode`` are given) the ``shipTo`` address.
    """
    order = _order(order_id, (sku, 1))
    order["orderFulfillmentStatus"] = order_status
    line = order["lineItems"][0]
    line["lineItemId"] = "LI-1"
    shipment: dict = {"shipmentLineItem": [{"lineItemId": "LI-1"}]}
    if carrier is not None:
        shipment["shippingCarrierCode"] = carrier
    if tracking is not None:
        shipment["shipmentTrackingNumber"] = tracking
    if shipped_at is not None:
        shipment["shippedDate"] = shipped_at.isoformat().replace("+00:00", "Z")
    order["shipments"] = [shipment]
    if buyer is not None or postcode is not None:
        ship_to: dict = {}
        if buyer is not None:
            ship_to["fullName"] = buyer
        if postcode is not None:
            ship_to["postalCode"] = postcode
        order["fulfillmentStartInstructions"] = [
            {
                "fulfillmentInstructionsType": "SHIP_TO",
                "shippingStep": {"shipTo": ship_to},
            }
        ]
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
def test_mark_picked_stamps_once_and_leaves_the_row_picked(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=2)
    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
    )
    unit = _units(db_session)[0]

    first = dispatch_service.mark_picked(db_session, unit.id)

    assert first.already_picked is False
    assert first.row.unit.picked_at is not None
    stamped_at = first.row.unit.picked_at
    # The row stays on screen at PICKED, so its next action (Packed) is one tap away…
    shown = dispatch_service.open_picks(db_session)
    assert [row.unit.stage for row in shown.rows] == ["PICKED"]
    # …while the to-do list and the "remaining" count are unpicked work only.
    assert dispatch_service.open_picks(db_session, stage="OPEN").total == 0
    assert shown.open_total == 0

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
    assert dispatch_service.open_picks(db_session, stage="OPEN").total == 0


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

    # The default reader is eBay-only, so a Vinted row never leaks into that default.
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


def test_the_default_list_is_everything_not_yet_dispatched(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=10)
    _vinted_unit(db_session, product, order_ref="V-OPEN")
    picked = _vinted_unit(db_session, product, order_ref="V-PICKED")
    packed = _vinted_unit(db_session, product, order_ref="V-PACKED")
    sent = _vinted_unit(db_session, product, order_ref="V-SENT")
    dispatch_service.mark_picked(db_session, picked.id, now=NOW)
    dispatch_service.mark_packed(db_session, packed.id, now=NOW)
    dispatch_service.mark_dispatched(db_session, sent.id, now=NOW)

    default = dispatch_service.open_picks(db_session, channels=DISPATCH_CHANNELS)
    # The least advanced stage leads, and the parcel that already left is off the work list.
    assert [row.order_ref for row in default.rows] == ["V-OPEN", "V-PICKED", "V-PACKED"]
    assert [row.unit.stage for row in default.rows] == ["OPEN", "PICKED", "PACKED"]
    assert default.picked_rows == 2
    # The work totals still describe the unpicked rows only, and open_total ignores the filter.
    assert (default.units, default.orders, default.open_total) == (1, 1, 1)

    def refs(stage: str) -> list[str]:
        return [
            row.order_ref
            for row in dispatch_service.open_picks(
                db_session, channels=DISPATCH_CHANNELS, stage=stage
            ).rows
        ]

    assert refs("OPEN") == ["V-OPEN"]
    assert refs("PICKED") == ["V-PICKED"]
    assert refs("PACKED") == ["V-PACKED"]
    assert refs("DISPATCHED") == ["V-SENT"]
    # ``ALL`` is the whole history, dispatched parcels included.
    assert set(refs("ALL")) == {"V-OPEN", "V-PICKED", "V-PACKED", "V-SENT"}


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


# --------------------------------------------------------------------------- #
# Stages (migration 0023) — Picked → Packed → Dispatched, and the feed doing it
# --------------------------------------------------------------------------- #
def test_pack_and_dispatch_stamps_are_idempotent(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=5)
    unit = _vinted_unit(db_session, product, order_ref="V-1")
    picked_at = datetime(2026, 12, 20, 9, 0)
    packed_at = datetime(2026, 12, 20, 10, 0)
    dispatched_at = datetime(2026, 12, 20, 11, 0)

    picked = dispatch_service.mark_picked(db_session, unit.id, now=picked_at)
    assert picked.row.unit.stage == "PICKED"
    packed = dispatch_service.mark_packed(db_session, unit.id, now=packed_at)
    sent = dispatch_service.mark_dispatched(db_session, unit.id, now=dispatched_at)

    assert (packed.stage, packed.already) == ("PACKED", False)
    assert (sent.stage, sent.already) == ("DISPATCHED", False)
    assert (unit.picked_at, unit.packed_at, unit.dispatched_at) == (
        picked_at,
        packed_at,
        dispatched_at,
    )
    # A second tap of either stage changes nothing — the first moment stands.
    assert dispatch_service.mark_packed(db_session, unit.id).already is True
    assert dispatch_service.mark_dispatched(db_session, unit.id).already is True
    assert unit.picked_at == picked_at
    # Stamping a stage never touches stock.
    assert product.quantity == 5


def test_packing_a_row_straight_from_the_list_backfills_the_pick(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=5)
    unit = _vinted_unit(db_session, product, order_ref="V-1")
    moment = datetime(2026, 12, 20, 10, 0)

    packed = dispatch_service.mark_packed(db_session, unit.id, now=moment)

    # Packing implies pulling, so the stamps read ``picked_at <= packed_at`` afterwards.
    assert packed.stage == "PACKED"
    assert (unit.picked_at, unit.packed_at) == (moment, moment)
    assert dispatch_service.open_count(db_session, channels=DISPATCH_CHANNELS) == 0


def test_the_undos_clear_only_what_they_name_and_are_idempotent(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=5)
    unit = _vinted_unit(db_session, product, order_ref="V-1")
    dispatch_service.mark_dispatched(db_session, unit.id)

    undone = dispatch_service.undispatch(db_session, unit.id)

    # Undoing the dispatch leaves the pack and pick stamps exactly as they were.
    assert (undone.stage, undone.already) == ("PACKED", False)
    assert unit.dispatched_at is None
    assert unit.packed_at is not None and unit.picked_at is not None
    assert dispatch_service.undispatch(db_session, unit.id).already is True

    unpacked = dispatch_service.unpack(db_session, unit.id)
    assert (unpacked.stage, unpacked.already) == ("PICKED", False)
    assert unpacked.row.unit.packed_at is None
    assert dispatch_service.unpack(db_session, unit.id).already is True

    # Unpicking the last stamp puts the row back on the to-do list.
    back = dispatch_service.unpick(db_session, unit.id)
    assert (back.already_open, back.row.unit.stage) == (False, "OPEN")


def test_unpick_also_clears_the_later_stamps_it_implied(db_session) -> None:
    product = _product(db_session, sku="SKU-0001", quantity=5)
    unit = _vinted_unit(db_session, product, order_ref="V-1")
    dispatch_service.mark_picked(db_session, unit.id)
    dispatch_service.mark_dispatched(db_session, unit.id)

    back = dispatch_service.unpick(db_session, unit.id)

    # A row back on the list cannot still claim to be packed or sent.
    assert back.already_open is False
    assert (unit.picked_at, unit.packed_at, unit.dispatched_at) == (None, None, None)
    assert dispatch_service.open_count(db_session, channels=DISPATCH_CHANNELS) == 1


def test_the_stage_routes_reject_an_unknown_unit(db_session) -> None:
    for action in (
        dispatch_service.mark_picked,
        dispatch_service.mark_packed,
        dispatch_service.unpack,
        dispatch_service.mark_dispatched,
        dispatch_service.undispatch,
        dispatch_service.unpick,
    ):
        with pytest.raises(NotFoundError):
            action(db_session, 424_242)


def test_a_fulfilled_order_is_label_ready_and_still_on_the_pick_list(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=4)

    written = dispatch_service.record_units(
        db_session, [_labelled_order("O-SENT", "SKU-0001")], marketplace_id=MARKETPLACE
    )

    assert written == 1
    unit = _units(db_session)[0]
    # Buying the postage is not the same as handing the parcel over: the label is stamped and
    # the parcel is still work.
    assert unit.stage == "OPEN"
    assert unit.label_purchased_at == datetime(2026, 12, 2, 10, 0)
    assert (unit.carrier_name, unit.tracking_code) == ("RoyalMail", "RM123456789GB")
    assert (unit.picked_at, unit.packed_at, unit.dispatched_at) == (None, None, None)
    assert dispatch_service.open_picks(db_session).total == 1
    assert dispatch_service.open_picks(db_session, stage="DISPATCHED").total == 0


def test_a_fulfilled_order_without_a_ship_date_uses_the_sync_moment(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=4)

    dispatch_service.record_units(
        db_session,
        [_labelled_order("O-SENT", "SKU-0001", shipped_at=None)],
        marketplace_id=MARKETPLACE,
    )

    unit = _units(db_session)[0]
    assert unit.stage == "OPEN"
    assert unit.label_purchased_at is not None
    assert (unit.picked_at, unit.packed_at, unit.dispatched_at) == (None, None, None)


def test_the_feed_never_overwrites_a_label_or_a_tap_the_row_already_has(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=4)
    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
    )
    unit = _units(db_session)[0]
    tapped = datetime(2026, 12, 5, 12, 0)
    dispatch_service.mark_dispatched(db_session, unit.id, now=tapped)

    # eBay's own ship date is earlier than the tap: the operator's dispatch stamp stands.
    dispatch_service.record_units(
        db_session,
        [_labelled_order("O-1", "SKU-0001", shipped_at=datetime(2026, 12, 2, 10, 0))],
        marketplace_id=MARKETPLACE,
    )

    assert unit.dispatched_at == tapped
    assert unit.picked_at is not None and unit.picked_at <= unit.dispatched_at
    # …but the label date, carrier and tracking number the row never had are filled in.
    assert unit.label_purchased_at == datetime(2026, 12, 2, 10, 0)
    assert (unit.carrier_name, unit.tracking_code) == ("RoyalMail", "RM123456789GB")

    # A second feed read keeps the first label date even when eBay re-sends a later one.
    dispatch_service.record_units(
        db_session,
        [_labelled_order("O-1", "SKU-0001", shipped_at=datetime(2026, 12, 4, 8, 0))],
        marketplace_id=MARKETPLACE,
    )
    assert unit.label_purchased_at == datetime(2026, 12, 2, 10, 0)


def test_a_partially_fulfilled_order_labels_only_the_line_ebay_shipped(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=5)
    _product(db_session, sku="SKU-0002", quantity=5, sequence=2)
    order = {
        "orderId": "O-PART",
        "creationDate": ORDERED_AT.isoformat().replace("+00:00", "Z"),
        "orderFulfillmentStatus": "PARTIALLY_FULFILLED",
        "lineItems": [
            {
                "lineItemId": "LI-A",
                "sku": "SKU-0001",
                "quantity": 1,
                "lineItemFulfillmentStatus": "FULFILLED",
            },
            {"lineItemId": "LI-B", "sku": "SKU-0002", "quantity": 1},
        ],
        "shipments": [
            {
                "shippingCarrierCode": "UPS",
                "shipmentTrackingNumber": "1Z999",
                "shipmentLineItem": [{"lineItemId": "LI-A"}],
            }
        ],
    }

    dispatch_service.record_units(db_session, [order], marketplace_id=MARKETPLACE)

    by_sku = {unit.sku_code: unit for unit in _units(db_session)}
    labelled = by_sku["SKU-0001"]
    waiting = by_sku["SKU-0002"]
    assert labelled.label_purchased_at is not None
    assert (labelled.carrier_name, labelled.tracking_code) == ("UPS", "1Z999")
    # The unshipped line is not labelled and does not inherit the other parcel's tracking number.
    assert waiting.label_purchased_at is None
    assert (waiting.carrier_name, waiting.tracking_code) == (None, None)
    assert waiting.stage == labelled.stage == "OPEN"


def test_unknown_fulfillment_values_are_ignored(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=5)
    order = _order("O-1", ("SKU-0001", 1))
    order["orderFulfillmentStatus"] = "SOMETHING_NEW"
    order["shipments"] = [{"shippingCarrierCode": "   ", "shipmentTrackingNumber": None}]

    dispatch_service.record_units(db_session, [order], marketplace_id=MARKETPLACE)

    unit = _units(db_session)[0]
    assert unit.stage == "OPEN"
    assert unit.label_purchased_at is None
    # A blank carrier or tracking number is not a value.
    assert (unit.carrier_name, unit.tracking_code) == (None, None)


def test_buyer_details_are_stored_and_refreshed_but_never_blanked(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=5)

    dispatch_service.record_units(
        db_session,
        [_labelled_order("O-1", "SKU-0001", buyer="A Buyer", postcode="SW1A 1AA")],
        marketplace_id=MARKETPLACE,
    )
    unit = _units(db_session)[0]
    assert (unit.buyer_name, unit.buyer_postcode) == ("A Buyer", "SW1A 1AA")

    # A corrected recipient replaces the old one…
    dispatch_service.record_units(
        db_session,
        [_labelled_order("O-1", "SKU-0001", buyer="A Buyer-Jones", postcode="E1 6AN")],
        marketplace_id=MARKETPLACE,
    )
    assert (unit.buyer_name, unit.buyer_postcode) == ("A Buyer-Jones", "E1 6AN")

    # …while a feed that omits the buyer never wipes what is stored.
    dispatch_service.record_units(
        db_session, [_order("O-1", ("SKU-0001", 1))], marketplace_id=MARKETPLACE
    )
    assert (unit.buyer_name, unit.buyer_postcode) == ("A Buyer-Jones", "E1 6AN")


def test_an_undo_leaves_the_label_stamp_alone(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=5)
    dispatch_service.record_units(
        db_session, [_labelled_order("O-1", "SKU-0001")], marketplace_id=MARKETPLACE
    )
    unit = _units(db_session)[0]
    labelled_at = unit.label_purchased_at
    assert labelled_at is not None

    dispatch_service.mark_picked(db_session, unit.id)
    dispatch_service.mark_packed(db_session, unit.id)
    dispatch_service.mark_dispatched(db_session, unit.id)
    dispatch_service.undispatch(db_session, unit.id)
    dispatch_service.unpack(db_session, unit.id)
    dispatch_service.unpick(db_session, unit.id)

    # The label is a marketplace fact, not an operator stamp: every undo leaves it standing.
    assert (unit.picked_at, unit.packed_at, unit.dispatched_at) == (None, None, None)
    assert unit.label_purchased_at == labelled_at


def test_label_details_fill_in_only_when_the_feed_named_no_shipment(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=5)
    order = _order("O-1", ("SKU-0001", 1))
    order["orderFulfillmentStatus"] = "FULFILLED"
    order["lineItems"][0]["lineItemId"] = "LI-1"
    detail = {
        "shipmentTrackingNumber": "RM-FOLLOW-UP",
        "shippingCarrierCode": "RoyalMail",
        "shippedDate": "2026-12-02T10:00:00.000Z",
        "shipmentLineItem": [{"lineItemId": "LI-1"}],
    }

    dispatch_service.record_units(
        db_session, [order], marketplace_id=MARKETPLACE, label_details={"O-1": [detail]}
    )

    unit = _units(db_session)[0]
    assert unit.stage == "OPEN"
    assert (unit.carrier_name, unit.tracking_code) == ("RoyalMail", "RM-FOLLOW-UP")
    assert unit.label_purchased_at == datetime(2026, 12, 2, 10, 0)


def test_the_inline_shipment_wins_over_a_fetched_label_detail(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=5)

    dispatch_service.record_units(
        db_session,
        [_labelled_order("O-1", "SKU-0001", tracking="INLINE-1")],
        marketplace_id=MARKETPLACE,
        label_details={"O-1": [{"shipmentTrackingNumber": "FETCHED-1"}]},
    )

    assert _units(db_session)[0].tracking_code == "INLINE-1"


# --------------------------------------------------------------------------- #
# "Dispatch all packed"
# --------------------------------------------------------------------------- #
def test_dispatch_packed_moves_only_the_packed_rows(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=9)
    for order_id in ("O-OPEN", "O-PICKED", "O-PACKED", "O-SENT"):
        dispatch_service.record_units(
            db_session, [_order(order_id, ("SKU-0001", 1))], marketplace_id=MARKETPLACE
        )
        unit = _units(db_session)[-1]
        if order_id in ("O-PICKED", "O-PACKED", "O-SENT"):
            dispatch_service.mark_picked(db_session, unit.id)
        if order_id in ("O-PACKED", "O-SENT"):
            dispatch_service.mark_packed(db_session, unit.id)
        if order_id == "O-SENT":
            dispatch_service.mark_dispatched(db_session, unit.id)

    outcome = dispatch_service.dispatch_packed(
        db_session, channels=DISPATCH_CHANNELS, now=datetime(2026, 12, 20, 9, 0)
    )

    by_order = {unit.ebay_order_id: unit for unit in _units(db_session)}
    assert outcome.dispatched == 1
    assert outcome.already == 1
    assert outcome.skipped == 2
    # No label on any row: the bulk tap says so instead of blocking.
    assert outcome.without_label == 1
    # ``remaining`` is the unpicked work left: only the never-touched row.
    assert outcome.remaining == 1
    assert by_order["O-PACKED"].stage == "DISPATCHED"
    assert by_order["O-OPEN"].stage == "OPEN"
    assert by_order["O-PICKED"].stage == "PICKED"


def test_dispatch_packed_is_idempotent_and_knows_a_labelled_parcel(db_session) -> None:
    _product(db_session, sku="SKU-0001", quantity=4)
    dispatch_service.record_units(
        db_session, [_labelled_order("O-1", "SKU-0001")], marketplace_id=MARKETPLACE
    )
    unit = _units(db_session)[0]
    dispatch_service.mark_packed(db_session, unit.id)
    assert dispatch_service.packed_count(db_session, channels=DISPATCH_CHANNELS) == 1

    first = dispatch_service.dispatch_packed(db_session, channels=DISPATCH_CHANNELS)
    second = dispatch_service.dispatch_packed(db_session, channels=DISPATCH_CHANNELS)

    assert (first.dispatched, first.already, first.without_label) == (1, 0, 0)
    # A double tap costs nothing and says so.
    assert (second.dispatched, second.already, second.skipped) == (0, 1, 0)
    assert dispatch_service.packed_count(db_session, channels=DISPATCH_CHANNELS) == 0


