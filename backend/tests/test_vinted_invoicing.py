"""Vinted Phase 1B invoicing: VAT resolution, payout apportionment, invoices, credit notes, PDFs.

Everything here is local — no test in this module lets a request reach Dotb: the invoicing
routes never take the Vinted client dependency, and the one sync test wires the fake
transport so the auto-issue runs after a real (fake-transport) sync.
"""

from __future__ import annotations

from datetime import datetime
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
from app.models.vinted import VintedInvoice, VintedOrder, VintedOrderItem, VintedSyncRun
from app.services import settings_service, vinted_service
from app.services.vinted import invoicing
from app.services.vinted.errors import (
    VintedCreditNoteExistsError,
    VintedCreditNoteNotAllowedError,
    VintedInvoicingDisabledError,
    VintedOrderInvoicedError,
    VintedOrderNotIssuableError,
    VintedVatReviewHoldError,
)
from app.services.vinted.sync import sync_vinted
from sqlalchemy import select

from vinted_factory import (
    ORDER_ID,
    ORDER_ID_2,
    FakeDotb,
    make_vinted_client,
    make_vinted_settings,
    order_payload,
)

VINTED = "/api/v1/vinted"

FIXED_NOW = datetime(2026, 12, 21, 12, 0, 0)


def _order(
    db,
    *,
    order_id: str = ORDER_ID,
    lifecycle: VintedOrderLifecycle = VintedOrderLifecycle.CLEARED_AVAILABLE,
    payout_cents: int | None = 2253,
    currency: str = "GBP",
    items: list[dict[str, Any]] | None = None,
    title: str = "Vintage denim jacket",
) -> VintedOrder:
    """Insert one mirrored order with its items (no Dotb involved)."""
    now = utcnow()
    order = VintedOrder(
        dotb_order_id=order_id,
        title=title,
        buyer_login="camille",
        buyer_name="Camille Martin",
        buyer_country_code="FR",
        ship_name="Camille Martin",
        ship_line1="12 rue de la Paix",
        ship_city="Paris",
        ship_postal_code="75001",
        ship_country_code="FR",
        lifecycle_state=lifecycle,
        order_date=datetime(2026, 12, 10, 9, 30),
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
                vat_treatment_override=spec.get("override"),
                first_seen_at=now,
                last_synced_at=now,
            )
        )
    db.flush()
    return order


def _invoicing_settings(db, **overrides: Any) -> invoicing.InvoicingSettings:
    document = vinted_service.default_vinted_invoicing()
    document.update(overrides)
    settings_service.set_value(
        db,
        vinted_service.VINTED_INVOICING_KEY,
        document,
        description=vinted_service.VINTED_INVOICING_DESCRIPTION,
    )
    db.flush()
    return invoicing.load_invoicing_settings(db)


