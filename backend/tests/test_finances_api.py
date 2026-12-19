"""HTTP contract for ``/api/v1/finances`` (P9).

The app is the real one; only the eBay client and settings boundaries are the
``MockTransport`` fake. Every route is checked for its eBay-call cost as well as its response:
estimate 0 calls, sync 3+, summary/payouts/detail/CSV 0, detail ``refresh=true`` exactly 1.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from app.api.deps import ebay_client_dependency, settings_dependency
from app.db.base import session_scope
from app.db.enums import ProductStatus, SkuStatus
from app.models.dispatch import DispatchUnit
from app.models.product import Product
from app.models.sku import Sku

from ebay_factory import (
    FakeEbay,
    make_client,
    make_settings,
    make_signing_key,
    payout_row,
    uk_payout_transactions,
    verify_signature,
)

FINANCES = "/api/v1/finances"
EBAY = "/api/v1/ebay"
SETTINGS = "/api/v1/settings"


@pytest.fixture
def ebay(client) -> Iterator[FakeEbay]:
    """Wire the app to a UK fake eBay and put the overrides back afterwards."""
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    fake = FakeEbay(payouts=[payout_row()], transactions=uk_payout_transactions())
    ebay_client = make_client(fake, settings)

    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    try:
        yield fake
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)


def _seed_uk_cogs() -> None:
    """Seed the two sale orders' products + pick rows (1100 pence of COGS)."""
    with session_scope() as db:
        rows = [("12-12345-67890", 700, 1), ("12-12345-67891", 200, 2)]
        for sequence, (order_id, cost_cents, quantity) in enumerate(rows, start=1):
            sku_code = f"SKU-{sequence:04d}"
            sku = Sku(
                code=sku_code,
                prefix="SKU",
                sequence_number=sequence,
                status=SkuStatus.ASSIGNED,
            )
            db.add(sku)
            db.flush()
            product = Product(
                sku_id=sku.id,
                sku_code=sku_code,
                status=ProductStatus.PUBLISHED,
                title=f"Item {sku_code}",
                description="A described item for the finances API tests.",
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
                    sku_code=sku_code,
                    ebay_order_id=order_id,
                    marketplace_id="EBAY_GB",
                    quantity=quantity,
                )
            )


