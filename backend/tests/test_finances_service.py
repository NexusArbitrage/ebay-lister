"""Service tests for :mod:`app.services.finances_service` — sync, reconciliation, VAT, COGS.

The UK fixture in :mod:`ebay_factory` reconciles exactly: ``24.99 + 18.50 − 10.00 − 2.70 −
1.50 = 29.29`` with positive ``amount.value`` strings and ``bookingEntry: DEBIT`` on the
refund, label and non-sale charge. Every read after the sync must cost **0 eBay calls**.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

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
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ebay_factory import (
    FakeEbay,
    fee_line,
    make_client,
    make_settings,
    payout_row,
    sale_transaction,
    uk_payout_transactions,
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

    fake.transactions[0]["fees"] = [fee_line("FINAL_VALUE_FEE", "4.00")]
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

    assert b.gross_sales_cents == 4349  # 24.99 + 18.50
    assert b.refunds_cents == -1000
    assert b.shipping_labels_cents == -270
    assert b.other_charges_cents == -150
    assert b.transaction_total_cents == 2929
    assert b.selling_fees_cents == 617  # 3.20 + 0.30 + 2.37 + 0.30
    assert b.ad_fees_cents == 50
    assert b.other_fees_cents == 0
    assert b.total_fees_cents == 667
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
    assert view.gross_sales_cents == 4349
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

    # Net sales 4349 - 1000 = 3349; VAT-inclusive 20% => 3349 x 20 / 120 = 558.17 -> 558.
    assert b.vat_scheme == "STANDARD"
    assert b.seller_output_vat_cents == 558
    assert b.fee_input_vat_cents == 111  # 667 x 20/120
    assert b.realized_net_profit_cents == 2929 - 558 - 1100 == 1271


def test_flat_rate_and_margin_schemes_use_their_own_bases(db_session: Session) -> None:
    _seed_uk_cogs(db_session)
    _synced(db_session)

    _set_vat(db_session, vat_scheme="FLAT_RATE", flat_rate_pct=10.0)
    flat = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown
    assert flat.seller_output_vat_cents == 335  # 3349 x 10% = 334.90 -> 335
    assert flat.realized_net_profit_cents == 2929 - 335 - 1100 == 1494

    _set_vat(db_session, vat_scheme="MARGIN", vat_rate_pct=20.0)
    margin = finances_service.payout_detail(db_session, "PAYOUT-UK-1").view.breakdown
    # Margin = 3349 - 1100 = 2249; VAT = 2249 x 20/120 = 374.83 -> 375.
    assert margin.seller_output_vat_cents == 375
    assert margin.realized_net_profit_cents == 2929 - 375 - 1100 == 1454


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
    assert b.gross_sales_cents == 4349  # the USD 5.00 is NOT added to GBP gross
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
    # The transactions are untouched by a payout refresh.
    assert len(detail.transactions) == 5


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
    assert len(lines) == 6  # header + five movements
    refund = next(line for line in lines if "TX-REFUND-1" in line)
    assert ",-10.00,-1000," in refund
    sale = next(line for line in lines if "TX-SALE-1" in line)
    assert ",24.99,2499," in sale
    assert "FINAL_VALUE_FEE=320;FINAL_VALUE_FEE_FIXED_PER_ORDER=30;AD_FEE=50" in sale
    assert sale.endswith(",yes")
    assert all(line.endswith(",yes") for line in lines[1:])
    assert fake.finances_count() == 3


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
    assert finance_breakdown.seller_output_vat_cents(-500, scheme="STANDARD", **kwargs) == 0
    assert (
        finance_breakdown.fee_input_vat_cents(667, vat_rate_pct=20.0, fees_include_vat=False) == 0
    )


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

    assert breakdown.other_charges_cents == 1000
    assert breakdown.gross_sales_cents == 500
    assert breakdown.other_fees_cents == 125
    assert breakdown.ad_fees_cents == 75
    assert breakdown.selling_fees_cents == 300
    assert breakdown.total_fees_cents == 500
    assert breakdown.ebay_collected_tax_cents == 200
    assert breakdown.reconciled is True
    assert breakdown.realized_net_profit_cents == 1500 - 200 == 1300
    assert finances.__name__ == "app.services.ebay.finances"  # module import sanity
