"""Two-way Seller Hub reconciliation tests (P8).

Service-level tests for :mod:`app.services.inventory_sync` and
:mod:`app.services.sync_changes`: the 3-way price/quantity merge, conflict flagging, content
drift (flag-only by default, optional auto-pull), externally ended offers, missing-listing
grace and self-healing, skip codes with 0 calls, estimate arithmetic, currency handling and
the resolver actions. Every call count is asserted against the fake transport's own record.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from app.core.config import Settings
from app.core.exceptions import ConflictError, ValidationAppError
from app.db.base import utcnow
from app.db.enums import (
    AdStatus,
    OfferStatus,
    ProductStatus,
    PublishItemStatus,
    PublishRunMode,
    PublishRunStatus,
    SkuStatus,
    SyncChangeKind,
    SyncChangeResolution,
    SyncScope,
)
from app.models.ebay import InventorySyncRun, ListingSyncChange, ProductListing
from app.models.product import Product
from app.models.publish import PublishItem, PublishRun
from app.models.sku import Sku
from app.services import inventory_service, inventory_sync, settings_service, sync_changes
from sqlalchemy import select
from sqlalchemy.orm import Session

from ebay_factory import (
    INVENTORY_ITEM_PATH,
    OFFERS_PATH,
    ORDERS_PATH,
    FakeEbay,
    make_client,
    make_settings,
    seller_hub_item,
    seller_hub_offer,
)

MARKETPLACE = "EBAY_US"


@pytest.fixture
def fake() -> FakeEbay:
    return FakeEbay()


@pytest.fixture
def sync_client(fake: FakeEbay) -> Iterator[tuple[Settings, Any]]:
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
    last_synced_at: Any = None,
    ancestor_price_cents: int | None = None,
    ancestor_quantity: int | None = None,
    title: str | None = None,
    description: str | None = "A described item for the sync tests.",
    condition_code: str | None = "USED_GOOD",
    category_id: str | None = "15687",
    item_specifics: dict[str, Any] | None = None,
    currency: str = "USD",
    listing_id: str | None = None,
    with_listing: bool = True,
    ad_id: str | None = None,
    ad_status: AdStatus | None = None,
) -> Product:
    """A product plus its listing row, with the ancestor/current values set independently."""
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    resolved_listing_id = (
        listing_id
        if listing_id is not None
        else (f"LISTING-OFFER-{sku}" if with_listing else None)
    )
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=status,
        title=title if title is not None else f"Item {sku}",
        description=description,
        brand="Test brand",
        category_id=category_id,
        condition_code=condition_code,
        price_cents=price_cents,
        quantity=quantity,
        currency=currency,
        item_specifics=dict(item_specifics or {}),
        ebay_offer_id=f"OFFER-{sku}" if with_listing else None,
        ebay_listing_id=resolved_listing_id,
    )
    db.add(product)
    db.flush()
    if with_listing:
        db.add(
            ProductListing(
                product_id=product.id,
                marketplace_id=MARKETPLACE,
                ebay_offer_id=f"OFFER-{sku}",
                ebay_listing_id=resolved_listing_id,
                offer_status=offer_status,
                quantity=quantity if ancestor_quantity is None else ancestor_quantity,
                price_cents=(
                    price_cents if ancestor_price_cents is None else ancestor_price_cents
                ),
                currency=currency,
                last_synced_at=last_synced_at,
                ad_id=ad_id,
                ad_status=ad_status,
            )
        )
        db.flush()
    return product


def _listing_row(db: Session, product: Product) -> ProductListing:
    row = db.scalar(
        select(ProductListing)
        .where(ProductListing.product_id == product.id)
        .order_by(ProductListing.id.desc())
    )
    assert row is not None
    return row


def _item(product: Product, quantity: int = 1, **overrides: Any) -> dict[str, Any]:
    """An eBay item that matches the product's local copy unless a test overrides a field."""
    defaults: dict[str, Any] = {
        "title": product.title,
        "condition": product.condition_code,
    }
    defaults.update(overrides)
    return seller_hub_item(product.sku_code, quantity=quantity, **defaults)


def _offer(
    sku: str, *, price: str = "24.50", currency: str = "USD", **overrides: Any
) -> dict[str, Any]:
    return seller_hub_offer(sku, price=price, currency=currency, **overrides)


def _changes(
    db: Session,
    product_id: int,
    *,
    kind: SyncChangeKind | None = None,
    open_only: bool = False,
) -> list[ListingSyncChange]:
    rows = sync_changes.list_changes(db, product_id, open_only=open_only)
    if kind is not None:
        rows = [row for row in rows if row.kind is kind]
    return rows