def _seller(db, **overrides: Any) -> invoicing.SellerIdentity:
    document = vinted_service.default_seller_identity()
    document.update(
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
    document.update(overrides)
    settings_service.set_value(
        db,
        vinted_service.SELLER_IDENTITY_KEY,
        document,
        description=vinted_service.SELLER_IDENTITY_DESCRIPTION,
    )
    db.flush()
    return invoicing.load_seller_identity(db)


def _product_with_treatment(
    db, sku: str = "SKU-0001", *, sequence: int = 1, treatment: str | None = None
) -> int:
    """Insert a SKU + product in the caller's session, optionally stamping ``vat_treatment``."""
    sku_row = Sku(code=sku, prefix="SKU", sequence_number=sequence, status=SkuStatus.ASSIGNED)
    db.add(sku_row)
    db.flush()
    product = Product(
        sku_id=sku_row.id,
        sku_code=sku,
        status=ProductStatus.PUBLISHED,
        title="Seeded product",
        description="A seeded product for the Vinted invoicing tests.",
        category_id="15687",
        price_cents=3500,
        quantity=1,
        cost_cents=1200,
        vat_treatment=VintedVatTreatment(treatment) if treatment else None,
    )
    db.add(product)
    db.flush()
    return int(product.id)


def _mixed_bundle_order(db, *, order_id: str = ORDER_ID) -> VintedOrder:
    """3500p standard + 1500p zero-rated, payout 3800p (so VAT and zero share one document)."""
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


# --------------------------------------------------------------------------- #
# Pure money maths
# --------------------------------------------------------------------------- #
def test_apportion_payout_always_sums_exactly_and_stays_non_negative() -> None:
    """Largest-remainder allocation: exact total, no negative share, for either sign."""
    cases = [
        (2253, [3500]),
        (3800, [3500, 1500]),
        (100, [0, 0]),
        (0, [3500, 1500]),
        (1, [100, 100, 100]),
        (7, [100, 200, 200]),
        (5, [1, 1, 2]),
        (-2253, [3500]),
        (-10, [1, 1]),
        (-999, [333, 333, 334]),
    ]
    for payout, prices in cases:
        shares = invoicing.apportion_payout(payout, prices)
        assert sum(shares) == payout, (payout, prices, shares)
        if payout >= 0:
            assert all(share >= 0 for share in shares), (payout, prices, shares)
        else:
            assert all(share <= 0 for share in shares), (payout, prices, shares)
    # A sweep of awkward payouts over three unequal lines keeps the invariant.
    for payout in range(0, 400):
        shares = invoicing.apportion_payout(payout, [3500, 1500, 999])
        assert sum(shares) == payout
        assert min(shares) >= 0


def test_apportion_payout_tie_breaks_by_largest_price_then_lowest_index() -> None:
    # The whole payout lands on the single line.
    assert invoicing.apportion_payout(100, [3500]) == [100]
    # No prices at all: the lines weigh equally (1p to the first line, then the next…).
    assert invoicing.apportion_payout(3, [0, 0, 0]) == [1, 1, 1]
    # One leftover penny, equal weights: the lowest index takes it.
    assert invoicing.apportion_payout(1, [2, 2]) == [1, 0]
    # One leftover penny, unequal weights: the larger price takes it.
    assert invoicing.apportion_payout(1, [1, 4]) == [0, 1]
    # 7 over [100, 200, 200]: the two 200 lines tie on remainder, lowest index first.
    assert invoicing.apportion_payout(7, [100, 200, 200]) == [1, 3, 3]
    # Missing and negative prices weigh 0; with no price anywhere the split is equal.
    assert invoicing.apportion_payout(10, [None, -50]) == [5, 5]
    assert invoicing.apportion_payout(5, [None, 1000]) == [0, 5]


def test_split_vat_and_rate_labels() -> None:
    assert invoicing.split_vat(3500, 20.0) == (2917, 583)  # 583.33 rounds half-up to 583
    assert invoicing.split_vat(100, 20.0) == (83, 17)  # 16.67 -> 17
    assert invoicing.split_vat(2500, 17.5) == (2128, 372)  # 372.34 -> 372
    assert invoicing.split_vat(3500, 0.0) == (3500, 0)
    assert invoicing.split_vat(0, 20.0) == (0, 0)
    assert invoicing.split_vat(-1200, 20.0) == (-1000, -200)
    assert invoicing.format_rate_pct(20.0) == "20"
    assert invoicing.format_rate_pct(17.5) == "17.5"
    assert invoicing.format_rate_pct(5.0) == "5"
    assert invoicing.format_rate_pct(0.0) == "0"


def test_effective_rate_falls_back_to_twenty_for_a_registered_seller() -> None:
    seller = invoicing.normalise_seller_identity({"vat_registered": True})
    unregistered = invoicing.normalise_seller_identity({"vat_registered": False})
    seeded = invoicing.normalise_invoicing_settings({})  # vat_rate_pct 0.0
    reduced = invoicing.normalise_invoicing_settings({"vat_rate_pct": 5})
    assert seeded.vat_rate_pct == 0.0
    assert invoicing.effective_vat_rate_pct(seller, seeded) == 20.0
    assert invoicing.effective_vat_rate_pct(seller, reduced) == 5.0
    assert invoicing.effective_vat_rate_pct(unregistered, reduced) == 0.0


def test_resolve_vat_treatment_is_three_tier_and_fails_safe() -> None:
    zero_ids = (1234,)
    # Tier 1: the per-order override beats everything.
    assert (
        invoicing.resolve_vat_treatment(
            override="ZERO", product_treatment="STANDARD", catalog_id=None
        )
        is VintedVatTreatment.ZERO
    )
    # Tier 2: the linked product decides when there is no override.
    assert (
        invoicing.resolve_vat_treatment(
            override=None, product_treatment="ZERO", catalog_id=None
        )
        is VintedVatTreatment.ZERO
    )
    # Tier 3: a zero-rated catalog id decides for an unlinked/unclassified item.
    assert (
        invoicing.resolve_vat_treatment(catalog_id=1234, zero_rated_catalog_ids=zero_ids)
        is VintedVatTreatment.ZERO
    )
    # Fallback: standard; unknown values are *unset*, never a crash and never zero.
    assert invoicing.resolve_vat_treatment() is VintedVatTreatment.STANDARD
    assert (
        invoicing.resolve_vat_treatment(
            override="NOPE",
            product_treatment="???",
            catalog_id=1234,
            zero_rated_catalog_ids=zero_ids,
        )
        is VintedVatTreatment.ZERO
    )
    assert (
        invoicing.resolve_vat_treatment(override="nope", product_treatment="???")
        is VintedVatTreatment.STANDARD
    )
    assert invoicing.vat_treatment_from("zero") is VintedVatTreatment.ZERO
    assert invoicing.vat_treatment_from("") is None
    assert invoicing.vat_treatment_from(None) is None


def test_header_rate_is_mixed_only_when_both_treatments_are_present() -> None:
    seller = invoicing.normalise_seller_identity({"vat_registered": True})
    unregistered = invoicing.normalise_seller_identity({"vat_registered": False})
    standard = VintedVatTreatment.STANDARD
    zero = VintedVatTreatment.ZERO
    assert invoicing.header_vat_rate(seller, 20.0, [standard]) == "20"
    assert invoicing.header_vat_rate(seller, 20.0, [zero]) == "0"
    assert invoicing.header_vat_rate(seller, 20.0, [standard, zero]) == "MIXED"
    assert invoicing.header_vat_rate(seller, 5.0, [standard]) == "5"
    assert invoicing.header_vat_rate(unregistered, 0.0, [standard, zero]) == "0"


# --------------------------------------------------------------------------- #
# Issuing documents against the mirror
# --------------------------------------------------------------------------- #
def test_an_invoice_apportions_the_payout_and_snapshots_the_lines(db_session) -> None:
    _invoicing_settings(db_session, enabled=True)
    _seller(db_session)
    order = _mixed_bundle_order(db_session)

    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)
    db_session.commit()

    assert invoice.invoice_number == "VIN-0001"
    assert invoice.sequence_number == 1
    assert invoice.doc_type is VintedInvoiceDocType.INVOICE
    assert invoice.currency == "GBP"
    assert invoice.issued_at == FIXED_NOW
    # Cash Accounting: the tax point is the payment date (Phase 2), never the print date.
    assert invoice.tax_point_date is None
    assert (invoice.net_cents, invoice.vat_cents, invoice.gross_cents) == (3357, 443, 3800)
    assert invoice.gross_cents == order.payout_cents
    assert invoice.vat_rate == "MIXED"

    lines = invoice.lines or []
    assert [line["sku"] for line in lines] == ["SKU-0001", "SKU-0002"]
    assert [line["vat_treatment"] for line in lines] == ["STANDARD", "ZERO"]
    assert [line["vat_rate"] for line in lines] == ["20", "0"]
    assert [line["gross_cents"] for line in lines] == [2660, 1140]
    assert [line["apportioned_delta_cents"] for line in lines] == [-840, -360]
    assert [line["net_cents"] for line in lines] == [2217, 1140]
    assert [line["vat_cents"] for line in lines] == [443, 0]
    for line in lines:
        assert line["gross_cents"] == line["net_cents"] + line["vat_cents"]
    assert sum(line["gross_cents"] for line in lines) == order.payout_cents

    breakdown = invoice.vat_breakdown or []
    assert [row["vat_rate"] for row in breakdown] == ["20", "0"]
    assert [row["gross_cents"] for row in breakdown] == [2660, 1140]
    assert sum(row["vat_cents"] for row in breakdown) == invoice.vat_cents

    assert invoice.seller_snapshot["legal_name"] == "Test Seller Ltd"  # type: ignore[index]
    assert invoice.seller_snapshot["vat_number"] == "GB123456789"  # type: ignore[index]
    assert invoice.buyer_snapshot["dotb_order_id"] == ORDER_ID  # type: ignore[index]
    assert invoice.buyer_snapshot["buyer_login"] == "camille"  # type: ignore[index]
    assert invoicing.load_invoicing_settings(db_session).next_invoice_number == 2


