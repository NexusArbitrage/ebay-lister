"""Vinted Phase 2A — cash-basis payout reconciliation, VAT summary and the balance bar.

Every test here is offline and local: the payout routes never take the Vinted client
dependency, and the bank CSV is parsed by :mod:`app.services.vinted.bank_csv` — nothing in this
module can reach Dotb (the suite runs with blank ``DOTB_API_TOKEN``).
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import pytest
from app.db.base import session_scope, utcnow
from app.db.enums import (
    ProductStatus,
    SkuStatus,
    VintedInvoiceDocType,
    VintedOrderLifecycle,
    VintedVatTreatment,
)
from app.models.product import Product
from app.models.sku import Sku
from app.models.vinted import VintedInvoice, VintedOrder, VintedPayout
from app.services import settings_service, vinted_service
from app.services.vinted import invoicing, payouts, vat_summary
from app.services.vinted.bank_csv import parse_bank_csv
from app.services.vinted.errors import (
    VintedBankCsvInvalidError,
    VintedPayoutDuplicateError,
    VintedPayoutOrderConflictError,
    VintedPayoutUnreconciledError,
    VintedVatSummaryCurrencyError,
)
from sqlalchemy import select

VINTED = "/api/v1/vinted"
FIXED_NOW = datetime(2026, 12, 21, 12, 0, 0)
PAYOUT_DAY = date(2026, 12, 21)

STATEMENT = (
    "Date,Description,Reference,Amount\n"
    "20/12/2026,FASTER PAYMENTS RECEIPT,,\"1,000.00\"\n"
    "21/12/2026,VINTED PAYOUT MANGO,VT-9001,\"38.00\"\n"
    "21/12/2026,COFFEE SHOP,,\"-4.50\"\n"
)


# --------------------------------------------------------------------------- #
# Local helpers (no Dotb client anywhere near this module)
# --------------------------------------------------------------------------- #
def _enable_invoicing(db, **overrides: Any) -> None:
    document = vinted_service.default_vinted_invoicing()
    document.update({"enabled": True, **overrides})
    settings_service.set_value(
        db,
        vinted_service.VINTED_INVOICING_KEY,
        document,
        description=vinted_service.VINTED_INVOICING_DESCRIPTION,
    )
    seller = vinted_service.default_seller_identity()
    seller.update(
        {
            "legal_name": "Test Seller Ltd",
            "address_line1": "1 High Street",
            "city": "London",
            "postal_code": "E1 6AN",
            "country_code": "GB",
            "vat_registered": True,
            "vat_number": "GB123456789",
            "place_of_registration": "GB",
        }
    )
    settings_service.set_value(
        db,
        vinted_service.SELLER_IDENTITY_KEY,
        seller,
        description=vinted_service.SELLER_IDENTITY_DESCRIPTION,
    )
    db.flush()


def _product_with_treatment(
    db, sku: str = "SKU-0001", *, sequence: int = 1, treatment: str | None = None
) -> int:
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=ProductStatus.PUBLISHED,
        title="Seeded product",
        description="A seeded product for the Vinted payout tests.",
        category_id="15687",
        price_cents=3500,
        quantity=1,
        cost_cents=1200,
        vat_treatment=VintedVatTreatment(treatment) if treatment else None,
    )
    db.add(product)
    db.flush()
    return int(product.id)


def _order(
    db,
    *,
    order_id: str,
    lifecycle: VintedOrderLifecycle = VintedOrderLifecycle.CLEARED_AVAILABLE,
    payout_cents: int | None = 3800,
    currency: str = "GBP",
    cleared_at: datetime | None = datetime(2026, 12, 18, 9, 0),
    refunded_at: datetime | None = None,
    items: list[dict[str, Any]] | None = None,
) -> VintedOrder:
    from app.models.vinted import VintedOrderItem

    now = utcnow()
    order = VintedOrder(
        dotb_order_id=order_id,
        title="Vinted sale",
        buyer_login="camille",
        lifecycle_state=lifecycle,
        order_date=datetime(2026, 12, 10, 9, 30),
        cleared_at=cleared_at,
        refunded_at=refunded_at,
        currency=currency,
        payout_cents=payout_cents,
        item_count=len(items or []),
        first_seen_at=now,
        last_synced_at=now,
    )
    db.add(order)
    db.flush()
    for spec in items or []:
        db.add(
            VintedOrderItem(
                order_id=order.id,
                dotb_order_item_id=spec["id"],
                title=spec.get("title", "Vinted item"),
                catalog_id=spec.get("catalog_id"),
                sku=spec.get("sku"),
                product_id=spec.get("product_id"),
                selling_price_cents=spec.get("price"),
                currency=currency,
                first_seen_at=now,
                last_synced_at=now,
            )
        )
    db.flush()
    return order


def _mixed_order(db, order_id: str) -> VintedOrder:
    """3500p standard + 1500p zero-rated, payout 3800p (a mixed-rate VAT document)."""
    standard_id = _product_with_treatment(db, "SKU-0001", sequence=1, treatment="STANDARD")
    zero_id = _product_with_treatment(db, "SKU-0002", sequence=2, treatment="ZERO")
    return _order(
        db,
        order_id=order_id,
        payout_cents=3800,
        items=[
            {
                "id": f"{order_id}-a",
                "sku": "SKU-0001",
                "product_id": standard_id,
                "price": 3500,
                "title": "Vintage denim jacket",
            },
            {
                "id": f"{order_id}-b",
                "sku": "SKU-0002",
                "product_id": zero_id,
                "price": 1500,
                "title": "Children's picture book",
            },
        ],
    )


def _eligible(order_id: str, payout_cents: int) -> payouts.EligibleOrder:
    return payouts.EligibleOrder(
        dotb_order_id=order_id,
        order_date=datetime(2026, 12, 10, 9, 30),
        cleared_at=datetime(2026, 12, 18, 9, 0),
        payout_cents=payout_cents,
        currency="GBP",
        lifecycle_state=VintedOrderLifecycle.CLEARED_AVAILABLE.value,
    )


# --------------------------------------------------------------------------- #
# The tolerant bank CSV reader
# --------------------------------------------------------------------------- #
def test_bank_csv_reads_dates_amounts_and_flags_vinted_lines() -> None:
    rows = parse_bank_csv(STATEMENT)

    assert [row.row_index for row in rows] == [2, 3]
    assert [(row.payout_date, row.amount_cents) for row in rows] == [
        (date(2026, 12, 20), 100000),
        (date(2026, 12, 21), 3800),
    ]
    assert [row.is_vinted_candidate for row in rows] == [False, True]
    assert rows[1].reference == "VT-9001"
    assert rows[1].currency == "GBP"


def test_bank_csv_handles_semicolons_european_amounts_and_credit_columns() -> None:
    european = (
        "Datum;Buchungstext;Betrag\n"
        "21.12.2026;Vinted Auszahlung;1.234,56\n"
        "22.12.2026;Miete;-500,00\n"
    )
    assert [(row.payout_date, row.amount_cents) for row in parse_bank_csv(european)] == [
        (date(2026, 12, 21), 123456)
    ]

    split = (
        "Date,Description,Paid Out,Paid In\n"
        "2026-12-21,MANGOPAY LTD,0.00,38.00\n"
        "2026-12-21,Rent,500.00,0.00\n"
    )
    assert [
        (row.amount_cents, row.is_vinted_candidate) for row in parse_bank_csv(split)
    ] == [(3800, True)]

    quoted = 'Date,Description,Amount\n2026-12-21,Vinted,"£1,234.56"\n'
    assert parse_bank_csv(quoted)[0].amount_cents == 123456

    parenthesis = "Date,Description,Amount\n2026-12-21,Vinted,£38.00\n"
    assert parse_bank_csv(parenthesis)[0].amount_cents == 3800


def test_bank_csv_reads_a_headerless_statement_and_drops_debits() -> None:
    headerless = "21/12/2026,Vinted payout,38.00\n21/12/2026,Refund,(12.34)\n"
    rows = parse_bank_csv(headerless)
    assert [(row.payout_date, row.amount_cents) for row in rows] == [
        (date(2026, 12, 21), 3800)
    ]
    assert rows[0].is_vinted_candidate is True

    with_header = "Date,Description,Amount\n2026-12-21,Refund,(12.34)\n"
    assert parse_bank_csv(with_header) == []


def test_bank_csv_refuses_empty_and_unreadable_input() -> None:
    with pytest.raises(VintedBankCsvInvalidError):
        parse_bank_csv("   ")
    with pytest.raises(VintedBankCsvInvalidError):
        parse_bank_csv("just,some,words\nno,numbers,here\n")


# --------------------------------------------------------------------------- #
# The match proposer (pure)
# --------------------------------------------------------------------------- #
def test_propose_match_is_exact_fifo_subset_and_unmatched() -> None:
    orders = [_eligible("a", 1000), _eligible("b", 1500), _eligible("c", 500)]

    exact = payouts.propose_match(orders, amount_cents=3000, currency="GBP")
    assert (exact.strategy, [o.dotb_order_id for o in exact.matched]) == (
        "EXACT",
        ["a", "b", "c"],
    )
    assert exact.reconciled and exact.difference_cents == 0
    assert (exact.eligible_count, exact.eligible_total_cents) == (3, 3000)

    fifo = payouts.propose_match(orders, amount_cents=2500, currency="GBP")
    assert (fifo.strategy, [o.dotb_order_id for o in fifo.matched]) == ("FIFO", ["a", "b"])

    # A prefix that overshoots falls through to the bounded subset search: b alone is exact.
    subset = payouts.propose_match(orders, amount_cents=1500, currency="GBP")
    assert (subset.strategy, [o.dotb_order_id for o in subset.matched]) == (
        "SUBSET_SUM",
        ["b"],
    )

    # A delayed order breaks the prefix, so the bounded subset search steps in.
    skipped = payouts.propose_match(
        [_eligible("big", 5000), _eligible("x", 1000), _eligible("y", 1500)],
        amount_cents=2500,
        currency="GBP",
    )
    assert (skipped.strategy, [o.dotb_order_id for o in skipped.matched]) == (
        "SUBSET_SUM",
        ["x", "y"],
    )

    unmatched = payouts.propose_match(orders, amount_cents=9999, currency="GBP")
    assert (unmatched.strategy, unmatched.matched) == ("UNMATCHED", ())
    assert unmatched.difference_cents == 9999 and not unmatched.reconciled

    # Adjustments reduce the target: 3000 − 500 of fees leaves 2500 to match.
    with_adjustment = payouts.propose_match(
        orders, amount_cents=3000, currency="GBP", adjustments_cents=500
    )
    assert [o.dotb_order_id for o in with_adjustment.matched] == ["a", "b"]
    assert with_adjustment.reconciled
    assert with_adjustment.adjustments_cents == 500


def test_subset_sum_is_bounded() -> None:
    many = [_eligible(f"o{index}", 100) for index in range(payouts.MAX_SUBSET_ORDERS + 1)]
    # 250 is neither a prefix (100, 200, 300…) nor reachable: 26 candidates is over the cap.
    bounded = payouts.propose_match(many, amount_cents=250, currency="GBP")
    assert (bounded.strategy, bounded.matched) == ("UNMATCHED", ())
    few = payouts.propose_match(many[:3], amount_cents=200, currency="GBP")
    assert few.strategy == "FIFO" and len(few.matched) == 2


# --------------------------------------------------------------------------- #
# Recording a withdrawal (local ledger)
# --------------------------------------------------------------------------- #
def test_record_withdrawal_batches_orders_and_stamps_the_tax_point(db_session) -> None:
    _enable_invoicing(db_session)
    order = _mixed_order(db_session, "order-1")
    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)
    assert invoice.tax_point_date is None and invoice.tax_point_source is None

    payout = payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3800,
        currency="GBP",
        dotb_order_ids=["order-1"],
        source=payouts.PAYOUT_SOURCE_MANUAL,
        bank_reference="VT-9001",
        now=FIXED_NOW,
    )
    db_session.commit()
    db_session.refresh(order)
    db_session.refresh(invoice)

    assert payout.source == "MANUAL"
    assert payout.payout_date == datetime(2026, 12, 21, 0, 0)
    assert (payout.allocated_orders_cents, payout.adjustments_cents) == (3800, 0)
    assert payout.difference_cents == 0 and payout.reconciled
    assert order.vinted_payout_id == payout.id
    assert order.withdrawn_at == datetime(2026, 12, 21, 0, 0)
    assert invoice.tax_point_date == datetime(2026, 12, 21, 0, 0)
    assert invoice.tax_point_source == payouts.TAX_POINT_SOURCE_PAYOUT


def test_an_invoice_issued_after_the_withdrawal_takes_its_tax_point(db_session) -> None:
    _enable_invoicing(db_session)
    order = _mixed_order(db_session, "order-late")
    order.withdrawn_at = datetime(2026, 12, 20, 0, 0)

    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)

    assert invoice.tax_point_date == datetime(2026, 12, 20, 0, 0)
    assert invoice.tax_point_source == payouts.TAX_POINT_SOURCE_PAYOUT


def test_adjustments_reconcile_a_withdrawal_and_an_unknown_type_becomes_other(db_session) -> None:
    order = _order(db_session, order_id="order-adj", payout_cents=3800)
    payout = payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3500,
        currency="GBP",
        dotb_order_ids=[order.dotb_order_id],
        adjustments=[
            payouts.AdjustmentSpec("PROMO_FEE", "Promo fee", -300),
            payouts.AdjustmentSpec("NOT_A_TYPE", "Mystery", 0),
        ],
    )
    db_session.commit()

    assert payout.adjustments_cents == -300
    assert payout.difference_cents == 0 and payout.reconciled
    assert [(a.adjustment_type, a.amount_cents) for a in payout.adjustments] == [
        ("PROMO_FEE", -300)
    ]


def test_record_payout_refuses_unreconciled_duplicate_and_conflicting_orders(
    db_session,
) -> None:
    _order(db_session, order_id="order-a", payout_cents=3800)
    _order(
        db_session,
        order_id="order-hold",
        lifecycle=VintedOrderLifecycle.DELIVERED_HOLD,
        payout_cents=1000,
        cleared_at=None,
    )
    _order(db_session, order_id="order-eur", payout_cents=2000, currency="EUR")

    with pytest.raises(VintedPayoutUnreconciledError):
        payouts.record_payout(
            db_session,
            payout_date=PAYOUT_DAY,
            amount_cents=3700,
            currency="GBP",
            dotb_order_ids=["order-a"],
        )
    payout = payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3800,
        currency="GBP",
        dotb_order_ids=["order-a"],
    )
    db_session.flush()

    with pytest.raises(VintedPayoutOrderConflictError) as withdrawn:
        payouts.record_payout(
            db_session,
            payout_date=PAYOUT_DAY,
            amount_cents=3800,
            currency="GBP",
            dotb_order_ids=["order-a"],
        )
    assert withdrawn.value.reason == "already_withdrawn"

    with pytest.raises(VintedPayoutOrderConflictError) as not_cleared:
        payouts.record_payout(
            db_session,
            payout_date=PAYOUT_DAY,
            amount_cents=1000,
            currency="GBP",
            dotb_order_ids=["order-hold"],
        )
    assert not_cleared.value.reason == "not_cleared"

    with pytest.raises(VintedPayoutOrderConflictError) as mismatch:
        payouts.record_payout(
            db_session,
            payout_date=PAYOUT_DAY,
            amount_cents=2000,
            currency="GBP",
            dotb_order_ids=["order-eur"],
        )
    assert mismatch.value.reason == "currency_mismatch"

    # An adjustment-only withdrawal is legal; the identical second call is a duplicate.
    payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=500,
        currency="GBP",
        adjustments=[payouts.AdjustmentSpec("OTHER", "Balance spend", 500)],
    )
    db_session.flush()
    with pytest.raises(VintedPayoutDuplicateError):
        payouts.record_payout(
            db_session,
            payout_date=PAYOUT_DAY,
            amount_cents=500,
            currency="GBP",
            adjustments=[payouts.AdjustmentSpec("OTHER", "Balance spend", 500)],
        )
    assert payout.id is not None


# --------------------------------------------------------------------------- #
# Bank CSV preview / import, export and the read routes (local ledger)
# --------------------------------------------------------------------------- #
CSV_38 = (
    "Date,Description,Reference,Amount\n"
    '21/12/2026,VINTED PAYOUT,VT-1,"38.00"\n'
    "21/12/2026,COFFEE,,\"-4.50\"\n"
)


def test_csv_preview_and_import_are_idempotent(db_session) -> None:
    from sqlalchemy import func

    _enable_invoicing(db_session)
    order = _mixed_order(db_session, "order-csv")
    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)

    preview = payouts.preview_bank_csv(db_session, CSV_38)
    assert preview.total_rows == 1
    assert preview.vinted_candidates == 1 and preview.selected_count == 1
    row = preview.rows[0]
    assert row.already_recorded is False and row.selected_by_default is True
    assert row.row.payout_date == date(2026, 12, 21)
    assert row.proposal.strategy == "EXACT"
    assert [o.dotb_order_id for o in row.proposal.matched] == ["order-csv"]
    assert db_session.scalar(select(func.count()).select_from(VintedPayout)) == 0

    outcome = payouts.import_bank_csv(db_session, CSV_38, now=FIXED_NOW)
    db_session.commit()
    assert len(outcome.imported) == 1 and outcome.skipped_existing == 0
    payout = outcome.imported[0]
    assert payout.source == "CSV" and payout.reconciled
    db_session.refresh(invoice)
    assert invoice.tax_point_date == datetime(2026, 12, 21, 0, 0)

    again = payouts.import_bank_csv(db_session, CSV_38, now=FIXED_NOW)
    assert again.imported == () and again.skipped_existing == 1
    after = payouts.preview_bank_csv(db_session, CSV_38)
    assert after.rows[0].already_recorded is True
    assert after.rows[0].selected_by_default is False


def test_csv_import_honours_explicit_orders_and_adjustments(db_session) -> None:
    _order(db_session, order_id="order-odd", payout_cents=3800)
    csv = "Date,Description,Reference,Amount\n21/12/2026,VINTED PAYOUT,VT-2,35.00\n"

    preview = payouts.preview_bank_csv(db_session, csv)
    assert preview.rows[0].proposal.strategy == "UNMATCHED"

    outcome = payouts.import_bank_csv(
        db_session,
        csv,
        [
            payouts.CsvImportSelection(
                row_index=2,
                dotb_order_ids=("order-odd",),
                adjustments=(payouts.AdjustmentSpec("PROMO_FEE", "Promo fee", -300),),
            )
        ],
        now=FIXED_NOW,
    )
    db_session.commit()
    assert len(outcome.imported) == 1
    payout = outcome.imported[0]
    assert (payout.allocated_orders_cents, payout.adjustments_cents) == (3800, -300)
    assert payout.difference_cents == 0 and payout.reconciled

    # The default import skips an unmatched line instead of recording an empty withdrawal.
    second = "Date,Description,Reference,Amount\n22/12/2026,VINTED PAYOUT,VT-3,99.00\n"
    skipped = payouts.import_bank_csv(db_session, second, now=FIXED_NOW)
    assert skipped.imported == () and skipped.skipped_unmatched == (2,)


def test_export_csv_lists_orders_adjustments_and_the_reconciliation_trailer(db_session) -> None:
    _order(db_session, order_id="order-exp", payout_cents=3800)
    payout = payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3500,
        currency="GBP",
        dotb_order_ids=["order-exp"],
        adjustments=[payouts.AdjustmentSpec("PROMO_FEE", "Promo fee", -300)],
    )
    db_session.commit()

    content = payouts.export_payout_csv(db_session, int(payout.id))
    lines = content.splitlines()
    assert lines[0].startswith("payout_id,payout_date,currency,line_type,reference")
    order_line = next(line for line in lines if ",ORDER," in line)
    adjustment_line = next(line for line in lines if ",ADJUSTMENT," in line)
    assert "order-exp" in order_line and "2026-12-21" in order_line
    assert "PROMO_FEE" in adjustment_line and "-3.00" in adjustment_line
    assert "RECONCILIATION,allocated_orders,38.00,3800" in lines
    assert "RECONCILIATION,adjustments,-3.00,-300" in lines
    assert "RECONCILIATION,payout_amount,35.00,3500" in lines
    assert "RECONCILIATION,difference,0.00,0" in lines
    assert "RECONCILIATION,reconciled,yes" in lines


def test_payout_list_and_detail_expose_adjustments_and_invoice_links(db_session) -> None:
    _enable_invoicing(db_session)
    order = _mixed_order(db_session, "order-detail")
    invoicing.issue_invoice(db_session, order, now=FIXED_NOW)
    payout = payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3500,
        currency="GBP",
        dotb_order_ids=["order-detail"],
        adjustments=[payouts.AdjustmentSpec("PROMO_FEE", "Promo fee", -300)],
    )
    db_session.commit()

    page = payouts.list_payouts(db_session)
    assert page.total == 1 and page.items[0].id == payout.id

    detail = payouts.get_payout(db_session, int(payout.id))
    assert [a.adjustment_type for a in detail.adjustments] == ["PROMO_FEE"]
    assert len(detail.orders) == 1
    view = detail.orders[0]
    assert view.order.dotb_order_id == "order-detail"
    assert view.invoice is not None and view.invoice.invoice_number == "VIN-0001"
    assert view.invoice.tax_point_source == payouts.TAX_POINT_SOURCE_PAYOUT


# --------------------------------------------------------------------------- #
# The cash-basis VAT summary
# --------------------------------------------------------------------------- #
def test_vat_summary_counts_only_withdrawn_documents_by_rate(db_session) -> None:
    _enable_invoicing(db_session)
    order = _mixed_order(db_session, "order-vat")
    invoicing.issue_invoice(db_session, order, now=FIXED_NOW)

    pending = vat_summary.summarise_vat(
        db_session, from_date=date(2026, 12, 1), to_date=date(2026, 12, 31)
    )
    assert pending.rows == ()
    assert pending.pending_tax_point == 1
    assert pending.uninvoiced_cleared == 0

    payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3800,
        currency="GBP",
        dotb_order_ids=["order-vat"],
    )
    db_session.commit()

    summary = vat_summary.summarise_vat(
        db_session, from_date=date(2026, 12, 1), to_date=date(2026, 12, 31)
    )
    assert summary.currency == "GBP"
    assert [
        (row.vat_rate, row.net_cents, row.vat_cents, row.gross_cents) for row in summary.rows
    ] == [("20", 2217, 443, 2660), ("0", 1140, 0, 1140)]
    assert (summary.net_cents, summary.vat_cents, summary.gross_cents) == (3357, 443, 3800)
    assert (summary.document_count, summary.invoice_count, summary.credit_note_count) == (1, 1, 0)
    assert summary.pending_tax_point == 0
    assert summary.currencies_available == ("GBP",)

    outside = vat_summary.summarise_vat(
        db_session, from_date=date(2027, 1, 1), to_date=date(2027, 1, 31)
    )
    assert outside.rows == () and outside.document_count == 0


def test_vat_summary_nets_a_credit_note_dated_by_the_refund(db_session) -> None:
    _enable_invoicing(db_session)
    order = _mixed_order(db_session, "order-ref")
    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)
    payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3800,
        currency="GBP",
        dotb_order_ids=["order-ref"],
    )
    order.lifecycle_state = VintedOrderLifecycle.RETURNED_REFUNDED
    order.refunded_at = datetime(2026, 12, 22, 15, 0)
    db_session.flush()
    credit = invoicing.issue_credit_note(
        db_session, invoice.invoice_number, now=datetime(2026, 12, 22, 16, 0)
    )
    db_session.commit()

    assert (credit.tax_point_date, credit.tax_point_source) == (
        datetime(2026, 12, 22, 0, 0),
        payouts.TAX_POINT_SOURCE_REFUND,
    )
    summary = vat_summary.summarise_vat(
        db_session, from_date=date(2026, 12, 1), to_date=date(2026, 12, 31)
    )
    assert (summary.document_count, summary.invoice_count, summary.credit_note_count) == (2, 1, 1)
    assert (summary.net_cents, summary.vat_cents, summary.gross_cents) == (0, 0, 0)
    assert summary.estimated_tax_points == 0


def test_a_credit_note_without_a_refund_date_is_flagged_as_an_estimated_tax_point(
    db_session,
) -> None:
    _enable_invoicing(db_session)
    order = _mixed_order(db_session, "order-est")
    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)
    credit = invoicing.issue_credit_note(db_session, invoice.invoice_number, now=FIXED_NOW)
    db_session.commit()

    assert (credit.tax_point_date, credit.tax_point_source) == (
        datetime(2026, 12, 21, 0, 0),
        payouts.TAX_POINT_SOURCE_ISSUED,
    )
    summary = vat_summary.summarise_vat(
        db_session, from_date=date(2026, 12, 1), to_date=date(2026, 12, 31)
    )
    assert summary.estimated_tax_points == 1
    assert summary.pending_tax_point == 1  # the un-withdrawn invoice is still pending


def test_vat_summary_refuses_to_sum_two_currencies(db_session) -> None:
    _enable_invoicing(db_session)
    gbp_order = _mixed_order(db_session, "order-gbp")
    invoicing.issue_invoice(db_session, gbp_order, now=FIXED_NOW)
    payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3800,
        currency="GBP",
        dotb_order_ids=["order-gbp"],
    )
    eur_order = _order(db_session, order_id="order-eur", payout_cents=2000, currency="EUR")
    db_session.add(
        VintedInvoice(
            order_id=eur_order.id,
            invoice_number="VIN-9001",
            doc_type=VintedInvoiceDocType.INVOICE,
            sequence_number=99,
            issued_at=FIXED_NOW,
            tax_point_date=datetime(2026, 12, 21, 0, 0),
            tax_point_source=payouts.TAX_POINT_SOURCE_PAYOUT,
            currency="EUR",
            net_cents=2000,
            vat_cents=0,
            gross_cents=2000,
            vat_rate="0",
        )
    )
    db_session.commit()

    with pytest.raises(VintedVatSummaryCurrencyError) as conflict:
        vat_summary.summarise_vat(
            db_session, from_date=date(2026, 12, 1), to_date=date(2026, 12, 31)
        )
    assert conflict.value.details["currencies"] == ["EUR", "GBP"]  # type: ignore[index]

    chosen = vat_summary.summarise_vat(
        db_session, from_date=date(2026, 12, 1), to_date=date(2026, 12, 31), currency="EUR"
    )
    assert chosen.currency == "EUR"
    assert (chosen.net_cents, chosen.vat_cents, chosen.gross_cents) == (2000, 0, 2000)
    assert chosen.currencies_available == ("EUR", "GBP")


# --------------------------------------------------------------------------- #
# The balance snapshot (VintedKpiBar)
# --------------------------------------------------------------------------- #
def test_balance_rows_bucket_by_lifecycle_and_currency(db_session) -> None:
    _order(
        db_session,
        order_id="order-transit",
        lifecycle=VintedOrderLifecycle.IN_TRANSIT,
        payout_cents=1000,
        cleared_at=None,
    )
    _order(
        db_session,
        order_id="order-hold",
        lifecycle=VintedOrderLifecycle.DELIVERED_HOLD,
        payout_cents=2000,
        cleared_at=None,
    )
    _order(db_session, order_id="order-cleared", payout_cents=3000)
    _order(db_session, order_id="order-open", payout_cents=700)
    _order(db_session, order_id="order-eur", payout_cents=4000, currency="EUR")
    payouts.record_payout(
        db_session,
        payout_date=PAYOUT_DAY,
        amount_cents=3000,
        currency="GBP",
        dotb_order_ids=["order-cleared"],
    )
    db_session.commit()

    rows = {row.currency: row for row in payouts.balance_rows(db_session)}
    gbp = rows["GBP"]
    assert (
        gbp.pending_in_transit_cents,
        gbp.pending_delivered_hold_cents,
        gbp.unbatched_cleared_cents,
        gbp.withdrawn_cents,
    ) == (1000, 2000, 700, 3000)
    assert (gbp.in_transit_orders, gbp.delivered_hold_orders, gbp.unbatched_cleared_orders) == (
        1,
        1,
        1,
    )
    assert rows["EUR"].unbatched_cleared_cents == 4000
    assert rows["EUR"].unbatched_cleared_orders == 1
    assert rows["EUR"].withdrawn_cents == 0


# --------------------------------------------------------------------------- #
# HTTP contract: /api/v1/vinted/payouts, vat-summary and balance (0 Dotb calls)
# --------------------------------------------------------------------------- #
def test_payout_routes_preview_record_list_detail_and_export(client) -> None:
    with session_scope() as db:
        _enable_invoicing(db)
        order = _mixed_order(db, "order-api")
        invoicing.issue_invoice(db, order, now=FIXED_NOW)

    balance = client.get(f"{VINTED}/balance").json()
    assert balance["currencies"][0]["currency"] == "GBP"
    assert balance["currencies"][0]["unbatched_cleared_cents"] == 3800

    preview = client.post(
        f"{VINTED}/payouts/match-preview",
        json={"payout_date": "2026-12-21", "amount_cents": 3800, "currency": "GBP"},
    )
    assert preview.status_code == 200, preview.text
    proposal = preview.json()["proposal"]
    assert proposal["strategy"] == "EXACT"
    assert [o["dotb_order_id"] for o in proposal["matched"]] == ["order-api"]
    assert [o["dotb_order_id"] for o in preview.json()["eligible"]] == ["order-api"]
    assert client.get(f"{VINTED}/payouts").json()["total"] == 0

    unreconciled = client.post(
        f"{VINTED}/payouts",
        json={
            "payout_date": "2026-12-21",
            "amount_cents": 3700,
            "currency": "GBP",
            "dotb_order_ids": ["order-api"],
        },
    )
    assert unreconciled.status_code == 409
    assert unreconciled.json()["error"]["code"] == "VINTED_PAYOUT_UNRECONCILED"

    created = client.post(
        f"{VINTED}/payouts",
        json={
            "payout_date": "2026-12-21",
            "amount_cents": 3800,
            "currency": "GBP",
            "dotb_order_ids": ["order-api"],
            "bank_reference": "VT-1",
        },
    )
    assert created.status_code == 200, created.text
    payout = created.json()
    assert payout["source"] == "MANUAL" and payout["reconciled"] is True
    assert payout["difference_cents"] == 0
    assert payout["orders"][0]["dotb_order_id"] == "order-api"
    assert payout["orders"][0]["invoice_number"] == "VIN-0001"
    assert payout["orders"][0]["tax_point_source"] == "PAYOUT"
    assert payout["orders"][0]["tax_point_date"].startswith("2026-12-21")

    listed = client.get(f"{VINTED}/payouts").json()
    assert listed["total"] == 1 and listed["items"][0]["id"] == payout["id"]

    detail = client.get(f"{VINTED}/payouts/{payout['id']}")
    assert detail.status_code == 200 and detail.json()["adjustments"] == []

    export = client.get(f"{VINTED}/payouts/{payout['id']}/export.csv")
    assert export.status_code == 200
    assert export.headers["content-type"].startswith("text/csv")
    assert 'attachment; filename="vinted-payout-' in export.headers["content-disposition"]
    assert "RECONCILIATION,reconciled,yes" in export.text

    again = client.post(
        f"{VINTED}/payouts",
        json={
            "payout_date": "2026-12-21",
            "amount_cents": 3800,
            "currency": "GBP",
            "dotb_order_ids": ["order-api"],
        },
    )
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "VINTED_PAYOUT_ORDER_CONFLICT"

    assert client.get(f"{VINTED}/payouts/99999").status_code == 404

    summary = client.get(
        f"{VINTED}/vat-summary", params={"from": "2026-12-01", "to": "2026-12-31"}
    ).json()
    assert summary["currency"] == "GBP"
    assert [row["vat_rate"] for row in summary["rows"]] == ["20", "0"]
    assert (summary["net_cents"], summary["vat_cents"], summary["gross_cents"]) == (3357, 443, 3800)
    assert summary["pending_tax_point"] == 0
    assert summary["currencies_available"] == ["GBP"]


def test_bank_csv_routes_preview_then_import(client) -> None:
    with session_scope() as db:
        _enable_invoicing(db)
        order = _mixed_order(db, "order-csv-api")
        invoicing.issue_invoice(db, order, now=FIXED_NOW)

    csv_text = (
        "Date,Description,Reference,Amount\n"
        "21/12/2026,VINTED PAYOUT,VT-7,38.00\n"
        "21/12/2026,COFFEE,,-4.50\n"
    )
    preview = client.post(f"{VINTED}/payouts/import/preview", json={"csv": csv_text})
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert (body["total_rows"], body["vinted_candidates"], body["selected_count"]) == (1, 1, 1)
    row = body["rows"][0]
    assert row["is_vinted_candidate"] is True and row["already_recorded"] is False
    assert row["proposal"]["strategy"] == "EXACT"
    assert client.get(f"{VINTED}/payouts").json()["total"] == 0

    imported = client.post(f"{VINTED}/payouts/import", json={"csv": csv_text})
    assert imported.status_code == 200, imported.text
    assert imported.json()["skipped_existing"] == 0
    payout = imported.json()["imported"][0]
    assert payout["source"] == "CSV" and payout["reconciled"] is True

    repeat = client.post(f"{VINTED}/payouts/import", json={"csv": csv_text})
    assert repeat.json()["imported"] == [] and repeat.json()["skipped_existing"] == 1

    # The one-click sweep: after the import the available-balance bucket is zero.
    balance = client.get(f"{VINTED}/balance").json()
    gbp = next(entry for entry in balance["currencies"] if entry["currency"] == "GBP")
    assert gbp["unbatched_cleared_cents"] == 0 and gbp["withdrawn_cents"] == 3800

    bad = client.post(f"{VINTED}/payouts/import/preview", json={"csv": "nonsense"})
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "VINTED_BANK_CSV_INVALID"