def _sync(client, **body: Any) -> dict[str, Any]:
    response = client.post(f"{FINANCES}/sync", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_sync_estimate_is_zero_calls_and_prices_three(client, ebay: FakeEbay) -> None:
    response = client.post(f"{FINANCES}/sync/estimate", json={"days": 30})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["estimated_calls"] == 3
    assert body["marketplace_id"] == "EBAY_GB"
    assert body["window_days"] == 30
    assert body["local_payouts"] == 0
    assert body["local_transactions"] == 0
    assert body["last_synced_at"] is None
    assert body["finances_scope"] is None
    assert ebay.finances_count() == 0


def test_a_sync_imports_the_payout_and_every_read_after_is_free(
    client, ebay: FakeEbay
) -> None:
    _seed_uk_cogs()
    synced = _sync(client, days=90)

    assert synced["status"] == "COMPLETED"
    assert synced["ebay_calls"] == 3
    assert synced["payouts_upserted"] == 1
    assert synced["transactions_upserted"] == 5
    assert synced["fees_recorded"] == 5
    assert synced["reconciled_payouts"] == 1
    assert synced["unreconciled_payouts"] == 0
    assert synced["funds_summary_fetched"] is True
    assert ebay.finances_count() == 3

    summary = client.get(f"{FINANCES}/summary", params={"days": 365})
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["payouts_count"] == 1
    assert body["gross_sales_cents"] == 5016  # buyer-paid: eBay's SALE amounts are net of fees
    assert body["refunds_cents"] == -1000
    assert body["shipping_labels_cents"] == -270
    assert body["selling_fees_cents"] == 617
    assert body["ad_fees_cents"] == 50
    assert body["total_fees_cents"] == 667
    assert body["matched_cogs_cents"] == 1100
    assert body["realized_net_profit_cents"] == 1829
    assert body["vat_scheme"] == "NONE"
    assert body["seller_output_vat_cents"] == 0
    assert body["funds"]["available_cents"] == 41237
    assert body["funds"]["processing_cents"] == 2929
    assert body["funds"]["on_hold_cents"] == 500
    assert body["funds"]["currency"] == "GBP"

    payouts = client.get(f"{FINANCES}/payouts", params={"days": 365})
    assert payouts.status_code == 200, payouts.text
    page = payouts.json()
    assert page["total"] == 1
    row = page["items"][0]
    assert row["payout"]["payout_id"] == "PAYOUT-UK-1"
    assert row["payout"]["bank_reference"] == "EBAY-REF-778812"
    assert row["breakdown"]["reconciled"] is True
    assert row["breakdown"]["realized_net_profit_cents"] == 1829

    detail = client.get(f"{FINANCES}/payouts/PAYOUT-UK-1")
    assert detail.status_code == 200, detail.text
    detail_body = detail.json()
    assert detail_body["ebay_calls"] == 0
    assert detail_body["refreshed"] is False
    assert len(detail_body["transactions"]) == 5
    sale = next(tx for tx in detail_body["transactions"] if tx["transaction_id"] == "TX-SALE-1")
    assert sale["amount_cents"] == 2499
    assert [fee["fee_type"] for fee in sale["fees"]] == [
        "FINAL_VALUE_FEE",
        "FINAL_VALUE_FEE_FIXED_PER_ORDER",
        "AD_FEE",
    ]
    refund = next(
        tx for tx in detail_body["transactions"] if tx["transaction_id"] == "TX-REFUND-1"
    )
    assert refund["amount_cents"] == -1000
    assert refund["booking_entry"] == "DEBIT"

    csv_response = client.get(f"{FINANCES}/payouts/PAYOUT-UK-1/export.csv")
    assert csv_response.status_code == 200
    assert ebay.finances_count() == 3


def test_a_second_sync_without_force_is_skipped(client, ebay: FakeEbay) -> None:
    first = _sync(client)
    assert first["skipped"] is False

    skipped = _sync(client)
    assert skipped["skipped"] is True
    assert skipped["ebay_calls"] == 0
    assert skipped["run_id"] == first["run_id"]
    assert ebay.finances_count() == 3

    forced = _sync(client, force=True)
    assert forced["skipped"] is False
    assert forced["ebay_calls"] == 3
    assert ebay.finances_count() == 6


def test_the_vat_card_changes_the_summary_and_is_editable_from_settings(
    client, ebay: FakeEbay
) -> None:
    _seed_uk_cogs()
    _sync(client)

    listing = client.get(SETTINGS)
    keys = {row["key"] for row in listing.json()["items"]}
    assert "accounting.uk_vat" in keys

    vat_document = {
        "vat_scheme": "STANDARD",
        "vat_rate_pct": 20.0,
        "flat_rate_pct": 10.0,
        "ebay_fees_include_vat": True,
    }
    saved = client.put(f"{SETTINGS}/accounting.uk_vat", json={"value": vat_document})
    assert saved.status_code == 200, saved.text

    body = client.get(f"{FINANCES}/summary", params={"days": 365}).json()
    assert body["vat_scheme"] == "STANDARD"
    assert body["seller_output_vat_cents"] == 669  # (5016 - 1000) x 20/120
    assert body["fee_input_vat_cents"] == 111
    assert body["realized_net_profit_cents"] == 2929 - 669 - 1100 == 1160
    assert ebay.finances_count() == 3  # the VAT card is local only


def test_a_missing_finances_scope_is_a_409_with_zero_calls(client, ebay: FakeEbay) -> None:
    ebay.token_rejects_finances_scope = True

    # A refresh proves the grant: Marketing survives, Finances is missing.
    refreshed = client.post(f"{EBAY}/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["marketing_scope"] is True

    status_body = client.get(f"{EBAY}/auth/status").json()
    assert status_body["marketing_scope"] is True
    assert status_body["finances_scope"] is False
    assert status_body["finances_reauth_required"] is True

    response = client.post(f"{FINANCES}/sync", json={})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "FINANCES_SCOPE_MISSING"
    assert ebay.finances_count() == 0


def test_an_unsupported_marketplace_is_a_422_with_zero_calls(client) -> None:
    settings = make_settings(ebay_marketplace_id="EBAY_PL")
    fake = FakeEbay(payouts=[payout_row()], transactions=uk_payout_transactions())
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: make_client(fake, settings)
    try:
        response = client.post(f"{FINANCES}/sync", json={})
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "FINANCES_MARKETPLACE_UNSUPPORTED"
    assert fake.finances_count() == 0


def test_an_unknown_payout_is_a_404_with_zero_calls(client, ebay: FakeEbay) -> None:
    response = client.get(f"{FINANCES}/payouts/PAYOUT-NOPE")

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert client.get(f"{FINANCES}/payouts/PAYOUT-NOPE/export.csv").status_code == 404
    assert ebay.finances_count() == 0


def test_payout_refresh_spends_exactly_one_call(client, ebay: FakeEbay) -> None:
    _sync(client)
    ebay.payouts[0]["bankReference"] = "EBAY-REF-UPDATED"

    refreshed = client.get(f"{FINANCES}/payouts/PAYOUT-UK-1", params={"refresh": True})
    assert refreshed.status_code == 200, refreshed.text
    body = refreshed.json()
    assert body["refreshed"] is True
    assert body["ebay_calls"] == 1
    assert body["payout"]["bank_reference"] == "EBAY-REF-UPDATED"
    assert ebay.finances_count() == 4

    plain = client.get(f"{FINANCES}/payouts/PAYOUT-UK-1")
    assert plain.json()["ebay_calls"] == 0
    assert plain.json()["refreshed"] is False
    assert ebay.finances_count() == 4


def test_export_csv_is_an_attachment_with_signed_pence(client, ebay: FakeEbay) -> None:
    _sync(client)

    response = client.get(f"{FINANCES}/payouts/PAYOUT-UK-1/export.csv")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert (
        response.headers["content-disposition"]
        == 'attachment; filename="ebay-payout-PAYOUT-UK-1.csv"'
    )
    lines = response.text.strip().splitlines()
    # header + five movements + blank separator + 11 proof rows + the reconciled flag
    assert len(lines) == 19
    assert ",-10.00,-1000," in next(line for line in lines if "TX-REFUND-1" in line)
    assert "RECONCILIATION,gross_sales,50.16,5016" in lines
    assert "RECONCILIATION,ebay_fees,-6.67,-667" in lines
    assert lines[-1] == "RECONCILIATION,reconciled,yes"
    assert ebay.finances_count() == 3


def test_auth_status_reports_the_finances_scope_without_a_call(
    client, ebay: FakeEbay
) -> None:
    body = client.get(f"{EBAY}/auth/status").json()

    assert body["finances_scope"] is None
    assert body["finances_reauth_required"] is False
    assert ebay.finances_count() == 0
    assert ebay.count("/identity/v1/oauth2/token") == 0


def test_auth_status_reports_whether_the_signing_key_is_configured(
    client, ebay: FakeEbay
) -> None:
    body = client.get(f"{EBAY}/auth/status").json()

    assert body["finances_signing_key_configured"] is False
    assert ebay.count("/identity/v1/oauth2/token") == 0


def test_a_signed_finances_sync_sends_verifiable_signature_headers(client) -> None:
    key = make_signing_key()
    settings = key.settings(ebay_marketplace_id="EBAY_GB")
    fake = FakeEbay(payouts=[payout_row()], transactions=uk_payout_transactions())
    ebay_client = make_client(fake, settings)
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: ebay_client
    try:
        response = client.post(f"{FINANCES}/sync", json={})
        status_body = client.get(f"{EBAY}/auth/status").json()
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)

    assert response.status_code == 200, response.text
    assert status_body["finances_signing_key_configured"] is True
    assert fake.finances_count() == 3
    for entry in fake.finances_requests:
        headers = entry["headers"]
        assert headers["x-ebay-signature-key"] == key.jwe
        assert headers["x-ebay-enforce-signature"] == "true"
        verify_signature(key, "GET", f"https://{entry['host']}{entry['path']}", headers)


def test_an_unsigned_sync_is_still_accepted_by_the_fake(client, ebay: FakeEbay) -> None:
    """No signing key configured: requests go out unsigned (the US/sandbox path)."""
    _sync(client)

    assert ebay.finances_count() == 3
    assert all("signature" not in entry["headers"] for entry in ebay.finances_requests)


def test_a_signature_refusal_is_a_409_digital_signature_error(client) -> None:
    fake = FakeEbay(
        finances_failure_status=403,
        finances_failure_errors=[
            {"errorId": 215001, "message": "Missing x-ebay-signature-key header."}
        ],
    )
    settings = make_settings(ebay_marketplace_id="EBAY_GB")
    overrides = client.app.dependency_overrides
    overrides[settings_dependency] = lambda: settings
    overrides[ebay_client_dependency] = lambda: make_client(fake, settings)
    try:
        response = client.post(f"{FINANCES}/sync", json={})
    finally:
        overrides.pop(settings_dependency, None)
        overrides.pop(ebay_client_dependency, None)

    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "EBAY_DIGITAL_SIGNATURE_REQUIRED"