def test_numbers_increment_and_a_credit_note_negates_the_snapshot(db_session) -> None:
    _invoicing_settings(db_session, enabled=True)
    _seller(db_session)
    first = _mixed_bundle_order(db_session)
    second = _order(
        db_session,
        order_id=ORDER_ID_2,
        payout_cents=2000,
        items=[
            {
                "id": "second-a",
                "sku": "SKU-0003",
                "product_id": _product_with_treatment(
                    db_session, "SKU-0003", sequence=3, treatment="STANDARD"
                ),
                "price": 2000,
            }
        ],
    )

    invoice_one = invoicing.issue_invoice(db_session, first, now=FIXED_NOW)
    invoice_two = invoicing.issue_invoice(db_session, second, now=FIXED_NOW)
    assert (invoice_one.invoice_number, invoice_two.invoice_number) == ("VIN-0001", "VIN-0002")
    assert (invoice_one.sequence_number, invoice_two.sequence_number) == (1, 2)

    credit = invoicing.issue_credit_note(db_session, "VIN-0001", now=FIXED_NOW)
    db_session.commit()
    assert credit.invoice_number == "VCN-0001"
    assert credit.doc_type is VintedInvoiceDocType.CREDIT_NOTE
    assert credit.related_invoice_id == invoice_one.id
    assert (credit.net_cents, credit.vat_cents, credit.gross_cents) == (-3357, -443, -3800)
    assert credit.gross_cents == credit.net_cents + credit.vat_cents
    assert credit.vat_rate == "MIXED"
    assert [line["gross_cents"] for line in credit.lines or []] == [-2660, -1140]
    assert [line["net_cents"] for line in credit.lines or []] == [-2217, -1140]
    assert [line["vat_cents"] for line in credit.lines or []] == [-443, 0]
    assert [line["apportioned_delta_cents"] for line in credit.lines or []] == [840, 360]
    assert [row["gross_cents"] for row in credit.vat_breakdown or []] == [-2660, -1140]
    assert invoicing.related_invoice_number(db_session, credit) == "VIN-0001"
    assert invoicing.load_invoicing_settings(db_session).next_credit_note_number == 2

    with pytest.raises(VintedCreditNoteExistsError):
        invoicing.issue_credit_note(db_session, "VIN-0001")
    with pytest.raises(VintedCreditNoteNotAllowedError):
        invoicing.issue_credit_note(db_session, "VCN-0001")


