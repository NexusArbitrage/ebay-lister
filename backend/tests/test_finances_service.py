"""Service tests for :mod:`app.services.finances_service` — sync, reconciliation, VAT, COGS.

The UK fixture in :mod:`ebay_factory` reconciles exactly: ``24.99 + 18.50 − 10.00 − 2.70 −
1.50 = 29.29`` with positive ``amount.value`` strings and ``bookingEntry: DEBIT`` on the
refund, label and non-sale charge. Every read after the sync must cost **0 eBay calls**.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from app.core.exceptions import NotFoundError, ValidationAppError
from app.db.enums import ProductStatus, SkuStatus
from app.models.dispatch import DispatchUnit
from app.models.finance import (
    EbayFinanceSyncRun,
    EbayFinanceTransaction,
    EbayPayout,
    EbayTransactionFee,
)
from app.models.product import Product
from app.models.sku import Sku
from app.services import finance_breakdown, finances_service, settings_service
from app.services.ebay import finances
from app.services.ebay.errors import FinancesMarketplaceUnsupportedError, FinancesScopeMissingError
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from ebay_factory import (
    COLLISION_PAYOUT_A_ID,
    COLLISION_PAYOUT_B_ID,
    PRODUCTION_PAYOUT_ID,
    RETURN_PAYOUT_ID,
    FakeEbay,
    credit_transaction,
    debit_transaction,
    fee_line,
    make_client,
    make_settings,
    payout_row,
    sale_transaction,
    uk_collision_payout_transactions,
    uk_collision_payouts,
    uk_payout_transactions,
    uk_production_payout_transactions,
    uk_return_payout_transactions,
)


def _settings(**overrides):
    values: dict[str, object] = {"ebay_marketplace_id": "EBAY_GB"}
    values.update(overrides)
    return make_settings(**values)


def _fake(**overrides) -> FakeEbay:
    values = {
        "payouts": [payout_row()],
        "transactions": uk_payout_transactions(),
    }
    values.update(overrides)
    return FakeEbay(**values)


def _client(fake: FakeEbay, settings=None):
    return make_client(fake, settings or _settings())


def _dispatch_unit(
    db: Session,
    *,
    order_id: str,
    sku: str,
    sequence: int,
    cost_cents: int | None,
    quantity: int = 1,
) -> None:
    """Seed one product + pick row so ``cogs_by_order`` can resolve ``order_id``."""
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=ProductStatus.PUBLISHED,
        title=f"Item {sku}",
        description="A described item for the finances tests.",
        category_id="15687",
        price_cents=2_499,
        quantity=1,
        cost_cents=cost_cents,
    )
    db.add(product)
    db.flush()
    db.add(
        DispatchUnit(
            product_id=product.id,
            sku_code=sku,
            ebay_order_id=order_id,
            marketplace_id="EBAY_GB",
            quantity=quantity,
        )
    )
    db.flush()


def _seed_uk_cogs(db: Session) -> None:
    """The two sale orders behind the UK fixture: 700 + (2 × 200) = 1100 pence of COGS."""
    _dispatch_unit(
        db, order_id="12-12345-67890", sku="SKU-0001", sequence=1, cost_cents=700, quantity=1
    )
    _dispatch_unit(
        db, order_id="12-12345-67891", sku="SKU-0002", sequence=2, cost_cents=200, quantity=2
    )


def _set_vat(db: Session, **changes: object) -> dict[str, object]:
    document = {**finances_service.default_vat_settings(), **changes}
    settings_service.set_value(
        db,
        finances_service.VAT_SETTINGS_KEY,
        document,
        description=finances_service.VAT_SETTINGS_DESCRIPTION,
    )
    db.flush()
    return document


# --------------------------------------------------------------------------- #
# Estimate + window
# --------------------------------------------------------------------------- #
def test_estimate_prices_a_sync_with_zero_calls(db_session: Session) -> None:
    fake = _fake()
    client = _client(fake)

    estimate = finances_service.estimate_sync(db_session, settings=_settings(), client=client)

    assert estimate.estimated_calls == finances_service.MIN_SYNC_CALLS == 3
    assert estimate.marketplace_id == "EBAY_GB"
    assert estimate.window_days == 90
    assert estimate.local_payouts == 0
    assert estimate.local_transactions == 0
    assert estimate.last_synced_at is None
    assert estimate.finances_scope is None  # reading never exchanges a token
    assert fake.finances_count() == 0
    assert client.tracker.requests == 0


def test_resolve_window_bounds_the_ask() -> None:
    now = datetime(2026, 12, 16, 12, 0, 0)
    start, end, days = finances_service.resolve_window(None, now=now)
    assert days == 90 and end == now and start == now - timedelta(days=90)

    with pytest.raises(ValidationAppError) as zero:
        finances_service.resolve_window(0)
    assert zero.value.code == "INVALID_SYNC_WINDOW"
    with pytest.raises(ValidationAppError):
        finances_service.resolve_window(finances_service.MAX_SYNC_WINDOW_DAYS + 1)


def test_an_unsupported_marketplace_is_refused_before_any_call(db_session: Session) -> None:
    fake = _fake()
    client = _client(fake)

    with pytest.raises(FinancesMarketplaceUnsupportedError):
        finances_service.run_sync(
            db_session, client, settings=_settings(ebay_marketplace_id="EBAY_PL")
        )

    assert fake.finances_count() == 0
    assert client.tracker.requests == 0


def test_a_known_missing_scope_refuses_before_spending_a_call(db_session: Session) -> None:
    fake = _fake(token_rejects_finances_scope=True)
    client = _client(fake)
    client.auth.token()  # proves the grant: core + marketing, no finances
    calls_before = client.tracker.api_calls

    with pytest.raises(FinancesScopeMissingError):
        finances_service.run_sync(db_session, client, settings=_settings())

    assert client.tracker.api_calls == calls_before
    assert fake.finances_count() == 0


# --------------------------------------------------------------------------- #
# Sync: upsert, fees, reconciliation, idempotency
# --------------------------------------------------------------------------- #
def test_run_sync_upserts_payouts_transactions_and_fees(db_session: Session) -> None:
    fake = _fake()
    client = _client(fake)

    result = finances_service.run_sync(db_session, client, settings=_settings())

    assert result.status == "COMPLETED"
    assert result.skipped is False
    assert result.ebay_calls == 3
    assert result.payouts_fetched == 1
    assert result.payouts_upserted == 1
    assert result.transactions_fetched == 5
    assert result.transactions_upserted == 5
    assert result.fees_recorded == 5
    assert result.reconciled_payouts == 1
    assert result.unreconciled_payouts == 0
    assert result.unmatched_transactions == 0
    assert result.funds_summary_fetched is True
    assert result.errors == []
    assert fake.finances_count() == 3

    payout = db_session.scalars(select(EbayPayout)).one()
    assert payout.payout_id == "PAYOUT-UK-1"
    assert payout.payout_status == "SUCCEEDED"
    assert payout.amount_cents == 2929
    assert payout.currency == "GBP"
    assert payout.bank_reference == "EBAY-REF-778812"
    assert payout.instrument_type == "BANK_TRANSFER"
    assert payout.instrument_last4 == "4412"
    assert payout.transaction_count == 5
    assert payout.marketplace_id == "EBAY_GB"

    transactions = {
        row.transaction_id: row
        for row in db_session.scalars(select(EbayFinanceTransaction))
    }
    assert transactions["TX-SALE-1"].amount_cents == 2499
    assert transactions["TX-SALE-1"].booking_entry == "CREDIT"
    assert transactions["TX-SALE-2"].amount_cents == 1850
    assert transactions["TX-REFUND-1"].amount_cents == -1000
    assert transactions["TX-REFUND-1"].booking_entry == "DEBIT"
    assert transactions["TX-LABEL-1"].amount_cents == -270
    assert transactions["TX-CHARGE-1"].amount_cents == -150
    assert transactions["TX-SALE-1"].order_id == "12-12345-67890"
    assert transactions["TX-SALE-1"].order_line_item_id == "LI-1"
    assert transactions["TX-SALE-1"].payout_id == "PAYOUT-UK-1"
    assert sum(row.amount_cents for row in transactions.values()) == payout.amount_cents == 2929

    sale_fees = [
        (fee.fee_type, fee.amount_cents, fee.line_item_id)
        for fee in transactions["TX-SALE-1"].fees
    ]
    assert sale_fees == [
        ("FINAL_VALUE_FEE", 320, "LI-1"),
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 30, "LI-1"),
        ("AD_FEE", 50, "LI-1"),
    ]
    assert transactions["TX-REFUND-1"].fees == []
    assert db_session.scalar(select(func.count()).select_from(EbayTransactionFee)) == 5

    run = db_session.scalars(select(EbayFinanceSyncRun)).one()
    assert run.status == "COMPLETED"
    assert run.ebay_calls == 3
    assert run.funds_summary["availableFunds"]["value"] == "412.37"
    assert run.funds_summary_fetched_at is not None


def test_a_second_run_replaces_fee_lines_instead_of_duplicating(db_session: Session) -> None:
    fake = _fake()
    client = _client(fake)
    settings = _settings()
    finances_service.run_sync(db_session, client, settings=settings)

    fake.transactions[0]["orderLineItems"][0]["marketplaceFees"] = [
        fee_line("FINAL_VALUE_FEE", "4.00")
    ]
    fake.transactions[0]["totalFeeAmount"] = {"value": "4.00", "currency": "GBP"}
    result = finances_service.run_sync(db_session, client, settings=settings, force=True)
    db_session.flush()

    assert result.status == "COMPLETED"
    assert db_session.scalar(select(func.count()).select_from(EbayPayout)) == 1
    assert db_session.scalar(select(func.count()).select_from(EbayFinanceTransaction)) == 5
    fee_rows = list(db_session.scalars(select(EbayTransactionFee)))
    assert len(fee_rows) == 3  # 1 for TX-SALE-1 + 2 for TX-SALE-2
    first = db_session.scalars(
        select(EbayFinanceTransaction).where(EbayFinanceTransaction.transaction_id == "TX-SALE-1")
    ).one()
    assert [(fee.fee_type, fee.amount_cents) for fee in first.fees] == [
        ("FINAL_VALUE_FEE", 400)
    ]


def test_a_repeat_run_without_force_is_skipped_with_zero_calls(db_session: Session) -> None:
    fake = _fake()
    client = _client(fake)
    settings = _settings()
    first = finances_service.run_sync(db_session, client, settings=settings)
    calls_after_first = client.tracker.api_calls

    skipped = finances_service.run_sync(
        db_session,
        client,
        settings=settings,
        now=(first.finished_at or datetime(2026, 12, 16)) + timedelta(seconds=10),
    )
    assert skipped.skipped is True
    assert skipped.ebay_calls == 0
    assert skipped.run_id == first.run_id
    assert client.tracker.api_calls == calls_after_first

    forced = finances_service.run_sync(
        db_session,
        client,
        settings=settings,
        force=True,
        now=(first.finished_at or datetime(2026, 12, 16)) + timedelta(days=1),
    )
    assert forced.skipped is False
    assert forced.ebay_calls == 3
    assert client.tracker.api_calls == calls_after_first + 3
    assert db_session.scalar(select(func.count()).select_from(EbayFinanceSyncRun)) == 2


def test_a_payout_that_does_not_sum_is_flagged_not_hidden(db_session: Session) -> None:
    fake = _fake(payouts=[payout_row(amount="31.00")])
    client = _client(fake)

    result = finances_service.run_sync(db_session, client, settings=_settings())

    assert result.reconciled_payouts == 0
    assert result.unreconciled_payouts == 1
    detail = finances_service.payout_detail(db_session, "PAYOUT-UK-1")
    breakdown = detail.view.breakdown
    assert breakdown.reconciled is False
    assert breakdown.difference_cents == -171  # 29.29 in, 31.00 out
    assert breakdown.transaction_total_cents == 2929
    assert any("difference" in warning for warning in breakdown.warnings)


def test_a_funds_summary_failure_is_recorded_but_does_not_lose_the_sync(
    db_session: Session,
) -> None:
    fake = _fake(funds_summary_failure_status=400)
    client = _client(fake)
    settings = _settings(ebay_max_retries=0)
    client = make_client(fake, settings)

    result = finances_service.run_sync(db_session, client, settings=settings)

    assert result.status == "COMPLETED_WITH_ERRORS"
    assert result.payouts_upserted == 1
    assert result.transactions_upserted == 5
    assert result.funds_summary_fetched is False
    assert any("Seller funds summary" in error for error in result.errors)
    assert finances_service.funds_summary(db_session).raw_present is False


def test_a_transaction_without_a_payout_counts_as_unmatched(db_session: Session) -> None:
    orphan = sale_transaction("TX-ORPHAN", order_id="12-00000-00001", payout_id=None)
    fake = _fake(transactions=[*uk_payout_transactions(), orphan])
    client = _client(fake)

    result = finances_service.run_sync(db_session, client, settings=_settings())

    assert result.transactions_fetched == 6
    assert result.unmatched_transactions == 1
    assert result.reconciled_payouts == 1


# --------------------------------------------------------------------------- #
# Duplicated transactionId: a shipping-label pair shares one eBay id
# --------------------------------------------------------------------------- #
def _collision_fake_overrides() -> dict[str, object]:
    """Payouts ``7818939487`` (£6.67 / 9 rows) and ``7824082255`` (£129.87 / 8 rows)."""
    return {
        "payouts": uk_collision_payouts(),
        "transactions": uk_collision_payout_transactions(),
    }


def _stored_transactions(db: Session) -> list[EbayFinanceTransaction]:
    return list(db.scalars(select(EbayFinanceTransaction).order_by(EbayFinanceTransaction.id)))


def _stored_pair(db: Session, transaction_id: str) -> list[EbayFinanceTransaction]:
    return sorted(
        (row for row in _stored_transactions(db) if row.transaction_id == transaction_id),
        key=lambda row: row.amount_cents,
    )


def test_a_shipping_label_pair_sharing_a_transaction_id_keeps_both_rows(
    db_session: Session,
) -> None:
    """``01-15395-60158`` and ``09-15391-63368``: the DEBIT and the TRANSFER credit both land."""
    fake, _client_, _settings_, result = _synced(db_session, **_collision_fake_overrides())

    assert result.status == "COMPLETED"
    assert result.payouts_fetched == 2
    assert result.payouts_upserted == 2
    assert result.transactions_fetched == 17
    assert result.transactions_upserted == 17
    assert fake.finances_count() == 3
    assert len(_stored_transactions(db_session)) == 17

    for transaction_id, payout_id, cents in (
        ("01-15395-60158", COLLISION_PAYOUT_A_ID, 269),
        ("09-15391-63368", COLLISION_PAYOUT_B_ID, 913),
    ):
        pair = _stored_pair(db_session, transaction_id)
        assert [
            (row.transaction_type, row.booking_entry, row.amount_cents, row.transaction_memo)
            for row in pair
        ] == [
            ("SHIPPING_LABEL", "DEBIT", -cents, "Shipping label purchased"),
            ("TRANSFER", "CREDIT", cents, "TRANSFER_FROM"),
        ]
        assert {row.payout_id for row in pair} == {payout_id}


def test_colliding_transaction_ids_reconcile_to_both_payout_amounts(
    db_session: Session,
) -> None:
    """Buying the label debits £2.69 / £9.13 and the TRANSFER credit brings it straight back."""
    _fake_, _client_, _settings_, result = _synced(db_session, **_collision_fake_overrides())

    assert result.reconciled_payouts == 2
    assert result.unreconciled_payouts == 0
    assert result.unmatched_transactions == 0

    expected = {
        COLLISION_PAYOUT_A_ID: (667, 9, "01-15395-60158"),
        COLLISION_PAYOUT_B_ID: (12987, 8, "09-15391-63368"),
    }
    for payout_id, (cents, count, pair_id) in expected.items():
        detail = finances_service.payout_detail(db_session, payout_id)
        b = detail.view.breakdown
        assert b.transaction_total_cents == cents
        assert b.payout_amount_cents == cents
        assert b.difference_cents == 0
        assert b.reconciled is True
        assert b.transaction_count == count == len(detail.transactions)
        assert detail.ebay_calls == 0
        stored = db_session.scalar(
            select(func.count())
            .select_from(EbayFinanceTransaction)
            .where(EbayFinanceTransaction.payout_id == payout_id)
        )
        assert int(stored or 0) == count
        assert sum(1 for tx in detail.transactions if tx.transaction_id == pair_id) == 2


def test_a_forced_resync_of_colliding_transactions_is_idempotent(db_session: Session) -> None:
    """A second sync over the same pair updates the 17 rows in place — never duplicates them."""
    fake = FakeEbay(**_collision_fake_overrides())
    client = _client(fake)
    first = finances_service.run_sync(db_session, client, settings=_settings())
    second = finances_service.run_sync(db_session, client, settings=_settings(), force=True)

    assert (first.transactions_upserted, second.transactions_upserted) == (17, 17)
    assert (first.reconciled_payouts, second.reconciled_payouts) == (2, 2)
    assert len(_stored_transactions(db_session)) == 17
    pair = _stored_pair(db_session, "01-15395-60158")
    assert [(row.transaction_type, row.amount_cents) for row in pair] == [
        ("SHIPPING_LABEL", -269),
        ("TRANSFER", 269),
    ]

    # The 1-call payout refresh re-parses the stored raw payloads: the pair must survive it.
    detail = finances_service.payout_detail(
        db_session, COLLISION_PAYOUT_A_ID, refresh=True, client=client, settings=_settings()
    )
    assert detail.ebay_calls == 1
    assert len(detail.transactions) == 9
    assert sum(1 for tx in detail.transactions if tx.transaction_id == "01-15395-60158") == 2
    assert len(_stored_transactions(db_session)) == 17


def test_a_transaction_without_a_booking_entry_stays_idempotent(db_session: Session) -> None:
    """A NULL ``booking_entry`` keys as ``""`` — no duplicate rows, no constraint failure."""
    payload = debit_transaction("SALE", "TX-NO-ENTRY", amount="4.00", payout_id="PAYOUT-NO-ENTRY")
    payload.pop("bookingEntry")
    fake = FakeEbay(
        payouts=[payout_row("PAYOUT-NO-ENTRY", amount="4.00", transaction_count=1)],
        transactions=[payload],
    )
    client = _client(fake)

    first = finances_service.run_sync(db_session, client, settings=_settings())
    second = finances_service.run_sync(db_session, client, settings=_settings(), force=True)

    rows = _stored_transactions(db_session)
    assert [(row.transaction_id, row.transaction_type, row.booking_entry) for row in rows] == [
        ("TX-NO-ENTRY", "SALE", None)
    ]
    assert rows[0].amount_cents == 400
    assert (first.transactions_upserted, second.transactions_upserted) == (1, 1)
    assert (first.reconciled_payouts, second.reconciled_payouts) == (1, 1)


def test_tx_natural_key_distinguishes_the_pair_and_keys_null_as_empty() -> None:
    debit = finances_service._tx_natural_key("01-15395-60158", "SHIPPING_LABEL", "DEBIT")
    credit = finances_service._tx_natural_key("01-15395-60158", "TRANSFER", "CREDIT")

    assert debit != credit
    assert debit == ("01-15395-60158", "SHIPPING_LABEL", "DEBIT")
    assert finances_service._tx_natural_key("TX-1", "SALE", None) == ("TX-1", "SALE", "")
    assert finances_service._tx_natural_key(" tx-1 ", "sale", None) == ("tx-1", "SALE", "")


# --------------------------------------------------------------------------- #
# Read side: breakdown, VAT, COGS, funds, detail, CSV (all 0 calls)
# --------------------------------------------------------------------------- #
def _synced(db: Session, *, settings=None, **fake_overrides):
    resolved = settings or _settings()
    fake = _fake(**fake_overrides)
    client = _client(fake, resolved)
    result = finances_service.run_sync(db, client, settings=resolved)
    return fake, client, resolved, result


def test_breakdown_buckets_the_uk_payout_and_matches_cogs(db_session: Session) -> None:
    _seed_uk_cogs(db_session)
    fake, _client_, _settings_, _ = _synced(db_session)
    calls_after_sync = fake.finances_count()

    detail = finances_service.payout_detail(db_session, "PAYOUT-UK-1")
    b = detail.view.breakdown

    # Buyer-paid gross: eBay's SALE amount is net of its fees, so fee lines are added back.
    assert b.gross_sales_cents == 5016  # (24.99 + 4.00) + (18.50 + 2.67)
    assert b.refunds_cents == -1000
    assert b.shipping_labels_cents == -270
    assert b.other_charges_cents == -150
    assert b.transaction_total_cents == 2929
    assert b.selling_fees_cents == 617  # 3.20 + 0.30 + 2.37 + 0.30
    assert b.ad_fees_cents == 50
    assert b.other_fees_cents == 0
    assert b.total_fees_cents == 667
    # The identity: gross − fees + other movements == the signed amounts' sum.
    assert (
        b.gross_sales_cents
        + b.refunds_cents
        - b.total_fees_cents
        + b.shipping_labels_cents
        + b.other_charges_cents
        == b.transaction_total_cents
    )
    assert b.reconciled is True and b.difference_cents == 0
    assert b.matched_cogs_cents == 1100
    assert b.cogs_matched_orders == 2
    assert b.missing_cogs_orders == ()
    assert b.profit_cogs_complete is True
    assert b.net_payout_after_shipping_cents == 2929
    assert b.vat_scheme == "NONE"
    assert b.seller_output_vat_cents == 0 and b.fee_input_vat_cents == 0
    assert b.realized_net_profit_cents == 2929 - 1100 == 1829
    assert b.currency_mismatch is False and b.currencies == ("GBP",)
    assert detail.ebay_calls == 0
    assert fake.finances_count() == calls_after_sync


def test_summary_renders_funds_and_totals_with_zero_calls(db_session: Session) -> None:
    _seed_uk_cogs(db_session)
    fake, _client_, settings, _ = _synced(db_session)
    calls_after_sync = fake.finances_count()

    view = finances_service.summary(
        db_session, settings=settings, days=90, now=datetime(2026, 12, 16, 0, 0, 0)
    )

    assert view.currency == "GBP"
    assert view.payouts_count == 1
    assert view.payout_total_cents == 2929
    assert view.gross_sales_cents == 5016
    assert view.refunds_cents == -1000
    assert view.shipping_labels_cents == -270
    assert view.total_fees_cents == 667
    assert view.reconciled_payouts == 1 and view.unreconciled_payouts == 0
    assert view.matched_cogs_cents == 1100
    assert view.missing_cogs_orders == 0
    assert view.profit_cogs_complete is True
    assert view.realized_net_profit_cents == 1829
    assert view.funds.available_cents == 41237
    assert view.funds.processing_cents == 2929
    assert view.funds.on_hold_cents == 500
    assert view.funds.currency == "GBP"
    assert view.funds.fetched_at is not None
    assert view.warnings == ()
    assert fake.finances_count() == calls_after_sync == 3


def test_list_payouts_filters_by_the_window_and_costs_nothing(db_session: Session) -> None:
    _seed_uk_cogs(db_session)
    fake, _client_, _settings_, _ = _synced(db_session)
    later = datetime(2026, 12, 16, 0, 0, 0)

    page = finances_service.list_payouts(db_session, days=90, now=later)
    assert page.total == 1
    assert page.items[0].payout.payout_id == "PAYOUT-UK-1"
    assert page.items[0].breakdown.realized_net_profit_cents == 1829

    narrow = finances_service.list_payouts(db_session, days=1, now=later)
    assert narrow.total == 0 and narrow.items == []
    assert fake.finances_count() == 3


def test_standard_vat_reduces_realized_profit(db_session: Session) -> None:
    _seed_uk_cogs(db_session)
    _set_vat(db_session, vat_scheme="STANDARD", vat_rate_pct=20.0)
    _synced(db_session)

    b = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown

    # Net sales 5016 - 1000 = 4016; VAT-inclusive 20% => 4016 x 20 / 120 = 669.33 -> 669.
    assert b.vat_scheme == "STANDARD"
    assert b.seller_output_vat_cents == 669
    assert b.fee_input_vat_cents == 111  # 667 x 20/120
    assert b.realized_net_profit_cents == 2929 - 669 - 1100 == 1160


def test_flat_rate_and_margin_schemes_use_their_own_bases(db_session: Session) -> None:
    _seed_uk_cogs(db_session)
    _synced(db_session)

    _set_vat(db_session, vat_scheme="FLAT_RATE", flat_rate_pct=10.0)
    flat = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown
    assert flat.seller_output_vat_cents == 402  # 4016 x 10% = 401.60 -> 402
    assert flat.realized_net_profit_cents == 2929 - 402 - 1100 == 1427

    _set_vat(db_session, vat_scheme="MARGIN", vat_rate_pct=20.0)
    margin = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown
    # Margin = 4016 - 1100 = 2916; VAT = 2916 x 20/120 = 486.00 -> 486.
    assert margin.seller_output_vat_cents == 486
    assert margin.realized_net_profit_cents == 2929 - 486 - 1100 == 1343


def test_missing_cogs_leaves_profit_unset_and_names_the_orders(db_session: Session) -> None:
    _synced(db_session)  # no dispatch units seeded

    b = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown
    assert b.matched_cogs_cents == 0
    assert b.profit_cogs_complete is False
    assert b.missing_cogs_orders == ("12-12345-67890", "12-12345-67891")
    assert b.realized_net_profit_cents is None
    assert any("COGS missing" in warning for warning in b.warnings)

    _dispatch_unit(
        db_session,
        order_id="12-12345-67890",
        sku="SKU-0001",
        sequence=1,
        cost_cents=700,
        quantity=1,
    )
    partial = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown
    assert partial.matched_cogs_cents == 700
    assert partial.missing_cogs_orders == ("12-12345-67891",)
    assert partial.realized_net_profit_cents is None


def test_a_foreign_currency_transaction_is_flagged_and_never_summed(
    db_session: Session,
) -> None:
    money = sale_transaction("TX-USD-1", order_id="12-99999-00001", amount="5.00", currency="USD")
    fake, _client_, _settings_, _ = _synced(
        db_session, transactions=[*uk_payout_transactions(), money]
    )

    b = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown
    assert b.currency_mismatch is True
    assert b.currencies == ("GBP", "USD")
    assert b.foreign_currency_transactions == 1
    assert b.gross_sales_cents == 5016  # the USD 5.00 is NOT added to GBP gross
    assert b.transaction_total_cents == 2929
    assert b.reconciled is False  # a mixed-currency payout is never called reconciled
    assert any("another currency" in warning for warning in b.warnings)


def test_payout_detail_refresh_spends_exactly_one_call(db_session: Session) -> None:
    fake, client, settings, _ = _synced(db_session)
    fake.payouts[0]["bankReference"] = "EBAY-REF-UPDATED"
    calls_before = fake.finances_count()

    detail = finances_service.payout_detail(
        db_session, "PAYOUT-UK-1", refresh=True, client=client, settings=settings
    )

    assert detail.refreshed is True
    assert detail.ebay_calls == 1
    assert fake.finances_count() == calls_before + 1
    assert fake.finances_requests[-1]["path"] == "/sell/finances/v1/payout/PAYOUT-UK-1"
    assert detail.view.payout.bank_reference == "EBAY-REF-UPDATED"
    # The transaction rows are re-parsed from their stored raw payloads — never re-fetched.
    assert len(detail.transactions) == 5
    assert fake.finances_requests[-1]["path"].startswith("/sell/finances/v1/payout/")


def test_unknown_payout_detail_and_csv_are_404s_with_no_calls(db_session: Session) -> None:
    fake, _client_, _settings_, _ = _synced(db_session)
    with pytest.raises(NotFoundError):
        finances_service.payout_detail(db_session, "PAYOUT-NOPE")
    with pytest.raises(NotFoundError):
        finances_service.export_csv(db_session, "PAYOUT-NOPE")
    assert fake.finances_count() == 3


def test_export_csv_carries_signed_amounts_and_fee_lines(db_session: Session) -> None:
    _seed_uk_cogs(db_session)
    fake, _client_, _settings_, _ = _synced(db_session)

    content = finances_service.export_csv(db_session, "PAYOUT-UK-1")
    lines = content.strip().splitlines()

    assert lines[0].startswith("payout_id,payout_date,currency,transaction_id")
    # header + five movements + blank separator + 11 proof rows + the reconciled flag
    assert len(lines) == 19
    assert lines[6] == ""
    refund = next(line for line in lines if "TX-REFUND-1" in line)
    assert ",-10.00,-1000," in refund
    sale = next(line for line in lines if "TX-SALE-1" in line)
    assert ",24.99,2499," in sale
    assert "FINAL_VALUE_FEE=320;FINAL_VALUE_FEE_FIXED_PER_ORDER=30;AD_FEE=50" in sale
    assert sale.endswith(",yes")
    assert lines[7:] == [
        "RECONCILIATION,gross_sales,50.16,5016",
        "RECONCILIATION,refunds,-10.00,-1000",
        "RECONCILIATION,selling_fees,6.17,617",
        "RECONCILIATION,promoted_listings_fees,0.50,50",
        "RECONCILIATION,other_fees,0.00,0",
        "RECONCILIATION,ebay_fees,-6.67,-667",
        "RECONCILIATION,shipping_labels,-2.70,-270",
        "RECONCILIATION,other_charges,-1.50,-150",
        "RECONCILIATION,transactions_total,29.29,2929",
        "RECONCILIATION,payout_amount,29.29,2929",
        "RECONCILIATION,difference,0.00,0",
        "RECONCILIATION,reconciled,yes",
    ]
    assert fake.finances_count() == 3


# --------------------------------------------------------------------------- #
# Production payload shape: ``orderLineItems[].marketplaceFees`` + net SALE amounts
# --------------------------------------------------------------------------- #
def _production_fake_overrides() -> dict[str, object]:
    """The production payout ``7901262943``: five movements summing to 97.55."""
    return {
        "payouts": [payout_row(PRODUCTION_PAYOUT_ID, amount="97.55")],
        "transactions": uk_production_payout_transactions(),
    }


def _sync_production(db: Session):
    return _synced(db, **_production_fake_overrides())


def test_production_payout_reconciles_with_buyer_paid_gross_fees_and_vat(
    db_session: Session,
) -> None:
    _set_vat(db_session, vat_scheme="STANDARD", vat_rate_pct=20.0)
    fake, _client_, _settings_, result = _sync_production(db_session)

    assert result.fees_recorded == 8  # 3 + 3 selling lines, one AD_FEE line per charge
    assert result.reconciled_payouts == 1
    assert result.unreconciled_payouts == 0
    assert fake.finances_count() == 3

    detail = finances_service.payout_detail(db_session, PRODUCTION_PAYOUT_ID)
    b = detail.view.breakdown

    assert b.gross_sales_cents == 12498  # (49.73 + 5.26) + (58.72 + 11.27)
    assert b.refunds_cents == 0
    assert b.shipping_labels_cents == -538
    assert b.other_charges_cents == 0  # an AD_FEE debit *is* its fee, not an other charge
    assert b.selling_fees_cents == 1653  # 526 + 1127
    assert b.ad_fees_cents == 552  # 132 + 420
    assert b.other_fees_cents == 0
    assert b.total_fees_cents == 2205
    assert b.transaction_total_cents == 9755
    assert b.payout_amount_cents == 9755
    assert b.reconciled is True and b.difference_cents == 0
    assert (
        b.gross_sales_cents
        + b.refunds_cents
        - b.total_fees_cents
        + b.shipping_labels_cents
        + b.other_charges_cents
        == b.transaction_total_cents
        == b.payout_amount_cents
    )
    assert b.seller_output_vat_cents == 2083  # 12498 x 20/120 = 2083.00
    assert b.fee_input_vat_cents == 368  # 2205 x 20/120 = 367.50 -> 368
    assert b.missing_cogs_orders == ("13-15578-21823", "19-15565-10956")
    assert b.realized_net_profit_cents is None
    assert detail.ebay_calls == 0

    by_id = {tx.transaction_id: tx for tx in detail.transactions}
    sale_a = [(f.fee_type, f.amount_cents, f.line_item_id) for f in by_id["TX-PROD-SALE-1"].fees]
    assert sale_a == [
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 48, "LI-PROD-1"),
        ("FINAL_VALUE_FEE", 455, "LI-PROD-1"),
        ("REGULATORY_OPERATING_FEE", 23, "LI-PROD-1"),
    ]
    sale_b = [(f.fee_type, f.amount_cents, f.line_item_id) for f in by_id["TX-PROD-SALE-2"].fees]
    assert sale_b == [
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 48, "LI-PROD-2"),
        ("FINAL_VALUE_FEE", 1050, "LI-PROD-2"),
        ("REGULATORY_OPERATING_FEE", 29, "LI-PROD-2"),
    ]
    # Promoted Listings: the fee is the charge itself, the order comes from ``references``.
    assert [(f.fee_type, f.amount_cents) for f in by_id["TX-PROD-AD-1"].fees] == [("AD_FEE", 132)]
    assert [(f.fee_type, f.amount_cents) for f in by_id["TX-PROD-AD-2"].fees] == [("AD_FEE", 420)]
    assert by_id["TX-PROD-AD-1"].order_id == "13-15578-21823"
    assert by_id["TX-PROD-AD-2"].order_id == "19-15565-10956"
    assert by_id["TX-PROD-SALE-1"].total_fee_basis_amount_cents == 5499
    assert by_id["TX-PROD-LABEL-1"].fees == []


def _source_payloads() -> list[dict[str, Any]]:
    """Three sales differing only in where the fee lines live."""
    line_sourced = sale_transaction(
        "TX-SRC-LINE",
        order_id="ORDER-LINE",
        amount="9.00",
        fees=[
            fee_line("FINAL_VALUE_FEE", "0.80"),
            fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.30"),
        ],
        payout_id="PAYOUT-FEES-SRC",
    )
    line_sourced["fees"] = [fee_line("STALE_TOP_LEVEL_FEE", "99.00")]  # must be ignored

    top_sourced = sale_transaction(
        "TX-SRC-TOP",
        order_id="ORDER-TOP",
        amount="9.00",
        fees=[fee_line("FINAL_VALUE_FEE", "1.00")],
        payout_id="PAYOUT-FEES-SRC",
    )
    top_sourced["marketplaceFees"] = top_sourced["orderLineItems"][0].pop("marketplaceFees")
    top_sourced["fees"] = [fee_line("STALE_TOP_LEVEL_FEE", "99.00")]

    legacy_sourced = sale_transaction(
        "TX-SRC-LEGACY",
        order_id="ORDER-LEGACY",
        amount="9.00",
        fees=[fee_line("FINAL_VALUE_FEE", "1.20")],
        payout_id="PAYOUT-FEES-SRC",
    )
    legacy_sourced["orderLineItems"][0].pop("marketplaceFees")
    legacy_sourced["fees"] = [fee_line("FINAL_VALUE_FEE", "1.20")]
    return [line_sourced, top_sourced, legacy_sourced]


def test_fee_line_sources_prefer_line_items_then_marketplace_fees_then_legacy_fees(
    db_session: Session,
) -> None:
    _synced(
        db_session,
        payouts=[payout_row("PAYOUT-FEES-SRC", amount="27.00")],
        transactions=_source_payloads(),
    )

    detail = finances_service.payout_detail(db_session, "PAYOUT-FEES-SRC")
    by_id = {tx.transaction_id: tx for tx in detail.transactions}
    line_fees = [(f.fee_type, f.amount_cents, f.line_item_id) for f in by_id["TX-SRC-LINE"].fees]
    assert line_fees == [
        ("FINAL_VALUE_FEE", 80, "LI-1"),
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 30, "LI-1"),
    ]
    top_fees = [(f.fee_type, f.amount_cents, f.line_item_id) for f in by_id["TX-SRC-TOP"].fees]
    assert top_fees == [("FINAL_VALUE_FEE", 100, "LI-1")]
    legacy_row = by_id["TX-SRC-LEGACY"]
    legacy_fees = [(f.fee_type, f.amount_cents, f.line_item_id) for f in legacy_row.fees]
    assert legacy_fees == [("FINAL_VALUE_FEE", 120, "LI-1")]

    b = detail.view.breakdown
    assert b.gross_sales_cents == 3030  # (9.00 + 1.10) + (9.00 + 1.00) + (9.00 + 1.20)
    assert b.selling_fees_cents == 330
    assert b.other_fees_cents == 0  # the decoy top-level fees[] never wins when a source exists
    assert b.total_fees_cents == 330
    assert b.transaction_total_cents == 2700
    assert b.reconciled is True and b.difference_cents == 0


def test_derived_fees_cover_aggregate_sales_and_fee_typed_non_sale_charges(
    db_session: Session,
) -> None:
    aggregate = sale_transaction(
        "TX-DERIVED-AGG", order_id="ORDER-AGG", amount="9.00", fees=[], payout_id="PAYOUT-DERIVED"
    )
    aggregate["totalFeeAmount"] = {"value": "1.50", "currency": "GBP"}
    aggregate["totalFeeBasisAmount"] = {"value": "10.50", "currency": "GBP"}
    ad_debit = debit_transaction(
        "NON_SALE_CHARGE",
        "TX-DERIVED-AD",
        amount="2.00",
        payout_id="PAYOUT-DERIVED",
        memo="Promoted Listings - General fee",
        fee_type="AD_FEE",
    )
    ad_credit = credit_transaction(
        "NON_SALE_CHARGE",
        "TX-DERIVED-CREDIT",
        amount="0.50",
        payout_id="PAYOUT-DERIVED",
        memo="Promoted Listings credit",
        fee_type="AD_FEE",
    )
    plain_charge = debit_transaction(
        "NON_SALE_CHARGE",
        "TX-DERIVED-PLAIN",
        amount="1.00",
        payout_id="PAYOUT-DERIVED",
        memo="Store subscription",
    )
    plain_credit = credit_transaction(
        "NON_SALE_CHARGE",
        "TX-DERIVED-CREDIT-PLAIN",
        amount="0.25",
        payout_id="PAYOUT-DERIVED",
        memo="Unlabelled non-sale credit",
    )

    _synced(
        db_session,
        payouts=[payout_row("PAYOUT-DERIVED", amount="6.75")],
        transactions=[aggregate, ad_debit, ad_credit, plain_charge, plain_credit],
    )

    detail = finances_service.payout_detail(db_session, "PAYOUT-DERIVED")
    by_id = {tx.transaction_id: tx for tx in detail.transactions}
    # The SALE's TOTAL_FEES aggregate is a charge even though the parent is a CREDIT movement.
    aggregate_fees = [
        (f.fee_type, f.amount_cents, f.booking_entry) for f in by_id["TX-DERIVED-AGG"].fees
    ]
    assert aggregate_fees == [("TOTAL_FEES", 150, None)]
    assert [
        (f.fee_type, f.amount_cents, f.booking_entry) for f in by_id["TX-DERIVED-AD"].fees
    ] == [("AD_FEE", 200, "DEBIT")]
    # A fee-typed NON_SALE_CHARGE credit *is* a fee credit — signed negative, not an other charge.
    assert [
        (f.fee_type, f.amount_cents, f.booking_entry) for f in by_id["TX-DERIVED-CREDIT"].fees
    ] == [("AD_FEE", 50, "CREDIT")]
    # Without a feeType, non-sale charges stay plain other charges in either direction.
    assert by_id["TX-DERIVED-PLAIN"].fees == []
    assert by_id["TX-DERIVED-CREDIT-PLAIN"].fees == []

    b = detail.view.breakdown
    assert b.gross_sales_cents == 1050  # 9.00 + the 1.50 totalFeeAmount
    assert b.selling_fees_cents == 150  # the aggregate TOTAL_FEES line is a selling fee
    assert b.ad_fees_cents == 150  # +2.00 charge - 0.50 credit
    assert b.total_fees_cents == 300
    assert b.other_charges_cents == -75  # -1.00 subscription + 0.25 credit, 0 for both AD rows
    assert b.transaction_total_cents == 675
    assert b.reconciled is True and b.difference_cents == 0
    assert (
        b.gross_sales_cents
        + b.refunds_cents
        - b.total_fees_cents
        + b.shipping_labels_cents
        + b.other_charges_cents
        == b.transaction_total_cents
    )


def _legacy_payloads() -> list[dict[str, Any]]:
    """Production movements as the old parser stored them: no line fees, no references."""
    payloads = uk_production_payout_transactions()
    for payload in payloads:
        if payload["transactionType"] == "SALE":
            for item in payload["orderLineItems"]:
                item.pop("marketplaceFees", None)
        if payload["transactionType"] == "NON_SALE_CHARGE":
            payload.pop("references", None)
    return payloads


def test_a_forced_resync_overwrites_fee_lines_and_order_ids_in_place(
    db_session: Session,
) -> None:
    fake = _fake(**_production_fake_overrides())
    fake.transactions = _legacy_payloads()
    client = _client(fake)
    settings = _settings()
    first = finances_service.run_sync(db_session, client, settings=settings)

    assert first.fees_recorded == 4  # two TOTAL_FEES aggregates + two derived AD_FEE lines
    stale = finances_service.payout_detail(db_session, PRODUCTION_PAYOUT_ID)
    stale_by_id = {tx.transaction_id: tx for tx in stale.transactions}
    assert [f.fee_type for f in stale_by_id["TX-PROD-SALE-1"].fees] == ["TOTAL_FEES"]
    assert stale_by_id["TX-PROD-SALE-1"].fees[0].booking_entry is None  # parent CREDIT never leaks
    assert stale_by_id["TX-PROD-AD-1"].order_id is None
    assert stale.view.breakdown.total_fees_cents == 2205  # money right, fee lines coarse
    assert stale.view.breakdown.reconciled is True

    fake.transactions[:] = uk_production_payout_transactions()
    second = finances_service.run_sync(db_session, client, settings=settings, force=True)

    assert second.fees_recorded == 8
    assert db_session.scalar(select(func.count()).select_from(EbayPayout)) == 1
    assert db_session.scalar(select(func.count()).select_from(EbayFinanceTransaction)) == 5
    assert db_session.scalar(select(func.count()).select_from(EbayTransactionFee)) == 8

    fresh = finances_service.payout_detail(db_session, PRODUCTION_PAYOUT_ID)
    fresh_by_id = {tx.transaction_id: tx for tx in fresh.transactions}
    assert [f.fee_type for f in fresh_by_id["TX-PROD-SALE-1"].fees] == [
        "FINAL_VALUE_FEE_FIXED_PER_ORDER",
        "FINAL_VALUE_FEE",
        "REGULATORY_OPERATING_FEE",
    ]
    assert fresh_by_id["TX-PROD-AD-1"].order_id == "13-15578-21823"
    assert fresh_by_id["TX-PROD-AD-2"].order_id == "19-15565-10956"
    b = fresh.view.breakdown
    assert (b.gross_sales_cents, b.total_fees_cents, b.transaction_total_cents) == (
        12498,
        2205,
        9755,
    )
    assert b.reconciled is True and b.difference_cents == 0


def test_refreshing_a_payout_reparses_stored_payloads_with_zero_extra_calls(
    db_session: Session,
) -> None:
    fake, client, settings, _ = _sync_production(db_session)
    calls_after_sync = fake.finances_count()

    # Simulate rows written by the old parser: no fee lines, no order link; raw is untouched.
    stale = db_session.scalars(
        select(EbayFinanceTransaction).where(
            EbayFinanceTransaction.transaction_id == "TX-PROD-AD-1"
        )
    ).one()
    db_session.execute(
        delete(EbayTransactionFee).where(EbayTransactionFee.finance_transaction_id == stale.id)
    )
    stale.order_id = None
    db_session.flush()
    db_session.expire_all()

    detail = finances_service.payout_detail(
        db_session, PRODUCTION_PAYOUT_ID, refresh=True, client=client, settings=settings
    )

    assert detail.refreshed is True
    assert detail.ebay_calls == 1
    assert fake.finances_count() == calls_after_sync + 1
    by_id = {tx.transaction_id: tx for tx in detail.transactions}
    assert len(by_id) == 5
    assert by_id["TX-PROD-AD-1"].order_id == "13-15578-21823"
    assert [(f.fee_type, f.amount_cents) for f in by_id["TX-PROD-AD-1"].fees] == [("AD_FEE", 132)]
    assert db_session.scalar(select(func.count()).select_from(EbayTransactionFee)) == 8
    b = detail.view.breakdown
    assert b.gross_sales_cents == 12498
    assert b.ad_fees_cents == 552 and b.total_fees_cents == 2205
    assert b.reconciled is True and b.difference_cents == 0


# --------------------------------------------------------------------------- #
# Production return payloads: fee credits, dispute reserve, Promoted Listings refund
# --------------------------------------------------------------------------- #
def _return_fake_overrides() -> dict[str, object]:
    """Return ``5335088752`` inside payout ``7876379503``: seven movements summing to 60.29."""
    return {
        "payouts": [payout_row(RETURN_PAYOUT_ID, amount="60.29", transaction_count=7)],
        "transactions": uk_return_payout_transactions(),
    }


def test_return_fee_credits_and_reserve_movements_reconcile_with_uk_vat(
    db_session: Session,
) -> None:
    _set_vat(db_session, vat_scheme="STANDARD", vat_rate_pct=20.0)
    fake, _client_, settings, result = _synced(db_session, **_return_fake_overrides())

    assert result.transactions_fetched == 7
    assert result.fees_recorded == 10  # 3 + 3 sale lines, 3 refund credits, 1 ad-fee credit
    assert result.reconciled_payouts == 1 and result.unreconciled_payouts == 0
    assert fake.finances_count() == 3

    detail = finances_service.payout_detail(db_session, RETURN_PAYOUT_ID)
    assert detail.ebay_calls == 0
    assert len(detail.transactions) == 7
    b = detail.view.breakdown

    assert b.gross_sales_cents == 12498
    assert b.refunds_cents == -7000  # -63.42 - 6.58 returned fees
    assert b.shipping_labels_cents == 0
    assert b.other_charges_cents == 1454  # -70 hold +70 release +14.54 transfer; ad credit nets 0
    assert b.selling_fees_cents == 995  # 1653 charged - 658 refunded
    assert b.ad_fees_cents == -72  # Promoted Listings fee credit
    assert b.other_fees_cents == 0
    assert b.total_fees_cents == 923
    assert b.transaction_total_cents == 6029
    assert b.payout_amount_cents == 6029
    assert (
        b.gross_sales_cents
        + b.refunds_cents
        - b.total_fees_cents
        + b.shipping_labels_cents
        + b.other_charges_cents
        == b.transaction_total_cents
        == b.payout_amount_cents
    )
    assert b.reconciled is True and b.difference_cents == 0
    # Net sales 12498 - 7000 = 5498; 5498 x 20/120 = 916.33 -> 916.
    assert b.seller_output_vat_cents == 916
    # 923 x 20/120 = 153.83 -> 154 (fee credits reduce the reclaimable VAT).
    assert b.fee_input_vat_cents == 154
    assert b.missing_cogs_orders == ("13-15578-21823", "19-15565-10956")
    assert b.realized_net_profit_cents is None

    by_id = {tx.transaction_id: tx for tx in detail.transactions}
    refund = by_id["RRP-6799528097-CCM_CHARGE"]
    assert (refund.transaction_type, refund.amount_cents, refund.booking_entry) == (
        "REFUND",
        -6342,
        "DEBIT",
    )
    assert refund.order_id == "16-15444-64513"
    assert [(f.fee_type, f.amount_cents, f.booking_entry) for f in refund.fees] == [
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 48, "CREDIT"),
        ("FINAL_VALUE_FEE", 580, "CREDIT"),
        ("REGULATORY_OPERATING_FEE", 30, "CREDIT"),
    ]
    ad_credit = by_id["FEE-10596668033_42"]
    assert ad_credit.amount_cents == 72
    assert ad_credit.order_id == "17-15290-78187"
    assert [(f.fee_type, f.amount_cents, f.booking_entry) for f in ad_credit.fees] == [
        ("AD_FEE", 72, "CREDIT")
    ]
    assert by_id["DISPUTE_HOLD-6797981302"].amount_cents == -7000
    assert by_id["DISPUTE_HOLD_REVERSE-6797981302-6693147398"].amount_cents == 7000
    assert by_id["REFUND_CHARGE-6765572418"].amount_cents == 1454
    for tx_id in (
        "DISPUTE_HOLD-6797981302",
        "DISPUTE_HOLD_REVERSE-6797981302-6693147398",
        "REFUND_CHARGE-6765572418",
    ):
        assert by_id[tx_id].fees == []

    summary = finances_service.summary(
        db_session, settings=settings, days=90, now=datetime(2026, 12, 16, 0, 0, 0)
    )
    assert summary.selling_fees_cents == 995
    assert summary.ad_fees_cents == -72
    assert summary.total_fees_cents == 923
    assert summary.seller_output_vat_cents == 916
    assert summary.fee_input_vat_cents == 154
    assert summary.reconciled_payouts == 1 and summary.unreconciled_payouts == 0
    assert fake.finances_count() == 3

    csv_lines = finances_service.export_csv(db_session, RETURN_PAYOUT_ID).splitlines()
    refund_csv = next(line for line in csv_lines if "RRP-6799528097-CCM_CHARGE" in line)
    assert ",-63.42,-6342,16-15444-64513,10086536516916,-6.58,-658," in refund_csv
    assert (
        "FINAL_VALUE_FEE_FIXED_PER_ORDER=-48;FINAL_VALUE_FEE=-580;REGULATORY_OPERATING_FEE=-30"
        in refund_csv
    )
    assert refund_csv.endswith(",yes")
    ad_csv = next(line for line in csv_lines if "FEE-10596668033_42" in line)
    assert ",0.72,72,17-15290-78187,,-0.72,-72,AD_FEE=-72,yes" in ad_csv
    assert "RECONCILIATION,selling_fees,9.95,995" in csv_lines
    assert "RECONCILIATION,promoted_listings_fees,-0.72,-72" in csv_lines
    assert "RECONCILIATION,other_fees,0.00,0" in csv_lines
    assert "RECONCILIATION,ebay_fees,-9.23,-923" in csv_lines
    assert "RECONCILIATION,other_charges,14.54,1454" in csv_lines
    assert "RECONCILIATION,transactions_total,60.29,6029" in csv_lines
    assert "RECONCILIATION,payout_amount,60.29,6029" in csv_lines
    assert "RECONCILIATION,difference,0.00,0" in csv_lines
    assert "RECONCILIATION,reconciled,yes" in csv_lines
    assert fake.finances_count() == 3


def test_refreshing_a_return_payout_restores_credit_fee_lines(db_session: Session) -> None:
    _set_vat(db_session, vat_scheme="STANDARD", vat_rate_pct=20.0)
    fake, client, settings, _ = _synced(db_session, **_return_fake_overrides())
    calls_after_sync = fake.finances_count()

    refund_id = db_session.scalar(
        select(EbayFinanceTransaction.id).where(
            EbayFinanceTransaction.transaction_id == "RRP-6799528097-CCM_CHARGE"
        )
    )
    ad_id = db_session.scalar(
        select(EbayFinanceTransaction.id).where(
            EbayFinanceTransaction.transaction_id == "FEE-10596668033_42"
        )
    )
    # Old-parser shape: refund fee lines with no booking entry, and no fee row for the credit.
    db_session.execute(
        update(EbayTransactionFee)
        .where(EbayTransactionFee.finance_transaction_id == refund_id)
        .values(booking_entry=None)
    )
    db_session.execute(
        delete(EbayTransactionFee).where(EbayTransactionFee.finance_transaction_id == ad_id)
    )
    db_session.flush()
    db_session.expire_all()

    stale = finances_service.payout_detail(db_session, RETURN_PAYOUT_ID)
    stale_b = stale.view.breakdown
    assert (stale_b.selling_fees_cents, stale_b.ad_fees_cents, stale_b.total_fees_cents) == (
        995,
        0,
        995,
    )
    assert stale_b.other_charges_cents == 1526  # the +0.72 ad credit has no fee row yet
    assert stale_b.fee_input_vat_cents == 166  # 995 x 20/120 = 165.83 -> 166
    assert stale.ebay_calls == 0
    stale_by_id = {tx.transaction_id: tx for tx in stale.transactions}
    assert stale_by_id["RRP-6799528097-CCM_CHARGE"].fees[0].booking_entry is None
    assert stale_by_id["FEE-10596668033_42"].fees == []

    detail = finances_service.payout_detail(
        db_session, RETURN_PAYOUT_ID, refresh=True, client=client, settings=settings
    )

    assert detail.refreshed is True
    assert detail.ebay_calls == 1
    assert fake.finances_count() == calls_after_sync + 1
    refreshed_by_id = {tx.transaction_id: tx for tx in detail.transactions}
    assert [
        (f.fee_type, f.amount_cents, f.booking_entry)
        for f in refreshed_by_id["RRP-6799528097-CCM_CHARGE"].fees
    ] == [
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 48, "CREDIT"),
        ("FINAL_VALUE_FEE", 580, "CREDIT"),
        ("REGULATORY_OPERATING_FEE", 30, "CREDIT"),
    ]
    assert [
        (f.fee_type, f.amount_cents, f.booking_entry)
        for f in refreshed_by_id["FEE-10596668033_42"].fees
    ] == [("AD_FEE", 72, "CREDIT")]
    assert db_session.scalar(select(func.count()).select_from(EbayTransactionFee)) == 10
    b = detail.view.breakdown
    assert (b.selling_fees_cents, b.ad_fees_cents, b.other_fees_cents, b.total_fees_cents) == (
        995,
        -72,
        0,
        923,
    )
    assert b.other_charges_cents == 1454
    assert b.fee_input_vat_cents == 154
    assert b.reconciled is True and b.difference_cents == 0


def test_a_forced_resync_repairs_return_fee_credit_signs_in_place(db_session: Session) -> None:
    _set_vat(db_session, vat_scheme="STANDARD", vat_rate_pct=20.0)
    fake = _fake(**_return_fake_overrides())
    client = _client(fake)
    settings = _settings()
    finances_service.run_sync(db_session, client, settings=settings)

    sale_ids = list(
        db_session.scalars(
            select(EbayFinanceTransaction.id).where(
                EbayFinanceTransaction.transaction_type == "SALE"
            )
        )
    )
    refund_id = db_session.scalar(
        select(EbayFinanceTransaction.id).where(
            EbayFinanceTransaction.transaction_id == "RRP-6799528097-CCM_CHARGE"
        )
    )
    ad_id = db_session.scalar(
        select(EbayFinanceTransaction.id).where(
            EbayFinanceTransaction.transaction_id == "FEE-10596668033_42"
        )
    )
    # Pre-fix corruption: SALE fees carry a CREDIT (they would flip negative), refund fees
    # have no booking entry, and the ad-fee credit row is missing altogether.
    db_session.execute(
        update(EbayTransactionFee)
        .where(EbayTransactionFee.finance_transaction_id.in_(sale_ids))
        .values(booking_entry="CREDIT")
    )
    db_session.execute(
        update(EbayTransactionFee)
        .where(EbayTransactionFee.finance_transaction_id == refund_id)
        .values(booking_entry=None)
    )
    db_session.execute(
        delete(EbayTransactionFee).where(EbayTransactionFee.finance_transaction_id == ad_id)
    )
    db_session.flush()
    db_session.expire_all()

    stale_b = finances_service.payout_detail(db_session, RETURN_PAYOUT_ID).view.breakdown
    assert stale_b.selling_fees_cents == -2311  # -1653 mis-signed sale fees -658 refund credits
    assert stale_b.ad_fees_cents == 0
    assert stale_b.total_fees_cents == -2311

    second = finances_service.run_sync(db_session, client, settings=settings, force=True)

    assert second.fees_recorded == 10
    assert db_session.scalar(select(func.count()).select_from(EbayPayout)) == 1
    assert db_session.scalar(select(func.count()).select_from(EbayFinanceTransaction)) == 7
    assert db_session.scalar(select(func.count()).select_from(EbayTransactionFee)) == 10

    fresh = finances_service.payout_detail(db_session, RETURN_PAYOUT_ID)
    fresh_by_id = {tx.transaction_id: tx for tx in fresh.transactions}
    assert [
        (f.fee_type, f.amount_cents, f.booking_entry) for f in fresh_by_id["TX-RET-SALE-1"].fees
    ] == [
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 48, None),
        ("FINAL_VALUE_FEE", 455, None),
        ("REGULATORY_OPERATING_FEE", 23, None),
    ]
    assert [
        (f.fee_type, f.amount_cents, f.booking_entry)
        for f in fresh_by_id["RRP-6799528097-CCM_CHARGE"].fees
    ] == [
        ("FINAL_VALUE_FEE_FIXED_PER_ORDER", 48, "CREDIT"),
        ("FINAL_VALUE_FEE", 580, "CREDIT"),
        ("REGULATORY_OPERATING_FEE", 30, "CREDIT"),
    ]
    assert [
        (f.fee_type, f.amount_cents, f.booking_entry)
        for f in fresh_by_id["FEE-10596668033_42"].fees
    ] == [("AD_FEE", 72, "CREDIT")]
    b = fresh.view.breakdown
    assert (
        b.gross_sales_cents,
        b.refunds_cents,
        b.shipping_labels_cents,
        b.selling_fees_cents,
        b.ad_fees_cents,
        b.other_fees_cents,
        b.total_fees_cents,
        b.other_charges_cents,
        b.transaction_total_cents,
    ) == (12498, -7000, 0, 995, -72, 0, 923, 1454, 6029)
    assert b.seller_output_vat_cents == 916
    assert b.fee_input_vat_cents == 154
    assert b.reconciled is True and b.difference_cents == 0


# --------------------------------------------------------------------------- #
# Pure helpers
# --------------------------------------------------------------------------- #
def test_signed_amount_cents_applies_booking_entry() -> None:
    amount = {"value": "12.34", "currency": "GBP"}
    assert finances_service.signed_amount_cents(amount, "CREDIT") == 1234
    assert finances_service.signed_amount_cents(amount, "DEBIT") == -1234
    assert finances_service.signed_amount_cents(amount, None) == 1234
    assert finances_service.signed_amount_cents({"value": "-4.50"}, None) == -450
    assert finances_service.signed_amount_cents({"value": "1.005"}, "CREDIT") == 101
    assert finances_service.parse_amount_cents({"value": "x"}) is None
    assert finances_service.parse_amount_cents(None) is None


def test_parse_ebay_datetime_normalises_to_naive_utc() -> None:
    assert finances_service.parse_ebay_datetime("2026-12-10T08:00:00.000Z") == datetime(
        2026, 12, 10, 8, 0, 0
    )
    assert finances_service.parse_ebay_datetime("2026-12-10T09:00:00+01:00") == datetime(
        2026, 12, 10, 8, 0, 0
    )
    assert finances_service.parse_ebay_datetime("not a date") is None
    assert finances_service.parse_ebay_datetime(None) is None


def test_vat_settings_normalisation_clamps_and_falls_back() -> None:
    stored = finances_service.normalise_vat_settings(
        {
            "vat_scheme": "standard",
            "vat_rate_pct": 150,
            "flat_rate_pct": -5,
            "ebay_fees_include_vat": "off",
        }
    )
    assert stored == {
        "vat_scheme": "STANDARD",
        "vat_rate_pct": 100.0,
        "flat_rate_pct": 0.0,
        "ebay_fees_include_vat": False,
    }
    assert finances_service.normalise_vat_settings({"vat_scheme": "BOGUS"})["vat_scheme"] == (
        "NONE"
    )
    assert finances_service.normalise_vat_settings(None) == (
        finances_service.default_vat_settings()
    )


def test_funds_summary_parses_both_amount_shapes_and_keeps_missing_as_none() -> None:
    nested = {
        "availableFunds": {
            "amount": {"value": "10.00", "currency": "GBP"},
            "fundsType": "AVAILABLE",
        },
        "onHoldFunds": [{"value": "2.50", "currency": "GBP"}],
    }
    parsed = finances_service.parse_funds_summary(nested, fetched_at=None)
    assert parsed.available_cents == 1000
    assert parsed.on_hold_cents == 250
    assert parsed.processing_cents is None  # absent is unknown, never 0.00
    assert parsed.currency == "GBP"
    empty = finances_service.parse_funds_summary({}, fetched_at=None)
    assert empty.available_cents is None and empty.raw_present is False


def test_vat_helpers_round_half_up() -> None:
    kwargs = {"vat_rate_pct": 20.0, "flat_rate_pct": 10.0, "matched_cogs_cents": 0}
    assert finance_breakdown.seller_output_vat_cents(0, scheme="STANDARD", **kwargs) == 0
    assert finance_breakdown.seller_output_vat_cents(1200, scheme="STANDARD", **kwargs) == 200
    assert finance_breakdown.seller_output_vat_cents(1201, scheme="STANDARD", **kwargs) == 200
    assert finance_breakdown.seller_output_vat_cents(5, scheme="STANDARD", **kwargs) == 1
    assert finance_breakdown.seller_output_vat_cents(1500, scheme="FLAT_RATE", **kwargs) == 150
    assert (
        finance_breakdown.seller_output_vat_cents(
            1000, scheme="MARGIN", vat_rate_pct=20.0, flat_rate_pct=10.0, matched_cogs_cents=600
        )
        == 67  # (1000 - 600) x 20/120 = 66.67 -> 67
    )
    assert (
        finance_breakdown.fee_input_vat_cents(667, vat_rate_pct=20.0, fees_include_vat=False) == 0
    )
    # Sign-preserving (never clamped): refund-only periods and net fee credits reverse VAT.
    assert finance_breakdown.seller_output_vat_cents(-500, scheme="STANDARD", **kwargs) == -83
    assert finance_breakdown.seller_output_vat_cents(-500, scheme="FLAT_RATE", **kwargs) == -50
    assert (
        finance_breakdown.seller_output_vat_cents(
            -1000, scheme="MARGIN", vat_rate_pct=20.0, flat_rate_pct=10.0, matched_cogs_cents=0
        )
        == -167  # -1000 x 20/120 = -166.67 -> -167
    )
    assert (
        finance_breakdown.fee_input_vat_cents(
            -667, vat_rate_pct=20.0, fees_include_vat=True
        )
        == -111
    )


def test_refund_only_payout_keeps_negative_fee_and_vat_signs() -> None:
    payout = SimpleNamespace(
        payout_id="PAYOUT-REFUND-ONLY",
        payout_status="SUCCEEDED",
        payout_date=None,
        amount_cents=-6342,
        currency="GBP",
    )
    refund_fees = (
        # One row with no booking entry proves the REFUND fallback still signs it as a credit.
        SimpleNamespace(
            fee_type="FINAL_VALUE_FEE_FIXED_PER_ORDER",
            amount_cents=48,
            currency="GBP",
            booking_entry=None,
        ),
        SimpleNamespace(
            fee_type="FINAL_VALUE_FEE", amount_cents=580, currency="GBP", booking_entry="CREDIT"
        ),
        SimpleNamespace(
            fee_type="REGULATORY_OPERATING_FEE",
            amount_cents=30,
            currency="GBP",
            booking_entry="CREDIT",
        ),
    )
    refund = SimpleNamespace(
        transaction_id="RRP-REFUND-ONLY",
        transaction_type="REFUND",
        booking_entry="DEBIT",
        amount_cents=-6342,
        currency="GBP",
        order_id="ORDER-RET",
        ebay_collected_tax_cents=None,
        fees=refund_fees,
    )

    breakdown = finance_breakdown.build_breakdown(
        payout,
        [refund],
        vat={"vat_scheme": "STANDARD", "vat_rate_pct": 20.0, "ebay_fees_include_vat": True},
        cogs_by_order={},
    )

    assert breakdown.refunds_cents == -7000  # -63.42 - 6.58 fee credits
    assert breakdown.selling_fees_cents == -658
    assert breakdown.total_fees_cents == -658
    assert breakdown.other_charges_cents == 0
    assert breakdown.transaction_total_cents == -6342
    assert breakdown.reconciled is True and breakdown.difference_cents == 0
    assert breakdown.seller_output_vat_cents == -1167  # -7000 x 20/120 = -1166.67
    assert breakdown.fee_input_vat_cents == -110  # -658 x 20/120 = -109.67
    assert breakdown.realized_net_profit_cents == -6342 - (-1167) == -5175


def test_unknown_fee_and_transaction_types_are_bucketed_not_dropped() -> None:
    payout = SimpleNamespace(
        payout_id="P",
        payout_status="SUCCEEDED",
        payout_date=None,
        amount_cents=1500,
        currency="GBP",
    )
    fees = (
        SimpleNamespace(fee_type="SOME_NEW_FEE", amount_cents=125, currency="GBP"),
        SimpleNamespace(fee_type="AD_FEE", amount_cents=75, currency="GBP"),
        SimpleNamespace(fee_type="FINAL_VALUE_FEE", amount_cents=300, currency="GBP"),
    )
    credit = SimpleNamespace(
        transaction_id="T1",
        transaction_type="CREDIT",
        booking_entry="CREDIT",
        amount_cents=1000,
        currency="GBP",
        order_id=None,
        ebay_collected_tax_cents=200,
        fees=fees,
    )
    sale = SimpleNamespace(
        transaction_id="T2",
        transaction_type="SALE",
        booking_entry="CREDIT",
        amount_cents=500,
        currency="GBP",
        order_id="ORDER-1",
        ebay_collected_tax_cents=None,
        fees=(),
    )

    breakdown = finance_breakdown.build_breakdown(
        payout,
        [credit, sale],
        vat={"vat_scheme": "NONE"},
        cogs_by_order={"ORDER-1": 200},
    )

    # The CREDIT's amount is net of its 500p of fee lines: movement = 1000 + 500.
    assert breakdown.other_charges_cents == 1500
    assert breakdown.gross_sales_cents == 500
    assert breakdown.other_fees_cents == 125
    assert breakdown.ad_fees_cents == 75
    assert breakdown.selling_fees_cents == 300
    assert breakdown.total_fees_cents == 500
    assert breakdown.ebay_collected_tax_cents == 200
    assert breakdown.transaction_total_cents == 1500
    assert (
        breakdown.gross_sales_cents
        + breakdown.refunds_cents
        - breakdown.total_fees_cents
        + breakdown.shipping_labels_cents
        + breakdown.other_charges_cents
        == breakdown.transaction_total_cents
    )
    assert breakdown.reconciled is True
    assert breakdown.realized_net_profit_cents == 1500 - 200 == 1300
    assert finances.__name__ == "app.services.ebay.finances"  # module import sanity
