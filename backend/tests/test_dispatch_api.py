"""HTTP contract for ``/api/v1/dispatch`` (Phase 2B) — the unified eBay + Vinted pick list.

The three rules this file exists to protect:

* **0 outbound calls.** Every route under ``/dispatch`` is a local read or a local write. The
  fake Dotb records every request, and each test compares the count before and after the
  dispatch call; ``POST /vinted/sync`` remains the only route that spends one.
* **No money, ever.** The exact key set of every response model is asserted, a recursive walk
  refuses any key that names money, and a source guard refuses the modules that could import it
  (finances, xero, invoicing, payouts, ``XeroClientDep``).
* **The legacy contract is gone.** ``/inventory/dispatch`` was retired in the dispatch overhaul:
  every one of its URLs is a 404 and this queue is the only pick list. A bought label is not a
  dispatch either — ``label_ready`` says the postage exists, ``stage`` still says the parcel is
  on the shelf until somebody taps it.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from app.api.deps import settings_dependency, vinted_client_dependency
from app.db.base import session_scope
from app.db.enums import PhotoStatus, ProductStatus, SkuStatus
from app.models.dispatch import DispatchUnit
from app.models.photo import Photo
from app.models.product import Product
from app.models.sku import Sku
from sqlalchemy import select

from vinted_factory import (
    ORDER_ID,
    ORDER_ID_2,
    FakeDotb,
    make_vinted_client,
    make_vinted_settings,
    order_item_payload,
    order_payload,
)

DISPATCH = "/api/v1/dispatch"
INVENTORY = "/api/v1/inventory"
VINTED = "/api/v1/vinted"

BIN = "A-12"
UNLINKED_ORDER = "22222222-2222-2222-2222-555555555555"
SHIPPED_ITEM = "33333333-3333-3333-3333-555555555555"
UNLINKED_ITEM = "33333333-3333-3333-3333-666666666666"
UNLINKED_SKU = "NOPE-0001"
UNLINKED_THUMB = "https://cdn.example.test/lamp.jpg"

#: Every key a pick row is allowed to carry — the exact JSON contract, so a new field cannot
#: quietly bring a price with it.
ITEM_KEYS = {
    "unit_id",
    "channel",
    "product_id",
    "sku_code",
    "title",
    "storage_bin",
    "order_ref",
    "marketplace_id",
    "to_pick",
    "available",
    "ordered_at",
    "picked_at",
    "packed_at",
    "dispatched_at",
    "label_purchased_at",
    "stage",
    "thumbnail_url",
    "buyer_name",
    "buyer_postcode",
    "account_login",
    "shipping_deadline_date",
    "carrier_name",
    "tracking_code",
    "shipping_label_url",
    "label_ready",
}
#: Every key a stage route (pack / unpack / dispatch / undispatch) is allowed to carry.
STAGE_KEYS = {"item", "already", "stage", "remaining"}
UNLINKED_KEYS = {
    "order_ref",
    "title",
    "sku_code",
    "buyer_name",
    "shipping_deadline_date",
    "carrier_name",
    "shipping_label_url",
    "thumbnail_url",
}

#: Words that may never appear in a dispatch response key (``total``/``open_total`` are counts).
MONEY_WORDS = (
    "cent",
    "price",
    "fee",
    "payout",
    "cost",
    "vat",
    "profit",
    "amount",
    "currency",
    "gross",
    "net_",
)

#: Modules / symbols the staff surface must never import.
FORBIDDEN_IMPORTS = (
    "finances",
    "xero",
    "XeroClientDep",
    "invoicing",
    "VintedPayout",
    "VintedInvoice",
)

#: The dispatch surface, relative to ``backend/``.
DISPATCH_SURFACE = (
    "app/api/v1/dispatch.py",
    "app/schemas/dispatch.py",
    "app/services/dispatch_context.py",
    "app/services/vinted/dispatch.py",
)


def _seed_catalogue(*, quantity: int = 3) -> tuple[int, int]:
    """One published product with a bin and a primary photo; returns ``(product_id, photo_id)``."""
    with session_scope() as db:
        sku = Sku(code="SKU-0001", prefix="SKU", sequence_number=1, status=SkuStatus.ASSIGNED)
        db.add(sku)
        db.flush()
        product = Product(
            sku_id=sku.id,
            sku_code="SKU-0001",
            status=ProductStatus.PUBLISHED,
            title="Vintage denim jacket",
            description="A seeded product for the dispatch API tests.",
            category_id="15687",
            price_cents=3_500,
            quantity=quantity,
            storage_bin=BIN,
        )
        db.add(product)
        db.flush()
        photo = Photo(
            product_id=product.id,
            status=PhotoStatus.INGESTED,
            original_path="inbox/jacket.jpg",
            stored_path="processed/SKU-0001/jacket.jpg",
            filename="jacket.jpg",
            sha256="a" * 64,
            file_size_bytes=4_096,
            sort_index=0,
            is_primary=True,
        )
        db.add(photo)
        db.flush()
        return int(product.id), int(photo.id)


def _catalogue() -> tuple[int, int]:
    """``(product_id, primary photo id)`` of the seeded product."""
    with session_scope() as db:
        product = db.scalar(select(Product).where(Product.sku_code == "SKU-0001"))
        assert product is not None
        photo = db.scalar(select(Photo).where(Photo.product_id == product.id))
        assert photo is not None
        return int(product.id), int(photo.id)


def _seed_ebay_unit(product_id: int, *, order_ref: str = "EBAY-1") -> int:
    """One open eBay pick row, as the inventory sync would have written it."""
    with session_scope() as db:
        unit = DispatchUnit(
            product_id=product_id,
            sku_code="SKU-0001",
            channel="EBAY",
            ebay_order_id=order_ref,
            marketplace_id="EBAY_US",
            quantity=1,
            ordered_at=datetime(2026, 12, 1, 9, 30),
        )
        db.add(unit)
        db.flush()
        return int(unit.id)


def _units(channel: str) -> list[DispatchUnit]:
    with session_scope() as db:
        return list(
            db.scalars(
                select(DispatchUnit)
                .where(DispatchUnit.channel == channel)
                .order_by(DispatchUnit.id)
            )
        )


def _stock(product_id: int) -> int:
    with session_scope() as db:
        product = db.get(Product, product_id)
        return int(product.quantity) if product is not None else -1


@pytest.fixture
def dotb(client) -> Iterator[FakeDotb]:
    """Wire the app to a fake Dotb mirror: one pickable order, one shipped, one unlinked."""
    _seed_catalogue()
    settings = make_vinted_settings()
    fake = FakeDotb(
        orders=[
            # Pickable: still in transit and not yet shipped.
            order_payload(
                normalized_status="packed",
                status="Packed",
                transaction_user_status="packed",
            ),
            # Not pickable: the carrier already has the parcel.
            order_payload(
                order_id=ORDER_ID_2,
                normalized_status="shipped",
                status="Shipped",
                transaction_user_status="shipped",
                order_date="2026-12-14T09:30:00Z",
                status_updated_at="2026-12-19T09:30:00Z",
                items=[order_item_payload(id=SHIPPED_ITEM, sku="SKU-0001")],
            ),
            # Pickable, but its SKU is not in the catalogue: an unlinked warning line.
            order_payload(
                order_id=UNLINKED_ORDER,
                normalized_status="packed",
                status="Packed",
                transaction_user_status="packed",
                order_date="2026-12-11T09:30:00Z",
                items=[
                    order_item_payload(
                        id=UNLINKED_ITEM,
                        sku=UNLINKED_SKU,
                        title="Unlisted table lamp",
                        thumbnail_url=UNLINKED_THUMB,
                    )
                ],
            ),
        ],
    )
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[vinted_client_dependency] = lambda: make_vinted_client(fake, settings)
    try:
        yield fake
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(vinted_client_dependency, None)


def _sync(client) -> dict[str, Any]:
    response = client.post(f"{VINTED}/sync", json={})
    assert response.status_code == 200, response.text
    return response.json()


def _assert_no_money_keys(payload: Any, path: str = "$") -> None:
    """Recursively refuse any key that names money, anywhere in a response body."""
    if isinstance(payload, dict):
        for key, value in payload.items():
            lowered = str(key).lower()
            for word in MONEY_WORDS:
                assert word not in lowered, f"money key {path}.{key} matched {word!r}"
            _assert_no_money_keys(value, f"{path}.{key}")
    elif isinstance(payload, list):
        for index, value in enumerate(payload):
            _assert_no_money_keys(value, f"{path}[{index}]")


# --------------------------------------------------------------------------- #
# GET /dispatch — the shape, and what it sums
# --------------------------------------------------------------------------- #
def test_the_queue_is_empty_and_free_before_any_sync(client, dotb: FakeDotb) -> None:
    response = client.get(DISPATCH)

    assert response.status_code == 200, response.text
    assert response.json() == {
        "items": [],
        "total": 0,
        "open_total": 0,
        "units": 0,
        "orders": 0,
        "short": 0,
        "picked": 0,
        "packed": 0,
        "labels_pending": 0,
        "by_channel": {},
        "truncated": False,
        "unlinked_vinted_count": 0,
        "unlinked_vinted_items": [],
    }
    # Opening the queue is a local read: not one Dotb call.
    assert dotb.requests == []


def test_a_vinted_sync_writes_the_pick_rows_that_the_queue_reads_free(
    client, dotb: FakeDotb
) -> None:
    synced = _sync(client)
    assert synced["dispatch_units_recorded"] == 1
    calls_after_sync = len(dotb.requests)
    product_id, photo_id = _catalogue()

    response = client.get(DISPATCH)

    assert response.status_code == 200, response.text
    assert len(dotb.requests) == calls_after_sync
    body = response.json()
    _assert_no_money_keys(body)
    assert (body["total"], body["open_total"], body["units"], body["orders"]) == (1, 1, 1, 1)
    assert body["short"] == 0
    assert body["picked"] == 0
    assert body["by_channel"] == {"VINTED": 1}
    assert body["truncated"] is False

    item = body["items"][0]
    assert set(item) == ITEM_KEYS
    assert item["channel"] == "VINTED"
    assert item["order_ref"] == ORDER_ID
    assert item["sku_code"] == "SKU-0001"
    assert item["product_id"] == product_id
    assert item["marketplace_id"] == "VINTED"
    assert item["to_pick"] == 1
    assert item["available"] == 3
    # The shelf position is the product's bin, never the Vinted item's own `location` ("A1").
    assert item["storage_bin"] == BIN
    assert item["ordered_at"]
    assert item["picked_at"] is None
    assert item["packed_at"] is None
    assert item["dispatched_at"] is None
    assert item["stage"] == "OPEN"
    # Fulfillment is a local join off the mirror, 0 calls.
    # The thumbnail is the review editor's media URL, content version included (the seeded
    # photo is ``"a" * 64`` at revision 0), so a recycled photo id cannot hit a stale cache.
    assert item["thumbnail_url"] == f"/api/v1/media/photos/{photo_id}?size=thumb&v=0-{'a' * 12}"
    assert item["buyer_name"] == "Camille Martin"
    assert item["account_login"] == "seller-fr"
    assert item["shipping_deadline_date"] == "2026-12-15T09:30:00Z"
    assert item["carrier_name"] == "Mondial Relay"
    assert item["tracking_code"] == "MR123456"
    assert item["shipping_label_url"] is None

    # The shipped order is not work, and the unlinked order is a warning line, not a row.
    assert [row["order_ref"] for row in body["items"]] == [ORDER_ID]
    assert body["unlinked_vinted_count"] == 1
    unlinked = body["unlinked_vinted_items"][0]
    assert set(unlinked) == UNLINKED_KEYS
    assert unlinked["order_ref"] == UNLINKED_ORDER
    assert unlinked["title"] == "Unlisted table lamp"
    assert unlinked["sku_code"] == UNLINKED_SKU
    assert unlinked["buyer_name"] == "Camille Martin"
    assert unlinked["carrier_name"] == "Mondial Relay"
    assert unlinked["thumbnail_url"] == UNLINKED_THUMB


def test_the_queue_sums_both_channels_in_one_list(client, dotb: FakeDotb) -> None:
    product_id, _ = _catalogue()
    ebay_unit_id = _seed_ebay_unit(product_id)
    _sync(client)
    vinted_unit_id = _units("VINTED")[0].id
    calls_before = len(dotb.requests)

    both = client.get(DISPATCH).json()

    assert len(dotb.requests) == calls_before
    assert both["by_channel"] == {"EBAY": 1, "VINTED": 1}
    assert (both["total"], both["open_total"]) == (2, 2)
    by_channel = {item["channel"]: item for item in both["items"]}
    ebay = by_channel["EBAY"]
    assert ebay["unit_id"] == ebay_unit_id
    assert ebay["order_ref"] == "EBAY-1"
    assert ebay["marketplace_id"] == "EBAY_US"
    # There is no local eBay orders mirror, so the eBay row carries no buyer/carrier data.
    assert ebay["buyer_name"] is None
    assert ebay["carrier_name"] is None
    assert ebay["tracking_code"] is None
    assert ebay["shipping_label_url"] is None

    # One channel at a time, and the unlinked panel only appears for the Vinted side.
    vinted_only = client.get(DISPATCH, params={"channel": "VINTED"}).json()
    assert [item["channel"] for item in vinted_only["items"]] == ["VINTED"]
    assert vinted_only["unlinked_vinted_count"] == 1
    ebay_only = client.get(DISPATCH, params={"channel": "EBAY"}).json()
    assert [item["channel"] for item in ebay_only["items"]] == ["EBAY"]
    assert ebay_only["unlinked_vinted_count"] == 0
    assert ebay_only["unlinked_vinted_items"] == []

    # The legacy pick list is gone: this queue is the only one. ``GET /inventory/dispatch`` now
    # falls through to ``/inventory/{product_id}`` and is refused as a bad id (422), and the
    # legacy pick route does not exist at all (404).
    assert client.get(f"{INVENTORY}/dispatch").status_code == 422
    assert client.post(f"{INVENTORY}/dispatch/{vinted_unit_id}/pick").status_code == 404


# --------------------------------------------------------------------------- #
# Pick / unpick / the show-picked toggle
# --------------------------------------------------------------------------- #
def test_pick_and_unpick_round_trip_never_moves_stock(client, dotb: FakeDotb) -> None:
    _sync(client)
    product_id, _ = _catalogue()
    unit_id = _units("VINTED")[0].id
    calls_before = len(dotb.requests)

    picked = client.post(f"{DISPATCH}/{unit_id}/pick")

    assert picked.status_code == 200, picked.text
    assert len(dotb.requests) == calls_before
    body = picked.json()
    _assert_no_money_keys(body)
    assert set(body) == {"item", "already_picked", "remaining"}
    assert body["already_picked"] is False
    assert body["remaining"] == 0
    assert set(body["item"]) == ITEM_KEYS
    assert body["item"]["picked_at"] is not None
    # Picking is a stamp: stock on hand does not move.
    assert _stock(product_id) == 3

    # A second tap is a no-op that says so.
    again = client.post(f"{DISPATCH}/{unit_id}/pick").json()
    assert again["already_picked"] is True
    assert again["remaining"] == 0

    # The picked row stays on screen (stage PICKED) so its next action is one tap away…
    shown = client.get(DISPATCH).json()
    assert shown["total"] == 1
    assert shown["open_total"] == 0
    assert shown["picked"] == 1
    assert (shown["units"], shown["orders"], shown["short"]) == (0, 0, 0)
    assert shown["items"][0]["unit_id"] == unit_id
    assert shown["items"][0]["stage"] == "PICKED"
    # …while the stage tabs still separate the to-do list from the work in progress.
    assert client.get(DISPATCH, params={"stage": "OPEN"}).json()["total"] == 0
    assert client.get(DISPATCH, params={"stage": "PICKED"}).json()["total"] == 1

    undone = client.post(f"{DISPATCH}/{unit_id}/unpick")

    assert undone.status_code == 200, undone.text
    assert set(undone.json()) == {"item", "already_open", "remaining"}
    assert undone.json()["already_open"] is False
    assert undone.json()["remaining"] == 1
    assert undone.json()["item"]["picked_at"] is None
    assert undone.json()["item"]["stage"] == "OPEN"
    assert client.get(DISPATCH).json()["total"] == 1
    assert client.get(DISPATCH, params={"stage": "OPEN"}).json()["total"] == 1

    # Unpicking an open row is a no-op that says so.
    assert client.post(f"{DISPATCH}/{unit_id}/unpick").json()["already_open"] is True


def test_pick_and_unpick_on_an_unknown_unit_are_404s(client, dotb: FakeDotb) -> None:
    for action in ("pick", "unpick"):
        response = client.post(f"{DISPATCH}/424242/{action}")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"
    assert dotb.requests == []


# --------------------------------------------------------------------------- #
# Stage routes — pick → pack → dispatch, and the three undos (all 0 calls)
# --------------------------------------------------------------------------- #
def test_pack_and_dispatch_round_trip_never_moves_stock(client, dotb: FakeDotb) -> None:
    _sync(client)
    product_id, _ = _catalogue()
    unit_id = _units("VINTED")[0].id
    calls_before = len(dotb.requests)

    packed = client.post(f"{DISPATCH}/{unit_id}/pack")

    assert packed.status_code == 200, packed.text
    assert len(dotb.requests) == calls_before
    body = packed.json()
    _assert_no_money_keys(body)
    assert set(body) == STAGE_KEYS
    assert (body["already"], body["stage"], body["remaining"]) == (False, "PACKED", 0)
    assert set(body["item"]) == ITEM_KEYS
    assert body["item"]["stage"] == "PACKED"
    # Packing a row straight from the list backfills the pick stamp it implies.
    assert body["item"]["picked_at"] is not None
    assert body["item"]["packed_at"] is not None
    assert body["item"]["dispatched_at"] is None
    assert _stock(product_id) == 3

    # The row stays on screen with its next action, and each tab shows exactly one stage.
    assert client.get(DISPATCH).json()["total"] == 1
    assert client.get(DISPATCH, params={"stage": "PACKED"}).json()["total"] == 1
    assert client.get(DISPATCH, params={"stage": "OPEN"}).json()["total"] == 0

    # A second tap is a no-op that says so.
    assert client.post(f"{DISPATCH}/{unit_id}/pack").json()["already"] is True

    sent = client.post(f"{DISPATCH}/{unit_id}/dispatch")

    assert sent.status_code == 200, sent.text
    assert set(sent.json()) == STAGE_KEYS
    assert (sent.json()["stage"], sent.json()["already"]) == ("DISPATCHED", False)
    assert sent.json()["item"]["dispatched_at"] is not None
    assert len(dotb.requests) == calls_before
    assert _stock(product_id) == 3
    # A dispatched parcel is off the work list but still in the history.
    assert client.get(DISPATCH).json()["total"] == 0
    assert client.get(DISPATCH, params={"stage": "DISPATCHED"}).json()["total"] == 1
    assert client.get(DISPATCH, params={"stage": "ALL"}).json()["total"] == 1
    assert client.post(f"{DISPATCH}/{unit_id}/dispatch").json()["already"] is True

    # The undos walk the row back one stage at a time.
    dispatched_undo = client.post(f"{DISPATCH}/{unit_id}/undispatch").json()
    assert (dispatched_undo["stage"], dispatched_undo["already"]) == ("PACKED", False)
    assert dispatched_undo["item"]["dispatched_at"] is None
    assert client.post(f"{DISPATCH}/{unit_id}/undispatch").json()["already"] is True

    unpacked = client.post(f"{DISPATCH}/{unit_id}/unpack").json()
    assert (unpacked["stage"], unpacked["already"]) == ("PICKED", False)
    assert unpacked["item"]["packed_at"] is None
    assert client.post(f"{DISPATCH}/{unit_id}/unpack").json()["already"] is True

    # Back at PICKED the row is on the default list again, ready to be packed or unpicked.
    assert client.get(DISPATCH).json()["total"] == 1
    assert client.get(DISPATCH).json()["items"][0]["stage"] == "PICKED"
    assert len(dotb.requests) == calls_before


def test_stage_routes_on_an_unknown_unit_are_404s(client, dotb: FakeDotb) -> None:
    for action in ("pack", "unpack", "dispatch", "undispatch"):
        response = client.post(f"{DISPATCH}/424242/{action}")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "NOT_FOUND"
    assert dotb.requests == []


def test_the_retired_inventory_dispatch_urls_are_gone(client) -> None:
    """The legacy pick list is gone: no JSON contract, nothing to keep in step."""
    # ``GET /inventory/dispatch`` falls through to ``/inventory/{product_id}`` and is refused as
    # an unparseable id; the legacy pick route simply does not exist.
    assert client.get(f"{INVENTORY}/dispatch").status_code == 422
    assert client.post(f"{INVENTORY}/dispatch/1/pick").status_code == 404


def test_a_dispatched_ebay_row_carries_the_tracking_and_buyer_the_feed_reported(
    client, dotb: FakeDotb
) -> None:
    """The sync stamps the shipment and the ``shipTo`` onto the row; the queue reads them back."""
    product_id, _ = _catalogue()
    shipped_at = datetime(2026, 12, 2, 10, 0)
    with session_scope() as db:
        db.add(
            DispatchUnit(
                product_id=product_id,
                sku_code="SKU-0001",
                channel="EBAY",
                ebay_order_id="EBAY-SENT",
                marketplace_id="EBAY_US",
                quantity=1,
                ordered_at=datetime(2026, 12, 1, 9, 30),
                picked_at=shipped_at,
                packed_at=shipped_at,
                dispatched_at=shipped_at,
                label_purchased_at=shipped_at,
                carrier_name="RoyalMail",
                tracking_code="RM123456789GB",
                buyer_name="A Buyer",
                buyer_postcode="SW1A 1AA",
            )
        )
        db.flush()

    # A dispatched parcel is off the default (work) list and in the history tab.
    assert client.get(DISPATCH).json()["total"] == 0
    sent = client.get(DISPATCH, params={"stage": "DISPATCHED"}).json()
    assert sent["total"] == 1
    item = sent["items"][0]
    _assert_no_money_keys(item)
    assert set(item) == ITEM_KEYS
    assert (item["carrier_name"], item["tracking_code"]) == ("RoyalMail", "RM123456789GB")
    assert item["stage"] == "DISPATCHED"
    assert item["dispatched_at"] == "2026-12-02T10:00:00Z"
    # The buyer the printed sheet needs comes from the same payload — and costs nothing here.
    assert (item["buyer_name"], item["buyer_postcode"]) == ("A Buyer", "SW1A 1AA")
    assert item["label_purchased_at"] == "2026-12-02T10:00:00Z"
    assert item["label_ready"] is True
    assert dotb.requests == []


def test_a_bought_label_leaves_the_parcel_on_the_queue(client, dotb: FakeDotb) -> None:
    """``FULFILLED`` on eBay is a label, not a hand-over: the row is still work."""
    product_id, _ = _catalogue()
    with session_scope() as db:
        db.add(
            DispatchUnit(
                product_id=product_id,
                sku_code="SKU-0001",
                channel="EBAY",
                ebay_order_id="EBAY-LABELLED",
                marketplace_id="EBAY_US",
                quantity=1,
                label_purchased_at=datetime(2026, 12, 2, 10, 0),
                carrier_name="RoyalMail",
                tracking_code="RM123456789GB",
            )
        )
        db.flush()

    body = client.get(DISPATCH).json()
    item = body["items"][0]
    assert item["stage"] == "OPEN"
    assert item["label_ready"] is True
    # The list's own counter agrees with the row's chip: nothing is waiting on a label.
    assert body["labels_pending"] == 0
    assert body["open_total"] == 1
    assert dotb.requests == []


def test_the_queue_reports_packed_parcels_and_pending_labels(client, dotb: FakeDotb) -> None:
    product_id, _ = _catalogue()
    packed_at = datetime(2026, 12, 2, 10, 0)
    with session_scope() as db:
        db.add_all(
            [
                DispatchUnit(
                    product_id=product_id,
                    sku_code="SKU-0001",
                    channel="EBAY",
                    ebay_order_id="EBAY-PACKED",
                    marketplace_id="EBAY_US",
                    quantity=1,
                    picked_at=packed_at,
                    packed_at=packed_at,
                ),
                DispatchUnit(
                    product_id=product_id,
                    sku_code="SKU-0001",
                    channel="EBAY",
                    ebay_order_id="EBAY-OPEN",
                    marketplace_id="EBAY_US",
                    quantity=1,
                ),
            ]
        )
        db.flush()

    body = client.get(DISPATCH).json()

    # One boxed parcel is waiting to leave; neither row has a label yet.
    assert body["packed"] == 1
    assert body["labels_pending"] == 2
    assert {item["label_ready"] for item in body["items"]} == {False}
    assert dotb.requests == []


def test_dispatch_packed_stamps_every_packed_parcel_in_one_tap(client, dotb: FakeDotb) -> None:
    product_id, _ = _catalogue()
    packed_at = datetime(2026, 12, 2, 10, 0)
    with session_scope() as db:
        db.add_all(
            [
                DispatchUnit(
                    product_id=product_id,
                    sku_code="SKU-0001",
                    channel="EBAY",
                    ebay_order_id="EBAY-PACKED",
                    marketplace_id="EBAY_US",
                    quantity=1,
                    picked_at=packed_at,
                    packed_at=packed_at,
                ),
                DispatchUnit(
                    product_id=product_id,
                    sku_code="SKU-0001",
                    channel="EBAY",
                    ebay_order_id="EBAY-TODO",
                    marketplace_id="EBAY_US",
                    quantity=1,
                ),
            ]
        )
        db.flush()

    response = client.post(f"{DISPATCH}/packed/dispatch")

    assert response.status_code == 200, response.text
    body = response.json()
    _assert_no_money_keys(body)
    assert set(body) == {"dispatched", "already", "skipped", "without_label", "remaining"}
    # The packed parcel left, the unpacked one was left alone, and no label was invented.
    assert (body["dispatched"], body["already"], body["skipped"]) == (1, 0, 1)
    assert body["without_label"] == 1
    assert body["remaining"] == 1
    assert dotb.requests == []

    # A double tap is free and says so; the packed tab is empty now.
    again = client.post(f"{DISPATCH}/packed/dispatch").json()
    assert (again["dispatched"], again["already"]) == (0, 1)
    assert client.get(DISPATCH).json()["packed"] == 0
    assert client.get(DISPATCH, params={"stage": "DISPATCHED"}).json()["total"] == 1


# --------------------------------------------------------------------------- #
# POST /dispatch/vinted/refresh — a local re-derive, never a Dotb sync
# --------------------------------------------------------------------------- #
def test_refresh_rederives_locally_and_is_idempotent(client, dotb: FakeDotb) -> None:
    _sync(client)
    calls_after_sync = len(dotb.requests)
    # Wipe the derived rows: the mirror still holds everything the refresh needs.
    with session_scope() as db:
        for unit in db.scalars(select(DispatchUnit).where(DispatchUnit.channel == "VINTED")):
            db.delete(unit)
        db.flush()

    response = client.post(f"{DISPATCH}/vinted/refresh")

    assert response.status_code == 200, response.text
    # 0 Dotb calls: the refresh reads the local mirror, the sync stays the only Dotb caller.
    assert len(dotb.requests) == calls_after_sync
    body = response.json()
    _assert_no_money_keys(body)
    assert set(body) == {
        "written",
        "open_total",
        "unlinked_vinted_count",
        "unlinked_vinted_items",
    }
    assert body["written"] == 1
    assert body["open_total"] == 1
    assert body["unlinked_vinted_count"] == 1
    assert set(body["unlinked_vinted_items"][0]) == UNLINKED_KEYS

    # Re-deriving what is already there writes nothing and costs nothing.
    second = client.post(f"{DISPATCH}/vinted/refresh").json()
    assert second["written"] == 0
    assert second["open_total"] == 1
    assert len(dotb.requests) == calls_after_sync


def test_a_picked_row_is_not_reopened_by_a_refresh(client, dotb: FakeDotb) -> None:
    _sync(client)
    unit_id = _units("VINTED")[0].id
    assert client.post(f"{DISPATCH}/{unit_id}/pick").status_code == 200

    refreshed = client.post(f"{DISPATCH}/vinted/refresh").json()

    assert refreshed["written"] == 0
    assert refreshed["open_total"] == 0
    assert _units("VINTED")[0].picked_at is not None


# --------------------------------------------------------------------------- #
# The staff boundary: no money in any payload, no money module in any import
# --------------------------------------------------------------------------- #
def test_no_dispatch_response_carries_a_money_key(client, dotb: FakeDotb) -> None:
    product_id, _ = _catalogue()
    _seed_ebay_unit(product_id)
    _sync(client)
    ebay_unit_id = _units("EBAY")[0].id
    vinted_unit_id = _units("VINTED")[0].id

    payloads = [
        client.get(DISPATCH).json(),
        client.get(DISPATCH, params={"stage": "ALL", "limit": 1}).json(),
        client.post(f"{DISPATCH}/{vinted_unit_id}/pick").json(),
        client.post(f"{DISPATCH}/{ebay_unit_id}/pick").json(),
        client.post(f"{DISPATCH}/{ebay_unit_id}/pack").json(),
        client.post(f"{DISPATCH}/{ebay_unit_id}/dispatch").json(),
        client.post(f"{DISPATCH}/{ebay_unit_id}/undispatch").json(),
        client.post(f"{DISPATCH}/{ebay_unit_id}/unpack").json(),
        client.post(f"{DISPATCH}/{vinted_unit_id}/unpick").json(),
        client.post(f"{DISPATCH}/vinted/refresh").json(),
    ]

    for payload in payloads:
        _assert_no_money_keys(payload)


def test_the_dispatch_surface_imports_no_money_module() -> None:
    root = Path(__file__).resolve().parents[1]
    for relative in DISPATCH_SURFACE:
        source = (root / relative).read_text(encoding="utf-8")
        imports = [
            line.strip()
            for line in source.splitlines()
            if line.strip().startswith(("import ", "from "))
        ]
        for line in imports:
            for forbidden in FORBIDDEN_IMPORTS:
                assert forbidden not in line, f"{relative} imports {forbidden!r}: {line}"