def test_a_credit_note_takes_its_tax_point_and_keeps_the_frozen_notes(db_session) -> None:
    """Phase 2A: the invoice waits for its payout; the credit note is dated at issue."""
    _invoicing_settings(db_session, enabled=True, notes="  Keep records for 6 years.  ")
    _seller(db_session)
    order = _mixed_bundle_order(db_session)

    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)
    assert invoice.tax_point_date is None
    assert invoice.tax_point_source is None
    assert invoice.notes == "Keep records for 6 years."

    # No refund date is mirrored on the order, so the credit note's tax point is the issue
    # moment (ISSUED) — the VAT summary flags it as an estimated tax point.
    credit = invoicing.issue_credit_note(db_session, "VIN-0001", now=FIXED_NOW)
    db_session.commit()
    assert credit.tax_point_date == datetime(2026, 12, 21, 0, 0)
    assert credit.tax_point_source == "ISSUED"
    assert credit.notes == "Keep records for 6 years."

    # A later settings edit never rewrites the issued documents' snapshots.
    _invoicing_settings(db_session, enabled=True, notes="Edited after issue")
    assert invoicing.get_invoice(db_session, "VIN-0001").notes == "Keep records for 6 years."
    assert invoicing.get_invoice(db_session, "VCN-0001").notes == "Keep records for 6 years."


def test_zero_rated_catalog_ids_release_an_unlinked_item(db_session) -> None:
    _invoicing_settings(db_session, enabled=True, zero_rated_catalog_ids=[1234, "bad", 1234])
    config = invoicing.load_invoicing_settings(db_session)
    assert config.zero_rated_catalog_ids == (1234,)
    _seller(db_session)
    order = _order(
        db_session,
        payout_cents=1500,
        items=[{"id": "book-a", "price": 1500, "catalog_id": 1234, "title": "Book"}],
    )

    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)

    assert invoice.vat_rate == "0"
    assert (invoice.net_cents, invoice.vat_cents, invoice.gross_cents) == (1500, 0, 1500)
    assert (invoice.lines or [])[0]["vat_treatment"] == "ZERO"


def test_an_unregistered_seller_charges_no_vat(db_session) -> None:
    _invoicing_settings(db_session, enabled=True)
    _seller(db_session, vat_registered=False)
    order = _mixed_bundle_order(db_session)

    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)

    assert invoice.vat_rate == "0"
    assert invoice.vat_cents == 0
    assert invoice.net_cents == invoice.gross_cents == 3800


def test_generate_skips_orders_that_are_not_ready_or_unclassifiable(db_session) -> None:
    _invoicing_settings(db_session, enabled=True)
    _seller(db_session)
    unlinked = _order(
        db_session,
        order_id="order-unlinked",
        payout_cents=1000,
        items=[{"id": "unlinked-a", "price": 1000, "catalog_id": 999}],
    )
    zero_items = _order(db_session, order_id="order-zero-items", payout_cents=800, items=[])
    _order(
        db_session,
        order_id="order-transit",
        lifecycle=VintedOrderLifecycle.IN_TRANSIT,
        payout_cents=500,
        items=[{"id": "transit-a", "price": 500, "override": "STANDARD"}],
    )
    _order(
        db_session,
        order_id="order-refunded",
        lifecycle=VintedOrderLifecycle.RETURNED_REFUNDED,
        payout_cents=500,
        items=[{"id": "refunded-a", "price": 500, "override": "STANDARD"}],
    )
    _order(
        db_session,
        order_id="order-no-payout",
        payout_cents=None,
        items=[{"id": "nopayout-a", "price": 500, "override": "STANDARD"}],
    )

    outcome = invoicing.generate_invoices(db_session, now=FIXED_NOW)
    assert outcome.invoices == ()
    reasons = {skip.dotb_order_id: skip.reason for skip in outcome.skipped}
    assert reasons == {
        "order-unlinked": invoicing.SKIP_VAT_REVIEW,
        "order-zero-items": invoicing.SKIP_NO_ITEMS,
        "order-transit": invoicing.SKIP_NOT_READY,
        "order-refunded": invoicing.SKIP_REFUNDED,
        "order-no-payout": invoicing.SKIP_PAYOUT_MISSING,
    }

    # ``include_unlinked`` releases the zero-item order only — as one whole-payout line.
    with_unlinked = invoicing.generate_invoices(
        db_session, include_unlinked=True, now=FIXED_NOW
    )
    assert [invoice.order_id for invoice in with_unlinked.invoices] == [zero_items.id]
    synthetic = with_unlinked.invoices[0]
    assert synthetic.gross_cents == 800
    assert (synthetic.lines or [])[0]["dotb_order_item_id"] is None
    assert (synthetic.lines or [])[0]["gross_cents"] == 800
    assert synthetic.vat_rate == "20"

    # The per-order override releases the unlinked order; issued orders are skipped next.
    invoicing.set_item_vat_treatment(
        db_session,
        dotb_order_id="order-unlinked",
        dotb_order_item_id="unlinked-a",
        treatment=VintedVatTreatment.ZERO,
    )
    second = invoicing.generate_invoices(db_session, now=FIXED_NOW)
    assert [invoice.order_id for invoice in second.invoices] == [unlinked.id]
    assert second.invoices[0].vat_rate == "0"
    assert second.invoices[0].vat_cents == 0
    already = {
        skip.dotb_order_id: skip.reason
        for skip in second.skipped
        if skip.reason == invoicing.SKIP_ALREADY_INVOICED
    }
    assert already == {"order-zero-items": invoicing.SKIP_ALREADY_INVOICED}