def _runs(db: Session) -> list[InventorySyncRun]:
    return list(db.scalars(select(InventorySyncRun).order_by(InventorySyncRun.id)))


# --------------------------------------------------------------------------- #
# 3-way merge: price and quantity
# --------------------------------------------------------------------------- #
def test_ebay_only_price_change_is_applied_and_audited(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", last_synced_at=utcnow())
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001", price="19.99")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.price_cents == 1_999
    listing = _listing_row(db_session, product)
    assert listing.price_cents == 1_999
    assert outcome.products_updated == 1
    # 1 inventory-item page + 1 offer lookup + 1 orders page.
    assert outcome.ebay_calls == 3
    price_changes = _changes(db_session, product.id, kind=SyncChangeKind.PRICE)
    assert len(price_changes) == 1
    change = price_changes[0]
    assert change.resolution is SyncChangeResolution.APPLIED_FROM_EBAY
    assert change.ebay_value == 1_999
    assert change.local_value == 2_450
    run = _runs(db_session)[-1]
    assert run.id == outcome.run_id
    assert run.scope is SyncScope.CATALOGUE
    assert run.status.value == "COMPLETED"
    assert run.products_updated == 1
    assert run.ebay_calls == 3


def test_local_only_price_change_is_not_overwritten(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        price_cents=2_999,
        ancestor_price_cents=2_450,
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001", price="24.50")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.price_cents == 2_999
    assert _listing_row(db_session, product).price_cents == 2_450
    assert outcome.products_updated == 0
    assert outcome.conflicts == 0
    assert _changes(db_session, product.id, kind=SyncChangeKind.PRICE) == []


def test_both_sides_changed_price_is_a_conflict_kept_local(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        price_cents=2_999,
        ancestor_price_cents=2_450,
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001", price="19.99")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.price_cents == 2_999
    listing = _listing_row(db_session, product)
    # The ancestor stays at the last agreed value so the conflict remains visible.
    assert listing.price_cents == 2_450
    assert outcome.conflicts == 1
    open_rows = _changes(db_session, product.id, kind=SyncChangeKind.PRICE, open_only=True)
    assert len(open_rows) == 1
    assert open_rows[0].ebay_value == 1_999
    assert open_rows[0].local_value == 2_999
    assert _runs(db_session)[-1].conflicts == 1

    # A second sync refreshes the same open row rather than duplicating it.
    again = inventory_sync.sync_inventory(db_session, client, settings=settings)
    assert again.conflicts == 1
    assert len(_changes(db_session, product.id, kind=SyncChangeKind.PRICE, open_only=True)) == 1


def test_quantity_conflict_keeps_local_and_flags_once(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        quantity=3,
        ancestor_quantity=5,
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=7)]
    fake.all_offers = [_offer("SKU-0001")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.quantity == 3
    assert _listing_row(db_session, product).quantity == 5
    assert outcome.conflicts == 1
    open_rows = _changes(db_session, product.id, kind=SyncChangeKind.QUANTITY, open_only=True)
    assert len(open_rows) == 1
    assert open_rows[0].ebay_value == 7
    assert open_rows[0].local_value == 3


def test_legacy_row_without_ancestor_adopts_ebay_values(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        price_cents=2_450,
        quantity=1,
        ancestor_price_cents=2_450,
        last_synced_at=None,
    )
    fake.inventory_items = [_item(product, quantity=5)]
    fake.all_offers = [_offer("SKU-0001", price="31.00")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.price_cents == 3_100
    assert product.quantity == 5
    listing = _listing_row(db_session, product)
    assert listing.price_cents == 3_100
    assert listing.quantity == 5
    assert outcome.conflicts == 0
    price_rows = _changes(db_session, product.id, kind=SyncChangeKind.PRICE)
    quantity_rows = _changes(db_session, product.id, kind=SyncChangeKind.QUANTITY)
    assert price_rows[-1].resolution is SyncChangeResolution.APPLIED_FROM_EBAY
    assert quantity_rows[-1].resolution is SyncChangeResolution.APPLIED_FROM_EBAY


# --------------------------------------------------------------------------- #
# External ends and cleanup
# --------------------------------------------------------------------------- #
def test_unpublished_offer_ends_a_published_listing_without_refresh_pending(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        last_synced_at=utcnow(),
        listing_id="LISTING-OLD",
        ad_id="AD-1",
        ad_status=AdStatus.ACTIVE,
    )
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001", status="UNPUBLISHED", listing_id="LISTING-OLD")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.ENDED
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.ENDED
    assert not inventory_service.refresh_pending(product, listing)
    # Dead listing id archived, live id cleared, ad state ended.
    assert product.ebay_listing_id is None
    assert product.previous_listing_id == "LISTING-OLD"
    assert listing.ad_id is None
    assert listing.ad_status is AdStatus.ENDED
    assert outcome.missing_listings == 0
    status_rows = _changes(db_session, product.id, kind=SyncChangeKind.STATUS)
    assert status_rows[-1].ebay_value == "ENDED"


def test_an_app_ended_offer_is_not_downgraded_to_created(db_session, fake, sync_client) -> None:
    """eBay reports a withdrawn offer as ``UNPUBLISHED``; that is ENDED, not "not listed".

    Treating it as a fresh ``CREATED`` offer would relabel an app-ended row as ``NOT_LISTED``
    and light ``refresh_pending`` — an "End & recreate" prompt that would republish the old copy.
    """
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        status=ProductStatus.ENDED,
        offer_status=OfferStatus.ENDED,
        listing_id="",
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001", status="UNPUBLISHED", listing_id="LISTING-OLD")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.ENDED
    assert inventory_service.inventory_state(product, listing) == inventory_service.STATE_ENDED
    assert product.status is ProductStatus.ENDED
    assert not inventory_service.refresh_pending(product, listing)
    assert product.ebay_listing_id is None
    assert outcome.missing_listings == 0
    # No status churn: the row was already ENDED and stays there.
    assert _changes(db_session, product.id, kind=SyncChangeKind.STATUS) == []


def test_listing_status_ended_also_ends_the_listing(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", last_synced_at=utcnow())
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001", status="PUBLISHED", listing_status="ENDED")]

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.ENDED
    assert _listing_row(db_session, product).offer_status is OfferStatus.ENDED
    assert product.ebay_listing_id is None
    assert product.previous_listing_id == "LISTING-OFFER-SKU-0001"


# --------------------------------------------------------------------------- #
# Skip codes and scopes
# --------------------------------------------------------------------------- #
def test_locked_statuses_are_skipped_with_zero_calls(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    for index, status in enumerate(
        (ProductStatus.DRAFT, ProductStatus.APPROVED, ProductStatus.ARCHIVED), start=1
    ):
        product = _seed(
            db_session,
            sku=f"SKU-{index:04d}",
            sequence=index,
            status=status,
            last_synced_at=utcnow(),
        )
        outcome = inventory_sync.sync_inventory(
            db_session, client, settings=settings, product_id=product.id, include_orders=False
        )
        assert [skip.code for skip in outcome.skipped] == ["STATUS_LOCKED"]
        assert outcome.products_scanned == 0
        assert outcome.ebay_calls == 0
        assert outcome.run_id is not None
    assert fake.requests == []


def test_catalogue_skips_locked_and_unlisted_rows_before_calling_ebay(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    _seed(db_session, sku="SKU-0001", sequence=1, status=ProductStatus.DRAFT)
    _seed(db_session, sku="SKU-0002", sequence=2, status=ProductStatus.APPROVED)
    _seed(
        db_session,
        sku="SKU-0003",
        sequence=3,
        status=ProductStatus.PUBLISHED,
        with_listing=False,
    )
    eligible = _seed(db_session, sku="SKU-0004", sequence=4, last_synced_at=utcnow())
    fake.inventory_items = [_item(eligible, quantity=2)]
    fake.all_offers = [_offer("SKU-0004")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.products_scanned == 1
    assert outcome.products_updated == 1
    assert outcome.ebay_calls == 3
    assert [row["sku"] for row in fake.offer_lookups] == ["SKU-0004"]
    codes = {skip.sku_code: skip.code for skip in outcome.skipped}
    assert codes == {
        "SKU-0001": "STATUS_LOCKED",
        "SKU-0002": "STATUS_LOCKED",
        "SKU-0003": "NOT_LISTED",
    }


def test_no_sku_row_is_skipped_with_zero_calls(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="", sequence=99, last_synced_at=utcnow())

    outcome = inventory_sync.sync_inventory(
        db_session, client, settings=settings, product_id=product.id, include_orders=False
    )

    assert [skip.code for skip in outcome.skipped] == ["NO_SKU"]
    assert outcome.ebay_calls == 0
    assert fake.requests == []


def test_refresh_pending_row_is_skipped_with_zero_calls(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        offer_status=OfferStatus.CREATED,
        last_synced_at=utcnow(),
    )
    assert inventory_service.refresh_pending(product, _listing_row(db_session, product))

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert [skip.code for skip in outcome.skipped] == ["REFRESH_PENDING"]
    assert outcome.products_scanned == 0
    assert outcome.ebay_calls == 0
    assert fake.requests == []


def test_publish_in_flight_row_is_skipped_with_zero_calls(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", last_synced_at=utcnow())
    run = PublishRun(mode=PublishRunMode.LIVE, status=PublishRunStatus.RUNNING)
    db_session.add(run)
    db_session.flush()
    db_session.add(
        PublishItem(run_id=run.id, product_id=product.id, status=PublishItemStatus.PENDING)
    )
    db_session.flush()

    outcome = inventory_sync.sync_inventory(
        db_session, client, settings=settings, product_id=product.id, include_orders=False
    )

    assert [skip.code for skip in outcome.skipped] == ["PUBLISH_IN_FLIGHT"]
    assert "#" in outcome.skipped[0].message
    assert outcome.ebay_calls == 0
    assert fake.requests == []


def test_publishing_without_an_active_run_stays_in_scope(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        status=ProductStatus.PUBLISHING,
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=2)]
    fake.all_offers = [_offer("SKU-0001")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.skipped == ()
    assert outcome.products_scanned == 1
    assert product.status is ProductStatus.PUBLISHED
    assert product.quantity == 2


def test_selected_run_costs_two_calls_per_listing_without_orders(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    first = _seed(db_session, sku="SKU-0001", sequence=1, last_synced_at=utcnow())
    second = _seed(db_session, sku="SKU-0002", sequence=2, last_synced_at=utcnow())
    fake.inventory_items = [_item(first, quantity=2), _item(second, quantity=3)]
    fake.all_offers = [_offer("SKU-0001"), _offer("SKU-0002")]

    outcome = inventory_sync.sync_inventory(
        db_session,
        client,
        settings=settings,
        product_ids=[first.id, second.id],
        include_orders=False,
    )

    assert outcome.scope == "SELECTED"
    assert outcome.products_scanned == 2
    # 2 targeted calls per listing (item GET + offer lookup), no orders page.
    assert outcome.ebay_calls == 4
    assert fake.count(ORDERS_PATH) == 0
    # Targeted item GETs carry the SKU in the path, so match on the collection prefix.
    assert sum(1 for path in fake.paths if INVENTORY_ITEM_PATH in path) == 2
    assert fake.count(OFFERS_PATH) == 2
    run = _runs(db_session)[-1]
    assert run.scope is SyncScope.SELECTED
    assert run.requested_ids == [first.id, second.id]


def test_single_run_without_orders_costs_two_calls(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", last_synced_at=utcnow())
    fake.inventory_items = [_item(product, quantity=2)]
    fake.all_offers = [_offer("SKU-0001")]

    outcome = inventory_sync.sync_inventory(
        db_session,
        client,
        settings=settings,
        product_id=product.id,
        include_orders=False,
    )

    assert outcome.scope == "SINGLE"
    assert outcome.ebay_calls == 2
    assert fake.count(ORDERS_PATH) == 0
    assert _runs(db_session)[-1].scope is SyncScope.SINGLE


def test_selected_run_rejects_more_than_twenty_five_ids(db_session, sync_client) -> None:
    settings, client = sync_client
    with pytest.raises(ValidationAppError) as excinfo:
        inventory_sync.sync_inventory(
            db_session, client, settings=settings, product_ids=list(range(1, 27))
        )
    assert excinfo.value.code == "TOO_MANY_SYNC_ITEMS"


def test_plan_sync_is_zero_calls_and_prices_the_run(db_session, fake, sync_client) -> None:
    settings, _client = sync_client
    _seed(db_session, sku="SKU-0001", sequence=1, status=ProductStatus.DRAFT)
    eligible = _seed(db_session, sku="SKU-0002", sequence=2, last_synced_at=utcnow())
    _seed(
        db_session,
        sku="SKU-0003",
        sequence=3,
        status=ProductStatus.PUBLISHED,
        with_listing=False,
    )

    plan = inventory_sync.plan_sync(db_session, settings=settings)

    assert plan.scope == "CATALOGUE"
    assert plan.eligible == 1
    assert plan.skipped == 2
    assert (plan.inventory_calls, plan.offer_lookups, plan.orders_calls) == (1, 1, 1)
    assert plan.ebay_calls == 3
    by_sku = {item.sku_code: item for item in plan.items}
    assert by_sku["SKU-0001"].code == "STATUS_LOCKED"
    assert by_sku["SKU-0002"].eligible is True
    assert by_sku["SKU-0002"].calls == 1
    assert by_sku["SKU-0003"].code == "NOT_LISTED"
    assert fake.requests == []

    selected = inventory_sync.plan_sync(
        db_session,
        settings=settings,
        product_ids=[eligible.id, by_sku["SKU-0001"].product_id],
        include_orders=False,
    )
    assert selected.scope == "SELECTED"
    assert (selected.inventory_calls, selected.offer_lookups, selected.orders_calls) == (1, 1, 0)
    assert selected.ebay_calls == 2
    assert {item.sku_code: item.calls for item in selected.items} == {
        "SKU-0002": 2,
        "SKU-0001": 0,
    }


# --------------------------------------------------------------------------- #
# Content drift (flag-only default, self-heal, auto-pull opt-in)
# --------------------------------------------------------------------------- #
def test_content_drift_is_flag_only_and_self_heals_on_revert(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        title="Local title",
        description="Local description",
        item_specifics={"Size": "M"},
        condition_code="USED_GOOD",
        category_id="15687",
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [
        _item(
            product,
            quantity=1,
            title="Seller Hub title",
            description="Changed on eBay",
            aspects={"Size": ["L"], "Brand": ["Nike"]},
            condition="NEW",
        )
    ]
    fake.all_offers = [_offer("SKU-0001", category_id="9355")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    # Flag-only: nothing on the product was overwritten.
    assert product.title == "Local title"
    assert product.description == "Local description"
    assert product.item_specifics == {"Size": "M"}
    assert product.condition_code == "USED_GOOD"
    assert product.category_id == "15687"
    listing = _listing_row(db_session, product)
    assert listing.drift_fields == [
        "title",
        "description",
        "item_specifics",
        "condition_code",
        "category_id",
    ]
    assert listing.drift_detected_at is not None
    assert outcome.drift_detected == 1
    assert outcome.conflicts == 0
    open_rows = _changes(db_session, product.id, kind=SyncChangeKind.CONTENT, open_only=True)
    assert {row.field for row in open_rows} == {
        "title",
        "description",
        "item_specifics",
        "condition_code",
        "category_id",
    }

    # eBay reverts to the local copy: the drift flag and open rows self-heal.
    fake.inventory_items = [_item(product, quantity=1, aspects={"Size": ["M"]})]
    fake.all_offers = [_offer("SKU-0001", category_id="15687")]

    healed = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert healed.drift_detected == 0
    assert listing.drift_fields is None
    assert listing.drift_detected_at is None
    assert _changes(db_session, product.id, kind=SyncChangeKind.CONTENT, open_only=True) == []
    resolved = _changes(db_session, product.id, kind=SyncChangeKind.CONTENT)
    assert len(resolved) == 5
    assert {row.resolution for row in resolved} == {SyncChangeResolution.AUTO_RESOLVED}


def test_brand_and_mpn_aspects_do_not_flag_drift(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        item_specifics={"Type": "T-Shirt"},
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [
        _item(
            product,
            quantity=1,
            aspects={"Type": ["T-Shirt"], "Brand": ["Nike"], "MPN": ["123"]},
        )
    ]
    fake.all_offers = [_offer("SKU-0001")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.drift_detected == 0
    assert _listing_row(db_session, product).drift_fields is None


def test_content_drift_auto_pull_policy_writes_locally(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        title="Local title",
        last_synced_at=utcnow(),
    )
    settings_service.set_value(
        db_session,
        settings_service.SYNC_POLICY_KEY,
        {"auto_pull_content": True, "auto_end_missing": True, "missing_grace_minutes": 60},
    )
    db_session.flush()
    fake.inventory_items = [_item(product, quantity=1, title="Seller Hub title")]
    fake.all_offers = [_offer("SKU-0001")]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.title == "Seller Hub title"
    assert outcome.drift_detected == 1
    listing = _listing_row(db_session, product)
    assert listing.drift_fields is None
    content_rows = _changes(db_session, product.id, kind=SyncChangeKind.CONTENT)
    assert len(content_rows) == 1
    assert content_rows[0].resolution is SyncChangeResolution.APPLIED_FROM_EBAY
    assert content_rows[0].field == "title"
    assert content_rows[0].ebay_value == "Seller Hub title"


# --------------------------------------------------------------------------- #
# Missing listings: flag, self-heal, grace-then-end
# --------------------------------------------------------------------------- #
def test_missing_listing_is_flagged_only_for_published_items(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    published = _seed(db_session, sku="SKU-0001", sequence=1, last_synced_at=utcnow())
    ended = _seed(
        db_session,
        sku="SKU-0002",
        sequence=2,
        status=ProductStatus.ENDED,
        offer_status=OfferStatus.ENDED,
        last_synced_at=utcnow(),
    )
    sold = _seed(
        db_session,
        sku="SKU-0003",
        sequence=3,
        status=ProductStatus.SOLD,
        offer_status=OfferStatus.SOLD,
        last_synced_at=utcnow(),
    )

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    listing = _listing_row(db_session, published)
    assert listing.missing_on_ebay_at is not None
    assert outcome.missing_listings == 1
    open_rows = _changes(
        db_session, published.id, kind=SyncChangeKind.LISTING_MISSING, open_only=True
    )
    assert len(open_rows) == 1
    for other in (ended, sold):
        other_listing = _listing_row(db_session, other)
        assert other_listing.missing_on_ebay_at is None
        assert _changes(db_session, other.id, kind=SyncChangeKind.LISTING_MISSING) == []


def test_missing_listing_self_heals_when_it_reappears(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", last_synced_at=utcnow())

    first = inventory_sync.sync_inventory(db_session, client, settings=settings)
    listing = _listing_row(db_session, product)
    assert first.missing_listings == 1
    assert listing.missing_on_ebay_at is not None

    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001")]

    healed = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert healed.missing_listings == 0
    assert healed.errors == ()
    assert listing.missing_on_ebay_at is None
    missing_rows = _changes(db_session, product.id, kind=SyncChangeKind.LISTING_MISSING)
    assert missing_rows[-1].resolution is SyncChangeResolution.AUTO_RESOLVED
    assert _changes(db_session, product.id, open_only=True) == []


def test_missing_listing_auto_ends_after_policy_grace(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        last_synced_at=utcnow(),
        ad_id="AD-1",
        ad_status=AdStatus.ACTIVE,
    )
    # Runtime setting (app_settings) governs the grace window, not the env default of 60 min.
    settings_service.set_value(
        db_session,
        settings_service.SYNC_POLICY_KEY,
        {"auto_pull_content": False, "auto_end_missing": True, "missing_grace_minutes": 0},
    )
    db_session.flush()

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.ENDED
    listing = _listing_row(db_session, product)
    assert listing.offer_status is OfferStatus.ENDED
    assert listing.missing_on_ebay_at is None
    assert product.ebay_listing_id is None
    assert product.previous_listing_id == "LISTING-OFFER-SKU-0001"
    assert listing.ad_id is None
    assert listing.ad_status is AdStatus.ENDED
    assert not inventory_service.refresh_pending(product, listing)
    assert outcome.missing_listings == 1
    missing_rows = _changes(db_session, product.id, kind=SyncChangeKind.LISTING_MISSING)
    assert missing_rows[-1].resolution is SyncChangeResolution.MARKED_ENDED
    assert _changes(db_session, product.id, open_only=True) == []
    status_rows = _changes(db_session, product.id, kind=SyncChangeKind.STATUS)
    assert status_rows[-1].ebay_value == "ENDED"


def test_missing_listing_stays_flagged_when_auto_end_is_off(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", last_synced_at=utcnow())
    settings_service.set_value(
        db_session,
        settings_service.SYNC_POLICY_KEY,
        {"auto_pull_content": False, "auto_end_missing": False, "missing_grace_minutes": 0},
    )
    db_session.flush()

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.PUBLISHED
    listing = _listing_row(db_session, product)
    assert listing.missing_on_ebay_at is not None
    assert outcome.missing_listings == 1
    open_rows = _changes(
        db_session, product.id, kind=SyncChangeKind.LISTING_MISSING, open_only=True
    )
    assert len(open_rows) == 1


def test_missing_listing_grace_is_not_elapsed_within_the_window(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(db_session, sku="SKU-0001", last_synced_at=utcnow())
    listing = _listing_row(db_session, product)
    listing.missing_on_ebay_at = utcnow() - timedelta(minutes=30)
    db_session.flush()

    inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert product.status is ProductStatus.PUBLISHED
    assert listing.missing_on_ebay_at is not None
    assert _listing_row(db_session, product).offer_status is OfferStatus.PUBLISHED


# --------------------------------------------------------------------------- #
# Resolver actions
# --------------------------------------------------------------------------- #
def _price_conflict(db_session: Session, fake: FakeEbay, settings: Settings, client: Any):
    product = _seed(
        db_session,
        sku="SKU-0001",
        price_cents=2_999,
        ancestor_price_cents=2_450,
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [_offer("SKU-0001", price="19.99")]
    inventory_sync.sync_inventory(db_session, client, settings=settings)
    change = _changes(
        db_session, product.id, kind=SyncChangeKind.PRICE, open_only=True
    )[0]
    return product, change


def test_resolver_pull_locally_updates_product_and_listing_ancestor(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product, change = _price_conflict(db_session, fake, settings, client)

    outcome = sync_changes.resolve_change(
        db_session, change.id, "PULL_LOCALLY", settings=settings
    )

    assert product.price_cents == 1_999
    assert _listing_row(db_session, product).price_cents == 1_999
    assert outcome.change.resolution is SyncChangeResolution.PULLED_LOCALLY
    assert outcome.change.resolved_at is not None
    assert outcome.ebay_calls == 0
    assert _changes(db_session, product.id, open_only=True) == []
    # The ancestor moved with the adopted value, so the next sync agrees.
    again = inventory_sync.sync_inventory(db_session, client, settings=settings)
    assert again.conflicts == 0


def test_resolver_pull_locally_updates_quantity_ancestor(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        quantity=3,
        ancestor_quantity=5,
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=7)]
    fake.all_offers = [_offer("SKU-0001")]
    inventory_sync.sync_inventory(db_session, client, settings=settings)
    change = _changes(
        db_session, product.id, kind=SyncChangeKind.QUANTITY, open_only=True
    )[0]

    sync_changes.resolve_change(db_session, change.id, "PULL_LOCALLY", settings=settings)

    assert product.quantity == 7
    assert _listing_row(db_session, product).quantity == 7
    assert change.resolution is SyncChangeResolution.PULLED_LOCALLY


def test_resolver_push_local_pushes_price_and_marks_pushed(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product, change = _price_conflict(db_session, fake, settings, client)

    outcome = sync_changes.resolve_change(
        db_session, change.id, "PUSH_LOCAL", settings=settings, client=client
    )

    assert outcome.ebay_calls == 1
    assert outcome.change.resolution is SyncChangeResolution.PUSHED_TO_EBAY
    assert outcome.change.resolved_at is not None
    assert _listing_row(db_session, product).price_cents == 2_999
    body = fake.price_quantity_requests[-1]
    offer = body["requests"][0]["offers"][0]
    assert offer["offerId"] == "OFFER-SKU-0001"
    assert offer["price"]["value"] == "29.99"
    assert "availableQuantity" not in offer


def test_resolver_push_local_pushes_quantity_to_the_item_and_the_offer(
    db_session, fake, sync_client
) -> None:
    """Pushing a quantity conflict rewrites **both** halves eBay keeps stock on.

    ``bulkUpdatePriceQuantity`` carries ``shipToLocationAvailability.quantity`` (the inventory
    item) *and* ``offers[].availableQuantity``. A push that wrote only one of them would leave
    the two disagreeing, and the next sync's ``min(item, offer)`` would quietly undo it.
    """
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        quantity=6,
        ancestor_quantity=1,
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [_item(product, quantity=3)]
    offer = _offer("SKU-0001")
    offer["availableQuantity"] = 3
    fake.all_offers = [offer]
    inventory_sync.sync_inventory(db_session, client, settings=settings)
    change = _changes(
        db_session, product.id, kind=SyncChangeKind.QUANTITY, open_only=True
    )[0]

    outcome = sync_changes.resolve_change(
        db_session, change.id, "PUSH_LOCAL", settings=settings, client=client
    )

    assert outcome.ebay_calls == 1
    assert outcome.change.resolution is SyncChangeResolution.PUSHED_TO_EBAY
    request = fake.price_quantity_requests[-1]["requests"][0]
    assert request["shipToLocationAvailability"] == {"quantity": 6}
    assert request["offers"][0]["offerId"] == "OFFER-SKU-0001"
    assert request["offers"][0]["availableQuantity"] == 6
    # eBay's own state moved with it, so the next run has nothing left to reconcile.
    assert fake.inventory_items[0]["availability"]["shipToLocationAvailability"] == {"quantity": 6}
    assert fake.all_offers[0]["availableQuantity"] == 6
    again = inventory_sync.sync_inventory(db_session, client, settings=settings)
    assert again.products_updated == 0
    assert again.conflicts == 0
    assert product.quantity == 6


def test_resolver_pull_locally_content_updates_field_and_recomputes_drift(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        title="Local title",
        description="Local description",
        last_synced_at=utcnow(),
    )
    fake.inventory_items = [
        _item(product, quantity=1, title="Seller Hub title", description="Changed on eBay")
    ]
    fake.all_offers = [_offer("SKU-0001")]
    inventory_sync.sync_inventory(db_session, client, settings=settings)
    listing = _listing_row(db_session, product)
    assert listing.drift_fields == ["title", "description"]

    title_change = next(
        row
        for row in _changes(
            db_session, product.id, kind=SyncChangeKind.CONTENT, open_only=True
        )
        if row.field == "title"
    )
    sync_changes.resolve_change(
        db_session, title_change.id, "PULL_LOCALLY", settings=settings
    )

    assert product.title == "Seller Hub title"
    assert product.description == "Local description"
    assert listing.drift_fields == ["description"]

    description_change = next(
        row
        for row in _changes(
            db_session, product.id, kind=SyncChangeKind.CONTENT, open_only=True
        )
        if row.field == "description"
    )
    sync_changes.resolve_change(
        db_session, description_change.id, "PULL_LOCALLY", settings=settings
    )

    assert product.description == "Changed on eBay"
    assert listing.drift_fields is None
    assert listing.drift_detected_at is None
    assert _changes(db_session, product.id, open_only=True) == []


def test_resolver_acknowledge_content_keeps_local_and_clears_drift(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session, sku="SKU-0001", title="Local title", last_synced_at=utcnow()
    )
    fake.inventory_items = [_item(product, quantity=1, title="Seller Hub title")]
    fake.all_offers = [_offer("SKU-0001")]
    inventory_sync.sync_inventory(db_session, client, settings=settings)
    change = _changes(
        db_session, product.id, kind=SyncChangeKind.CONTENT, open_only=True
    )[0]

    sync_changes.resolve_change(db_session, change.id, "ACKNOWLEDGE", settings=settings)

    assert product.title == "Local title"
    assert _listing_row(db_session, product).drift_fields is None
    assert change.resolution is SyncChangeResolution.ACKNOWLEDGED
    assert change.resolved_at is not None


def test_resolver_push_local_content_calls_two_ebay_calls(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session, sku="SKU-0001", title="Local title", last_synced_at=utcnow()
    )
    fake.inventory_items = [_item(product, quantity=1, title="Seller Hub title")]
    fake.all_offers = [_offer("SKU-0001")]
    inventory_sync.sync_inventory(db_session, client, settings=settings)
    change = _changes(
        db_session, product.id, kind=SyncChangeKind.CONTENT, open_only=True
    )[0]

    outcome = sync_changes.resolve_change(
        db_session, change.id, "PUSH_LOCAL", settings=settings, client=client
    )

    assert outcome.ebay_calls == 2
    assert len(fake.written_inventory_items) == 1
    assert len(fake.updated_offers) == 1
    assert outcome.change.resolution is SyncChangeResolution.PUSHED_TO_EBAY
    assert _listing_row(db_session, product).drift_fields is None


def test_resolver_mark_ended_ends_listing_and_cleans_ad_state(
    db_session, fake, sync_client
) -> None:
    settings, client = sync_client
    product = _seed(
        db_session,
        sku="SKU-0001",
        last_synced_at=utcnow(),
        ad_id="AD-1",
        ad_status=AdStatus.ACTIVE,
    )
    inventory_sync.sync_inventory(db_session, client, settings=settings)
    change = _changes(
        db_session, product.id, kind=SyncChangeKind.LISTING_MISSING, open_only=True
    )[0]

    outcome = sync_changes.resolve_change(
        db_session, change.id, "MARK_ENDED", settings=settings
    )

    listing = _listing_row(db_session, product)
    assert product.status is ProductStatus.ENDED
    assert listing.offer_status is OfferStatus.ENDED
    assert listing.missing_on_ebay_at is None
    assert product.ebay_listing_id is None
    assert product.previous_listing_id == "LISTING-OFFER-SKU-0001"
    assert listing.ad_id is None
    assert listing.ad_status is AdStatus.ENDED
    assert change.resolution is SyncChangeResolution.MARKED_ENDED
    assert outcome.ebay_calls == 0


def test_resolving_a_change_twice_is_a_conflict(db_session, fake, sync_client) -> None:
    settings, client = sync_client
    _product, change = _price_conflict(db_session, fake, settings, client)
    sync_changes.resolve_change(db_session, change.id, "ACKNOWLEDGE", settings=settings)

    with pytest.raises(ConflictError) as excinfo:
        sync_changes.resolve_change(db_session, change.id, "ACKNOWLEDGE", settings=settings)

    assert excinfo.value.code == "SYNC_CHANGE_NOT_OPEN"


# --------------------------------------------------------------------------- #
# Marketplace currency
# --------------------------------------------------------------------------- #
def test_gb_marketplace_sync_applies_gbp_currency(db_session, fake) -> None:
    settings = make_settings(ebay_marketplace_id="EBAY_GB", ebay_default_currency="GBP")
    client = make_client(fake, settings)
    product = _seed(db_session, sku="SKU-0001", currency="USD", last_synced_at=utcnow())
    fake.inventory_items = [_item(product, quantity=1)]
    fake.all_offers = [
        _offer("SKU-0001", price="19.99", currency="GBP", marketplace_id="EBAY_GB")
    ]

    outcome = inventory_sync.sync_inventory(db_session, client, settings=settings)

    assert outcome.marketplace_id == "EBAY_GB"
    assert product.price_cents == 1_999
    assert product.currency == "GBP"
    listing = _listing_row(db_session, product)
    assert listing.price_cents == 1_999
    assert listing.currency == "GBP"
    assert fake.offer_lookups == [{"sku": "SKU-0001", "marketplace_id": "EBAY_GB"}]