def test_issuing_one_order_raises_typed_409s_and_locks_the_override(db_session) -> None:
    _invoicing_settings(db_session, enabled=True)
    _seller(db_session)
    held = _order(
        db_session, payout_cents=1000, items=[{"id": "held-a", "price": 1000, "catalog_id": 5}]
    )
    refunded = _order(
        db_session,
        order_id="refunded-one",
        lifecycle=VintedOrderLifecycle.RETURNED_REFUNDED,
        payout_cents=1000,
        items=[{"id": "r-a", "price": 1000, "override": "STANDARD"}],
    )

    with pytest.raises(VintedVatReviewHoldError):
        invoicing.issue_invoice(db_session, held)
    with pytest.raises(VintedOrderNotIssuableError) as excinfo:
        invoicing.issue_invoice(db_session, refunded)
    assert excinfo.value.details["reason"] == invoicing.SKIP_REFUNDED

    invoicing.set_item_vat_treatment(
        db_session,
        dotb_order_id=held.dotb_order_id,
        dotb_order_item_id="held-a",
        treatment=VintedVatTreatment.STANDARD,
    )
    invoice = invoicing.issue_invoice(db_session, held, now=FIXED_NOW)
    assert invoice.gross_cents == 1000

    with pytest.raises(VintedOrderInvoicedError):
        invoicing.issue_invoice(db_session, held)
    with pytest.raises(VintedOrderInvoicedError):
        invoicing.set_item_vat_treatment(
            db_session,
            dotb_order_id=held.dotb_order_id,
            dotb_order_item_id="held-a",
            treatment=VintedVatTreatment.ZERO,
        )


def test_generate_refuses_while_the_invoicing_switch_is_off(db_session) -> None:
    _seller(db_session)
    _mixed_bundle_order(db_session)

    with pytest.raises(VintedInvoicingDisabledError):
        invoicing.generate_invoices(db_session)

    outcome = invoicing.generate_invoices(db_session, require_enabled=False, now=FIXED_NOW)
    assert len(outcome.invoices) == 1
    assert outcome.invoices[0].invoice_number == "VIN-0001"


@pytest.mark.parametrize(
    "lifecycle",
    [VintedOrderLifecycle.RETURNED_REFUNDED, VintedOrderLifecycle.CANCELLED],
)
def test_generate_auto_issues_one_linked_credit_note_for_a_refunded_order(
    db_session, lifecycle: VintedOrderLifecycle
) -> None:
    """An invoiced order that is later refunded/cancelled is credited once by the next run."""
    _invoicing_settings(db_session, enabled=True)
    _seller(db_session)
    order = _mixed_bundle_order(db_session)
    invoice = invoicing.issue_invoice(db_session, order, now=FIXED_NOW)
    assert invoice.notes is None  # a blank settings note stores NULL, not ""

    order.lifecycle_state = lifecycle
    db_session.flush()
    outcome = invoicing.generate_invoices(db_session, now=FIXED_NOW)
    assert outcome.invoices == ()
    assert outcome.skipped == ()
    assert [note.invoice_number for note in outcome.credit_notes] == ["VCN-0001"]
    credit = outcome.credit_notes[0]
    assert credit.doc_type is VintedInvoiceDocType.CREDIT_NOTE
    assert credit.order_id == order.id
    assert credit.related_invoice_id == invoice.id
    assert credit.tax_point_date == datetime(2026, 12, 21, 0, 0)
    assert credit.tax_point_source == "ISSUED"
    assert (credit.net_cents, credit.vat_cents, credit.gross_cents) == (-3357, -443, -3800)
    assert invoicing.related_invoice_number(db_session, credit) == "VIN-0001"

    # The next run neither issues a second credit note nor re-reports the order.
    again = invoicing.generate_invoices(db_session, now=FIXED_NOW)
    assert again.invoices == ()
    assert again.credit_notes == ()
    assert [(skip.dotb_order_id, skip.reason) for skip in again.skipped] == [
        (ORDER_ID, invoicing.SKIP_ALREADY_INVOICED)
    ]
    credits = db_session.scalars(
        select(VintedInvoice).where(VintedInvoice.doc_type == VintedInvoiceDocType.CREDIT_NOTE)
    ).all()
    assert [row.invoice_number for row in credits] == ["VCN-0001"]


# --------------------------------------------------------------------------- #
# The sync's opt-in auto-issue (0 extra Dotb calls)
# --------------------------------------------------------------------------- #
def _delivered_detail() -> dict[str, Any]:
    return order_payload(
        normalized_status="delivered",
        status="Delivered",
        transaction_user_status="delivered",
        status_updated_at="2026-12-19T09:30:00Z",
    )


def test_the_sync_auto_issues_when_enabled_and_reports_the_count(db_session) -> None:
    _invoicing_settings(
        db_session, enabled=True, auto_issue_on_sync=True, issue_on="DELIVERED_HOLD"
    )
    _seller(db_session)
    _product_with_treatment(db_session, "SKU-0001")
    detail = _delivered_detail()
    fake = FakeDotb(orders=[detail], order_details={ORDER_ID: detail})

    outcome = sync_vinted(
        db_session,
        make_vinted_client(fake, make_vinted_settings()),
        settings=make_vinted_settings(),
        now=datetime(2026, 12, 21, 12, 0, 0),
    )

    assert outcome.status == "COMPLETED"
    assert outcome.invoices_issued == 1
    assert outcome.dotb_calls == 4  # accounts + orders + refresh + events: invoicing is local
    run = db_session.scalar(select(VintedSyncRun).order_by(VintedSyncRun.id.desc()))
    assert run is not None and run.invoices_issued == 1
    invoice = db_session.scalar(select(VintedInvoice))
    assert invoice is not None
    assert invoice.invoice_number == "VIN-0001"
    assert invoice.gross_cents == 2253
    assert invoice.seller_snapshot["legal_name"] == "Test Seller Ltd"  # type: ignore[index]


def test_the_sync_never_auto_issues_without_the_switch(db_session) -> None:
    _invoicing_settings(db_session, enabled=True)  # auto_issue_on_sync stays False
    _product_with_treatment(db_session, "SKU-0001")
    detail = _delivered_detail()
    fake = FakeDotb(orders=[detail], order_details={ORDER_ID: detail})

    outcome = sync_vinted(
        db_session,
        make_vinted_client(fake, make_vinted_settings()),
        settings=make_vinted_settings(),
        now=datetime(2026, 12, 21, 12, 0, 0),
    )

    assert outcome.invoices_issued == 0
    assert db_session.scalar(select(VintedInvoice)) is None


def test_the_sync_auto_credits_a_refunded_invoiced_order(db_session) -> None:
    """The same opt-in run credits the invoice once the refund shows up; 0 extra Dotb calls."""
    _invoicing_settings(
        db_session, enabled=True, auto_issue_on_sync=True, issue_on="DELIVERED_HOLD"
    )
    _seller(db_session)
    _product_with_treatment(db_session, "SKU-0001")
    delivered = _delivered_detail()
    first_fake = FakeDotb(orders=[delivered], order_details={ORDER_ID: delivered})

    first = sync_vinted(
        db_session,
        make_vinted_client(first_fake, make_vinted_settings()),
        settings=make_vinted_settings(),
        now=datetime(2026, 12, 21, 12, 0, 0),
    )
    assert (first.invoices_issued, first.credit_notes_issued) == (1, 0)

    refunded = order_payload(
        normalized_status="returning",
        status="Returning",
        transaction_user_status="refunded",
        status_updated_at="2026-12-20T09:30:00Z",
    )
    second_fake = FakeDotb(orders=[refunded], order_details={ORDER_ID: refunded})
    second = sync_vinted(
        db_session,
        make_vinted_client(second_fake, make_vinted_settings()),
        settings=make_vinted_settings(),
        now=datetime(2026, 12, 21, 13, 0, 0),
    )

    assert second.status == "COMPLETED"
    assert (second.invoices_issued, second.credit_notes_issued) == (0, 1)
    assert second.dotb_calls == 4  # accounts + orders + refresh + events; crediting is local
    run = db_session.scalar(select(VintedSyncRun).order_by(VintedSyncRun.id.desc()))
    assert run is not None
    assert (run.invoices_issued, run.credit_notes_issued) == (0, 1)
    documents = db_session.scalars(select(VintedInvoice).order_by(VintedInvoice.id)).all()
    assert [(row.invoice_number, row.doc_type) for row in documents] == [
        ("VIN-0001", VintedInvoiceDocType.INVOICE),
        ("VCN-0001", VintedInvoiceDocType.CREDIT_NOTE),
    ]
    assert documents[1].related_invoice_id == documents[0].id
    assert documents[1].gross_cents == -documents[0].gross_cents


# --------------------------------------------------------------------------- #
# HTTP contract: /api/v1/vinted/invoices and the VAT override PATCH (0 Dotb calls)
# --------------------------------------------------------------------------- #
def _seed_api_mirror(*, enabled: bool = True, notes: str = "") -> dict[str, int]:
    """Seed the settings, a seller identity and one mixed-rate order for the API tests."""
    with session_scope() as db:
        standard_id = _product_with_treatment(db, "SKU-0001", sequence=1, treatment="STANDARD")
        zero_id = _product_with_treatment(db, "SKU-0002", sequence=2, treatment="ZERO")
        document = vinted_service.default_vinted_invoicing()
        document.update({"enabled": enabled, "notes": notes})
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
        _order(
            db,
            payout_cents=3800,
            items=[
                {
                    "id": f"{ORDER_ID}-a",
                    "sku": "SKU-0001",
                    "product_id": standard_id,
                    "price": 3500,
                    "title": "Vintage denim jacket",
                },
                {
                    "id": f"{ORDER_ID}-b",
                    "sku": "SKU-0002",
                    "product_id": zero_id,
                    "price": 1500,
                    "title": "Children's picture book",
                },
            ],
        )
    return {"standard_id": standard_id, "zero_id": zero_id}


def test_invoice_routes_issue_list_pdf_and_credit_end_to_end(client) -> None:
    notes = "Goods sold under UK VAT Cash Accounting."
    _seed_api_mirror(notes=notes)
    assert client.get(f"{VINTED}/invoices").json()["total"] == 0

    generated = client.post(f"{VINTED}/invoices/generate", json={})
    assert generated.status_code == 200, generated.text
    body = generated.json()
    assert [invoice["invoice_number"] for invoice in body["issued"]] == ["VIN-0001"]
    assert body["credit_notes"] == []
    assert body["skipped"] == []
    invoice = body["issued"][0]
    assert invoice["doc_type"] == "INVOICE"
    assert invoice["vat_rate"] == "MIXED"
    assert invoice["tax_point_date"] is None
    assert invoice["notes"] == notes
    assert (invoice["net_cents"], invoice["vat_cents"], invoice["gross_cents"]) == (
        3357,
        443,
        3800,
    )
    assert [line["vat_treatment"] for line in invoice["lines"]] == ["STANDARD", "ZERO"]
    assert [row["vat_rate"] for row in invoice["vat_breakdown"]] == ["20", "0"]

    assert client.get(f"{VINTED}/invoices").json()["total"] == 1
    assert client.get(f"{VINTED}/invoices", params={"doc_type": "CREDIT_NOTE"}).json()["total"] == 0
    assert client.get(f"{VINTED}/invoices", params={"dotb_order_id": ORDER_ID}).json()["total"] == 1
    detail = client.get(f"{VINTED}/invoices/VIN-0001")
    assert detail.status_code == 200, detail.text
    assert detail.json()["invoice_number"] == "VIN-0001"
    assert detail.json()["tax_point_date"] is None
    assert detail.json()["notes"] == notes

    order = client.get(f"{VINTED}/orders/{ORDER_ID}")
    assert order.status_code == 200, order.text
    order_body = order.json()
    assert order_body["invoice"]["invoice_number"] == "VIN-0001"
    assert order_body["credit_note"] is None
    assert order_body["vat_review_hold"] is False
    assert [item["resolved_vat_treatment"] for item in order_body["items"]] == [
        "STANDARD",
        "ZERO",
    ]
    assert [item["vat_treatment_override"] for item in order_body["items"]] == [None, None]

    pdf = client.get(f"{VINTED}/invoices/VIN-0001/pdf")
    assert pdf.status_code == 200, pdf.text
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.headers["content-disposition"].startswith("inline;")
    assert "VIN-0001.pdf" in pdf.headers["content-disposition"]
    content = pdf.content
    assert content.startswith(b"%PDF")
    assert b"VIN-0001" in content
    assert b"Test Seller Ltd" in content
    assert b"GB123456789" in content
    assert b"20%" in content
    assert b"0%" in content
    assert b"GBP 38.00" in content
    # Cash Accounting wording while the tax point is NULL, plus the frozen footer note.
    # ReportLab escapes ``(`` / ``)`` inside PDF literal strings; undo that to read the text.
    pdf_text = content.replace(b"\\(", b"(").replace(b"\\)", b")")
    assert b"On receipt of payment (UK VAT Cash Accounting)" in pdf_text
    assert notes.encode() in content
    # The HMRC document carries no postage or Buyer Protection fee line.
    assert b"Service fee" not in content
    assert b"Shipping" not in content
    assert b"Buyer Protection" not in content
    # Two renders of the same snapshot are byte-identical (invariant=1).
    assert client.get(f"{VINTED}/invoices/VIN-0001/pdf").content == content

    # Editing the settings note after issue never rewrites the issued snapshot.
    invoicing_doc = dict(
        next(
            item
            for item in client.get("/api/v1/settings").json()["items"]
            if item["key"] == "accounting.vinted_invoicing"
        )["value"]
    )
    invoicing_doc["notes"] = "Edited after issue"
    edited = client.put(
        "/api/v1/settings/accounting.vinted_invoicing", json={"value": invoicing_doc}
    )
    assert edited.status_code == 200, edited.text
    reprint = client.get(f"{VINTED}/invoices/VIN-0001/pdf")
    assert reprint.content == content
    assert b"Edited after issue" not in reprint.content

    credit = client.post(f"{VINTED}/invoices/VIN-0001/credit-note")
    assert credit.status_code == 200, credit.text
    credit_body = credit.json()
    assert credit_body["invoice_number"] == "VCN-0001"
    assert credit_body["doc_type"] == "CREDIT_NOTE"
    assert credit_body["tax_point_date"] is not None
    assert credit_body["tax_point_source"] == "ISSUED"
    # The credit note copies the invoice's frozen note, not the edited setting.
    assert credit_body["notes"] == notes
    assert (credit_body["net_cents"], credit_body["vat_cents"], credit_body["gross_cents"]) == (
        -3357,
        -443,
        -3800,
    )
    credit_pdf = client.get(f"{VINTED}/invoices/VCN-0001/pdf")
    assert credit_pdf.status_code == 200, credit_pdf.text
    assert credit_pdf.content.startswith(b"%PDF")
    assert b"CREDIT NOTE" in credit_pdf.content
    assert b"VIN-0001" in credit_pdf.content
    # Phase 2A: the credit note carries a tax point date, so the PDF prints the date instead
    # of the cash-accounting wording the un-dated invoice still uses.
    credit_pdf_text = credit_pdf.content.replace(b"\\(", b"(").replace(b"\\)", b")")
    assert b"On refund / adjustment (UK VAT Cash Accounting)" not in credit_pdf_text
    assert credit_body["tax_point_date"][:10].encode() in credit_pdf.content
    assert notes.encode() in credit_pdf.content
    assert b"Edited after issue" not in credit_pdf.content
    assert client.get(f"{VINTED}/invoices/VCN-0001/pdf").content == credit_pdf.content

    again = client.post(f"{VINTED}/invoices/VIN-0001/credit-note")
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "VINTED_CREDIT_NOTE_EXISTS"

    status_body = client.get(f"{VINTED}/sync/status").json()
    assert status_body["invoices"] == 1
    assert status_body["credit_notes"] == 1
    assert status_body["invoicing_enabled"] is True

    rerun = client.post(f"{VINTED}/invoices/generate", json={})
    assert rerun.status_code == 200, rerun.text
    assert rerun.json()["issued"] == []
    assert rerun.json()["skipped"] == [
        {"dotb_order_id": ORDER_ID, "reason": "already_invoiced"}
    ]

    locked = client.patch(
        f"{VINTED}/orders/{ORDER_ID}/items/{ORDER_ID}-a",
        json={"vat_treatment_override": "ZERO"},
    )
    assert locked.status_code == 409
    assert locked.json()["error"]["code"] == "VINTED_ORDER_INVOICED"

    assert client.get(f"{VINTED}/invoices/VIN-9999").status_code == 404
    assert client.get(f"{VINTED}/invoices/VIN-9999/pdf").status_code == 404


def test_generate_is_a_409_while_the_invoicing_switch_is_off(client) -> None:
    _seed_api_mirror(enabled=False)

    refused = client.post(f"{VINTED}/invoices/generate", json={})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "VINTED_INVOICING_DISABLED"
    assert client.get(f"{VINTED}/invoices").json()["total"] == 0

    # An unknown body key is a 422 (extra="forbid"); the run still refuses nothing new.
    bogus = client.post(f"{VINTED}/invoices/generate", json={"everything": True})
    assert bogus.status_code == 422


def test_the_override_and_the_product_treatment_flow_through_the_api(client) -> None:
    ids = _seed_api_mirror(enabled=False)
    item_url = f"{VINTED}/orders/{ORDER_ID}/items/{ORDER_ID}-a"

    set_zero = client.patch(item_url, json={"vat_treatment_override": "ZERO"})
    assert set_zero.status_code == 200, set_zero.text
    assert set_zero.json()["vat_treatment_override"] == "ZERO"
    assert set_zero.json()["resolved_vat_treatment"] == "ZERO"

    cleared = client.patch(item_url, json={"vat_treatment_override": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["vat_treatment_override"] is None
    assert cleared.json()["resolved_vat_treatment"] == "STANDARD"

    # An omitted key is refused (422), never a silent clear; an unknown value too.
    assert client.patch(item_url, json={}).status_code == 422
    assert client.patch(item_url, json={"vat_treatment_override": "REDUCED"}).status_code == 422
    assert (
        client.patch(
            f"{VINTED}/orders/{ORDER_ID}/items/nope",
            json={"vat_treatment_override": "ZERO"},
        ).status_code
        == 404
    )

    # The product flag is editable in any status and drives the unlinked-product tier.
    flipped = client.patch(f"/api/v1/products/{ids['zero_id']}", json={"vat_treatment": "STANDARD"})
    assert flipped.status_code == 200, flipped.text
    assert flipped.json()["vat_treatment"] == "STANDARD"
    detail = client.get(f"{VINTED}/orders/{ORDER_ID}").json()
    assert [item["resolved_vat_treatment"] for item in detail["items"]] == [
        "STANDARD",
        "STANDARD",
    ]

    back_to_zero = client.patch(
        f"/api/v1/products/{ids['zero_id']}", json={"vat_treatment": "ZERO"}
    )
    assert back_to_zero.status_code == 200, back_to_zero.text
    detail = client.get(f"{VINTED}/orders/{ORDER_ID}").json()
    assert [item["resolved_vat_treatment"] for item in detail["items"]] == [
        "STANDARD",
        "ZERO",
    ]

    clear_flag = client.patch(f"/api/v1/products/{ids['zero_id']}", json={"vat_treatment": None})
    assert clear_flag.status_code == 200, clear_flag.text
    assert clear_flag.json()["vat_treatment"] is None


def test_the_vinted_settings_documents_are_editable_from_the_settings_api(client) -> None:
    """The Settings card's contract: both documents are whitelisted and drive the ledger."""
    _seed_api_mirror(enabled=False)
    items = client.get("/api/v1/settings").json()["items"]
    invoicing_doc = dict(
        next(item for item in items if item["key"] == "accounting.vinted_invoicing")["value"]
    )
    seller_doc = dict(
        next(item for item in items if item["key"] == "accounting.seller_identity")["value"]
    )

    invoicing_doc["enabled"] = True
    saved_invoicing = client.put(
        "/api/v1/settings/accounting.vinted_invoicing", json={"value": invoicing_doc}
    )
    assert saved_invoicing.status_code == 200, saved_invoicing.text
    assert saved_invoicing.json()["value"]["enabled"] is True

    seller_doc["legal_name"] = "Edited Seller Ltd"
    saved_seller = client.put(
        "/api/v1/settings/accounting.seller_identity", json={"value": seller_doc}
    )
    assert saved_seller.status_code == 200, saved_seller.text
    assert saved_seller.json()["value"]["legal_name"] == "Edited Seller Ltd"

    generated = client.post(f"{VINTED}/invoices/generate", json={})
    assert generated.status_code == 200, generated.text
    issued = generated.json()["issued"]
    assert [invoice["invoice_number"] for invoice in issued] == ["VIN-0001"]
    assert issued[0]["seller_snapshot"]["legal_name"] == "Edited Seller Ltd"







