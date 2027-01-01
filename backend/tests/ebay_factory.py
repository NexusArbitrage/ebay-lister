"""An offline eBay: one ``httpx.MockTransport`` that speaks the endpoints a run touches.

Every Step 6 test talks to this instead of ``api.sandbox.ebay.com``, so the suite makes **zero**
network calls while still exercising the real request building, retry logic, metering, bulk
response parsing and SQLite writes.

The transport also *records* every request, which is how the tests prove the call-efficiency
claim (``3 × ⌈N/25⌉`` bulk calls, one token exchange, no duplicate R2 uploads) instead of
trusting the code under test to report its own honesty.
"""

from __future__ import annotations

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote

import httpx
from app.core.config import Settings
from app.services.ebay import signing
from app.services.ebay.client import EbayClient
from app.services.storage.fake import LocalFakeStorage
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

#: The token the fake hands out; asserted on the ``Authorization`` header.
ACCESS_TOKEN = "fake-access-token"

#: The bare scope the Commerce Taxonomy endpoints need (and the one older tokens lack).
COMMERCE_SCOPE = "https://api.ebay.com/oauth/api_scope"


#: eBay's ``bidPercentage`` on the Sell Marketing bulk endpoints: a decimal string with exactly
#: one decimal place (``"5.0"``, ``"12.5"``), never a float and never ``"5"``.
_ONE_DECIMAL = re.compile(r"^\d{1,3}\.\d$")


def _scopes(request: httpx.Request) -> list[str]:
    """The ``scope`` list a token request asked for."""
    return parse_qs(request.content.decode() or "").get("scope", [""])[0].split()


def _as_int(value: object, *, default: int) -> int:
    """A query-string number, falling back to ``default`` when absent or unparseable."""
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default



#: Path suffixes the fake understands.
TOKEN_PATH = "/identity/v1/oauth2/token"
INVENTORY_PATH = "/sell/inventory/v1/bulk_create_or_replace_inventory_item"
OFFER_PATH = "/sell/inventory/v1/bulk_create_offer"
PUBLISH_PATH = "/sell/inventory/v1/bulk_publish_offer"
OFFERS_PATH = "/sell/inventory/v1/offer"
FULFILLMENT_PATH = "/sell/account/v1/fulfillment_policy"
PAYMENT_PATH = "/sell/account/v1/payment_policy"
RETURN_PATH = "/sell/account/v1/return_policy"
TREE_ID_PATH = "/commerce/taxonomy/v1/get_default_category_tree_id"
TREE_PATH = "/commerce/taxonomy/v1/category_tree/"
ASPECTS_PATH = "/commerce/taxonomy/v1/category_tree/0/get_item_aspects_for_category"
ASPECTS_SUFFIX = "/get_item_aspects_for_category"
#: Taxonomy ``getCategorySuggestions`` (Session B category grounding).
SUGGESTIONS_SUFFIX = "/get_category_suggestions"
LOCATION_PATH = "/sell/inventory/v1/location"
#: Sell Metadata item-condition policies (the Condition dropdown's source of truth).
CONDITIONS_SUFFIX = "/get_item_condition_policies"

#: Inventory-management paths (the Inventory tab): the item collection, the single item, the
#: one-call price/quantity update, offer withdrawal and the orders feed.
INVENTORY_ITEM_PATH = "/sell/inventory/v1/inventory_item"
BULK_PRICE_QUANTITY_PATH = "/sell/inventory/v1/bulk_update_price_quantity"
WITHDRAW_SUFFIX = "/withdraw"
ORDERS_PATH = "/sell/fulfillment/v1/order"
#: One order's fulfillment records (the capped label follow-up) — never inline in the feed.
SHIPPING_FULFILLMENT_SUFFIX = "/shipping_fulfillment"

#: Browse's item-summary search — the one call an on-demand comps snapshot spends (P5).
BROWSE_SEARCH_PATH = "/buy/browse/v1/item_summary/search"

#: Sell Marketing v1 (Promoted Listings Standard, P6). The bulk paths carry a campaign id, so
#: tests match on the suffix and the fake validates the whole path shape strictly.
AD_CAMPAIGN_COLLECTION = "/sell/marketing/v1/ad_campaign"
AD_CAMPAIGN_PREFIX = "/sell/marketing/v1/ad_campaign/"
BULK_CREATE_ADS_SUFFIX = "/bulk_create_ads_by_inventory_reference"
BULK_DELETE_ADS_SUFFIX = "/bulk_delete_ads_by_inventory_reference"
UPDATE_BID_SUFFIX = "/update_bid"
CAMPAIGN_ADS_SUFFIX = "/ad"
MARKETING_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.marketing"
FUNDING_MODEL_CPS = "COST_PER_SALE"

#: Sell Finances v1 (P9). Served from ``apiz.*`` — the handler refuses it on the ``api`` host.
PAYOUTS_PATH = "/sell/finances/v1/payout"
TRANSACTIONS_PATH = "/sell/finances/v1/transaction"
FUNDS_SUMMARY_PATH = "/sell/finances/v1/seller_funds_summary"
FINANCES_SCOPE = "https://api.ebay.com/oauth/api_scope/sell.finances"
FINANCES_HOSTS = frozenset({"apiz.ebay.com", "apiz.sandbox.ebay.com"})
API_HOSTS = frozenset({"api.ebay.com", "api.sandbox.ebay.com"})


def seller_hub_item(
    sku: str,
    *,
    quantity: int | None = None,
    title: str | None = None,
    description: str | None = None,
    aspects: dict[str, Any] | None = None,
    condition: str | None = None,
) -> dict[str, Any]:
    """One ``GET /inventory_item`` row as a Seller Hub edit could have left it."""
    item: dict[str, Any] = {"sku": sku, "product": {}}
    if title is not None:
        item["product"]["title"] = title
    if description is not None:
        item["product"]["description"] = description
    if aspects is not None:
        item["product"]["aspects"] = aspects
    if condition is not None:
        item["condition"] = condition
    if quantity is not None:
        item["availability"] = {"shipToLocationAvailability": {"quantity": quantity}}
    return item


def seller_hub_offer(
    sku: str,
    *,
    offer_id: str | None = None,
    status: str = "PUBLISHED",
    price: str = "24.50",
    currency: str = "USD",
    marketplace_id: str = "EBAY_US",
    listing_id: str | None = None,
    category_id: str | None = None,
    listing_status: str | None = None,
) -> dict[str, Any]:
    """One ``GET /offer`` row as a Seller Hub edit (or external end) could have left it."""
    listing: dict[str, Any] = {
        "listingId": listing_id or f"LISTING-{offer_id or f'OFFER-{sku}'}"
    }
    if listing_status is not None:
        listing["listingStatus"] = listing_status
    row: dict[str, Any] = {
        "offerId": offer_id or f"OFFER-{sku}",
        "sku": sku,
        "status": status,
        "marketplaceId": marketplace_id,
        "pricingSummary": {"price": {"value": price, "currency": currency}},
        "listing": listing,
    }
    if category_id is not None:
        row["categoryId"] = category_id
    return row


def campaign_row(
    campaign_id: str = "CAMPAIGN-1",
    *,
    name: str = "eBay Lister - Promoted Listings Standard",
    status: str = "RUNNING",
    marketplace_id: str = "EBAY_US",
) -> dict[str, Any]:
    """One ``ad_campaign`` row shaped like eBay's own answer."""
    return {
        "campaignId": campaign_id,
        "campaignName": name,
        "fundingStrategy": {"fundingModel": FUNDING_MODEL_CPS},
        "campaignStatus": status,
        "marketplaceId": marketplace_id,
        "startDate": "2026-12-15T00:00:00.000Z",
    }


def ship_to_contact(
    full_name: str | None = "A Buyer",
    postcode: str | None = "SW1A 1AA",
    **address: Any,
) -> dict[str, Any]:
    """One ``shippingStep.shipTo`` shaped like eBay's ``ExtendedContact``.

    ``shipTo`` **is** the ``ExtendedContact``: ``fullName`` sits on it directly, while the
    postcode lives one level down on the nested ``contactAddress`` (an ``Address``). A fixture
    that puts ``postalCode`` straight on ``shipTo`` is what hid the postcode from the printed
    Pick & Pack sheet, so never build one that way — pass ``address`` keywords
    (``city="London"``) to add the rest of the ``Address``.
    """
    contact: dict[str, Any] = {}
    if full_name is not None:
        contact["fullName"] = full_name
    if postcode is not None:
        contact["postalCode"] = postcode
    contact.update(address)
    ship_to: dict[str, Any] = {"contactAddress": contact}
    if full_name is not None:
        ship_to["fullName"] = full_name
    return ship_to


def payout_row(
    payout_id: str = "PAYOUT-UK-1",
    *,
    amount: str = "29.29",
    currency: str = "GBP",
    status: str = "SUCCEEDED",
    payout_date: str | None = "2026-12-10T08:00:00.000Z",
    bank_reference: str | None = "EBAY-REF-778812",
    instrument_type: str | None = "BANK_TRANSFER",
    instrument_last4: str | None = "4412",
    transaction_count: int | None = 5,
) -> dict[str, Any]:
    """One ``GET /sell/finances/v1/payout`` row shaped like a real UK payout."""
    row: dict[str, Any] = {
        "payoutId": payout_id,
        "payoutStatus": status,
        "amount": {"value": amount, "currency": currency},
        "payoutInstrument": {
            "instrumentType": instrument_type,
            "instrumentLast4": instrument_last4,
        },
    }
    if payout_date is not None:
        row["payoutDate"] = payout_date
    if bank_reference is not None:
        row["bankReference"] = bank_reference
    if transaction_count is not None:
        row["transactionCount"] = transaction_count
    return row


def fee_line(
    fee_type: str,
    amount: str,
    *,
    currency: str = "GBP",
    memo: str | None = None,
) -> dict[str, Any]:
    """One ``fees[]`` entry — a positive magnitude, exactly as eBay reports it."""
    fee: dict[str, Any] = {
        "feeType": fee_type,
        "amount": {"value": amount, "currency": currency},
    }
    if memo:
        fee["feeMemo"] = memo
    return fee


def _pence(value: str) -> int:
    """``"24.99"`` → ``2499`` (fixture maths only)."""
    whole, _, fraction = value.partition(".")
    return int(whole) * 100 + int((fraction + "00")[:2])


def _money_text(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def sale_transaction(
    transaction_id: str = "TX-SALE-1",
    *,
    order_id: str = "12-12345-67890",
    line_item_id: str = "LI-1",
    amount: str = "24.99",
    currency: str = "GBP",
    fees: list[dict[str, Any]] | None = None,
    payout_id: str | None = "PAYOUT-UK-1",
    date: str = "2026-12-09T10:15:00.000Z",
    ebay_collected_tax: str | None = None,
) -> dict[str, Any]:
    """One ``SALE`` transaction shaped like ``apiz.ebay.com`` really sends it.

    ``amount.value`` is the **net** credit after the selling fees (``amount + totalFeeAmount``
    == ``totalFeeBasisAmount``), and the fee lines live on
    ``orderLineItems[].marketplaceFees[]`` — there is no top-level ``fees[]`` on real payloads.
    """
    row: dict[str, Any] = {
        "transactionId": transaction_id,
        "transactionType": "SALE",
        "transactionStatus": "FUNDS_AVAILABLE",
        "transactionDate": date,
        "amount": {"value": amount, "currency": currency},
        "bookingEntry": "CREDIT",
        "currency": currency,
        "orderId": order_id,
        "salesRecordReference": f"SR-{order_id}",
    }
    if payout_id:
        row["payoutId"] = payout_id
    fee_rows = (
        list(fees)
        if fees is not None
        else [
            fee_line("FINAL_VALUE_FEE", "3.20", currency=currency),
            fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.30", currency=currency),
        ]
    )
    line_item: dict[str, Any] = {"lineItemId": line_item_id}
    total = sum(_pence(str(fee["amount"]["value"])) for fee in fee_rows)
    gross = _pence(amount) + total
    line_item["feeBasisAmount"] = {"value": _money_text(gross), "currency": currency}
    if fee_rows:
        line_item["marketplaceFees"] = fee_rows
    row["orderLineItems"] = [line_item]
    if fee_rows:
        row["totalFeeAmount"] = {"value": _money_text(total), "currency": currency}
        row["totalFeeBasisAmount"] = {"value": _money_text(gross), "currency": currency}
    if ebay_collected_tax is not None:
        row["ebayCollectedTax"] = {"value": ebay_collected_tax, "currency": currency}
    return row


def debit_transaction(
    transaction_type: str,
    transaction_id: str,
    *,
    amount: str,
    payout_id: str | None = "PAYOUT-UK-1",
    order_id: str | None = None,
    currency: str = "GBP",
    date: str = "2026-12-09T10:20:00.000Z",
    memo: str | None = None,
    fee_type: str | None = None,
    references: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """A ``DEBIT`` movement with a **positive** ``amount.value`` (how eBay UK reports it).

    ``fee_type`` is eBay's top-level ``feeType`` on a ``NON_SALE_CHARGE`` (``AD_FEE`` for
    Promoted Listings); ``references`` is its order link (``referenceType: "ORDER_ID"``).
    """
    row: dict[str, Any] = {
        "transactionId": transaction_id,
        "transactionType": transaction_type,
        "transactionStatus": "FUNDS_AVAILABLE",
        "transactionDate": date,
        "amount": {"value": amount, "currency": currency},
        "bookingEntry": "DEBIT",
        "currency": currency,
    }
    if payout_id:
        row["payoutId"] = payout_id
    if order_id:
        row["orderId"] = order_id
    if memo:
        row["transactionMemo"] = memo
    if fee_type:
        row["feeType"] = fee_type
    if references:
        row["references"] = references
    return row


def credit_transaction(
    transaction_type: str,
    transaction_id: str,
    *,
    amount: str,
    **kwargs: Any,
) -> dict[str, Any]:
    """A ``CREDIT`` movement — same shape as :func:`debit_transaction`, opposite booking entry.

    Used for the fetchable production credit shapes: the return hold release (``CREDIT``), the
    Promoted Listings fee refund (``NON_SALE_CHARGE`` + ``AD_FEE``) and the ``TRANSFER`` top-up.
    """
    row = debit_transaction(transaction_type, transaction_id, amount=amount, **kwargs)
    row["bookingEntry"] = "CREDIT"
    return row


def uk_payout_transactions() -> list[dict[str, Any]]:
    """The five movements behind :func:`payout_row` — they sum to ``29.29`` exactly.

    ``24.99 + 18.50 − 10.00 − 2.70 − 1.50 = 29.29``: two sales (one with an ad fee), one
    refund, one eBay shipping label and one non-sale charge.
    """
    return [
        sale_transaction(
            "TX-SALE-1",
            order_id="12-12345-67890",
            line_item_id="LI-1",
            amount="24.99",
            fees=[
                fee_line("FINAL_VALUE_FEE", "3.20"),
                fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.30"),
                fee_line("AD_FEE", "0.50"),
            ],
            date="2026-12-09T10:15:00.000Z",
        ),
        sale_transaction(
            "TX-SALE-2",
            order_id="12-12345-67891",
            line_item_id="LI-2",
            amount="18.50",
            fees=[
                fee_line("FINAL_VALUE_FEE", "2.37"),
                fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.30"),
            ],
            date="2026-12-09T11:40:00.000Z",
        ),
        debit_transaction(
            "REFUND",
            "TX-REFUND-1",
            amount="10.00",
            order_id="12-12345-67870",
            date="2026-12-09T12:05:00.000Z",
        ),
        debit_transaction(
            "SHIPPING_LABEL",
            "TX-LABEL-1",
            amount="2.70",
            order_id="12-12345-67890",
            date="2026-12-09T13:10:00.000Z",
        ),
        debit_transaction(
            "NON_SALE_CHARGE",
            "TX-CHARGE-1",
            amount="1.50",
            date="2026-12-09T14:00:00.000Z",
            memo="Store subscription",
        ),
    ]


#: The payout behind :func:`uk_production_payout_transactions` (anonymized from production).
PRODUCTION_PAYOUT_ID = "7901262943"


def uk_production_payout_transactions() -> list[dict[str, Any]]:
    """The five real movements of production payout ``7901262943`` — they sum to ``97.55``.

    ``49.73 + 58.72 − 1.32 − 4.20 − 5.38 = 97.55``: two ``SALE`` credits whose ``amount`` is
    the **net** after selling fees (basis ``54.99`` / ``69.99``, ``totalFeeAmount`` ``5.26`` /
    ``11.27``, per-fee lines on ``orderLineItems[].marketplaceFees[]``), two Promoted Listings
    ``AD_FEE`` ``NON_SALE_CHARGE`` debits linked to their order via ``references[]`` (no
    top-level ``orderId``) and one eBay shipping label. Buyer-paid gross is ``124.98``.
    """
    order_a = "13-15578-21823"
    order_b = "19-15565-10956"
    return [
        sale_transaction(
            "TX-PROD-SALE-1",
            order_id=order_a,
            line_item_id="LI-PROD-1",
            amount="49.73",
            fees=[
                fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.48"),
                fee_line("FINAL_VALUE_FEE", "4.55"),
                fee_line("REGULATORY_OPERATING_FEE", "0.23"),
            ],
            payout_id=PRODUCTION_PAYOUT_ID,
            date="2026-12-11T09:12:00.000Z",
        ),
        sale_transaction(
            "TX-PROD-SALE-2",
            order_id=order_b,
            line_item_id="LI-PROD-2",
            amount="58.72",
            fees=[
                fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.48"),
                fee_line("FINAL_VALUE_FEE", "10.50"),
                fee_line("REGULATORY_OPERATING_FEE", "0.29"),
            ],
            payout_id=PRODUCTION_PAYOUT_ID,
            date="2026-12-11T10:48:00.000Z",
        ),
        debit_transaction(
            "NON_SALE_CHARGE",
            "TX-PROD-AD-1",
            amount="1.32",
            payout_id=PRODUCTION_PAYOUT_ID,
            date="2026-12-11T11:20:00.000Z",
            memo="Promoted Listings - General fee",
            fee_type="AD_FEE",
            references=[{"referenceId": order_a, "referenceType": "ORDER_ID"}],
        ),
        debit_transaction(
            "NON_SALE_CHARGE",
            "TX-PROD-AD-2",
            amount="4.20",
            payout_id=PRODUCTION_PAYOUT_ID,
            date="2026-12-11T11:25:00.000Z",
            memo="Promoted Listings - General fee",
            fee_type="AD_FEE",
            references=[{"referenceId": order_b, "referenceType": "ORDER_ID"}],
        ),
        debit_transaction(
            "SHIPPING_LABEL",
            "TX-PROD-LABEL-1",
            amount="5.38",
            payout_id=PRODUCTION_PAYOUT_ID,
            order_id=order_a,
            date="2026-12-11T13:05:00.000Z",
        ),
    ]


#: The payout id for the return fixture built from production return ``5335088752``.
RETURN_PAYOUT_ID = "7876379503"


def refund_transaction(
    transaction_id: str = "RRP-6799528097-CCM_CHARGE",
    *,
    amount: str = "63.42",
    fee_basis: str = "70.00",
    fees: list[dict[str, Any]] | None = None,
    order_id: str | None = "16-15444-64513",
    line_item_id: str = "10086536516916",
    payout_id: str | None = RETURN_PAYOUT_ID,
    currency: str = "GBP",
    date: str = "2026-12-02T14:10:31.850Z",
    return_id: str | None = "5335088752",
) -> dict[str, Any]:
    """One production ``REFUND``: net debit ``amount`` plus the fees eBay returned as credits.

    The ``orderLineItems[].marketplaceFees[]`` carry the **positive** magnitudes eBay sends
    (``0.48 + 5.80 + 0.30 = 6.58``), which the parser must record with
    ``booking_entry = "CREDIT"`` — the refund's movement is ``amount + 6.58 = 70.00``.
    """
    fee_rows = (
        list(fees)
        if fees is not None
        else [
            fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.48", currency=currency),
            fee_line("FINAL_VALUE_FEE", "5.80", currency=currency),
            fee_line("REGULATORY_OPERATING_FEE", "0.30", currency=currency),
        ]
    )
    total = sum(_pence(str(fee["amount"]["value"])) for fee in fee_rows)
    row: dict[str, Any] = {
        "transactionId": transaction_id,
        "transactionType": "REFUND",
        "transactionStatus": "FUNDS_AVAILABLE",
        "transactionDate": date,
        "amount": {"value": amount, "currency": currency},
        "bookingEntry": "DEBIT",
        "currency": currency,
        "totalFeeBasisAmount": {"value": fee_basis, "currency": currency},
        "orderLineItems": [
            {
                "lineItemId": line_item_id,
                "feeBasisAmount": {"value": fee_basis, "currency": currency},
                "marketplaceFees": fee_rows,
            }
        ],
    }
    if fee_rows:
        row["totalFeeAmount"] = {"value": _money_text(total), "currency": currency}
    if order_id:
        row["orderId"] = order_id
    if payout_id:
        row["payoutId"] = payout_id
    if return_id:
        row["references"] = [{"referenceId": return_id, "referenceType": "RETURN_ID"}]
    return row


def uk_return_payout_transactions(
    payout_id: str = RETURN_PAYOUT_ID,
) -> list[dict[str, Any]]:
    """Production return ``5335088752`` movements plus two production sales.

    The exact shapes verified on ``apiz.ebay.com``: the refund ``-63.42`` + ``6.58`` fee
    credits (movement ``-70.00``), the dispute hold ``-70.00``, its release ``+70.00``, the
    Promoted Listings fee refund ``+0.72`` (``NON_SALE_CHARGE``/``CREDIT``/``AD_FEE``) and the
    ``TRANSFER_FROM`` top-up ``+14.54``. The two net sale credits from payout ``7901262943``
    (``49.73`` + ``5.26`` fees, ``58.72`` + ``11.27`` fees) give buyer-paid gross ``124.98``.

    Signed amounts sum to ``60.29``; refunds are ``-70.00``, selling fees ``16.53 - 6.58 =
    9.95``, ad fees ``-0.72`` and other charges ``0 - 70.00 + 70.00 + 14.54 = 14.54``.
    """
    order_a = "13-15578-21823"
    order_b = "19-15565-10956"
    sales = [
        sale_transaction(
            "TX-RET-SALE-1",
            order_id=order_a,
            line_item_id="LI-RET-1",
            amount="49.73",
            fees=[
                fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.48"),
                fee_line("FINAL_VALUE_FEE", "4.55"),
                fee_line("REGULATORY_OPERATING_FEE", "0.23"),
            ],
            payout_id=payout_id,
            date="2026-12-01T09:12:00.000Z",
        ),
        sale_transaction(
            "TX-RET-SALE-2",
            order_id=order_b,
            line_item_id="LI-RET-2",
            amount="58.72",
            fees=[
                fee_line("FINAL_VALUE_FEE_FIXED_PER_ORDER", "0.48"),
                fee_line("FINAL_VALUE_FEE", "10.50"),
                fee_line("REGULATORY_OPERATING_FEE", "0.29"),
            ],
            payout_id=payout_id,
            date="2026-12-01T10:48:00.000Z",
        ),
    ]
    return [
        *sales,
        debit_transaction(
            "DISPUTE",
            "DISPUTE_HOLD-6797981302",
            amount="70.00",
            order_id="16-15444-64513",
            payout_id=payout_id,
            date="2026-11-30T09:00:27.396Z",
            references=[{"referenceId": "5335088752", "referenceType": "RETURN_ID"}],
        ),
        credit_transaction(
            "CREDIT",
            "DISPUTE_HOLD_REVERSE-6797981302-6693147398",
            amount="70.00",
            order_id="16-15444-64513",
            payout_id=payout_id,
            date="2026-12-02T14:12:25.163Z",
            references=[{"referenceId": "5335088752", "referenceType": "RETURN_ID"}],
        ),
        refund_transaction(payout_id=payout_id),
        credit_transaction(
            "NON_SALE_CHARGE",
            "FEE-10596668033_42",
            amount="0.72",
            payout_id=payout_id,
            date="2026-10-19T16:07:35.033Z",
            memo="Promoted Listings - General fee",
            fee_type="AD_FEE",
            references=[
                {"referenceId": "358767842174", "referenceType": "ITEM_ID"},
                {"referenceId": "17-15290-78187", "referenceType": "ORDER_ID"},
            ],
        ),
        credit_transaction(
            "TRANSFER",
            "REFUND_CHARGE-6765572418",
            amount="14.54",
            payout_id=payout_id,
            date="2026-09-30T12:20:31.790Z",
            memo="TRANSFER_FROM",
        ),
    ]


#: The two production payouts whose shipping-label purchase reuses one ``transactionId``.
COLLISION_PAYOUT_A_ID = "7818939487"  # 9 rows, £6.67
COLLISION_PAYOUT_B_ID = "7824082255"  # 8 rows, £129.87


def uk_collision_payouts() -> list[dict[str, Any]]:
    """The two real payout rows behind :func:`uk_collision_payout_transactions`."""
    return [
        payout_row(
            COLLISION_PAYOUT_A_ID,
            amount="6.67",
            transaction_count=9,
            payout_date="2026-12-03T08:00:00.000Z",
            bank_reference="EBAY-REF-7818939487",
        ),
        payout_row(
            COLLISION_PAYOUT_B_ID,
            amount="129.87",
            transaction_count=8,
            payout_date="2026-12-04T08:00:00.000Z",
            bank_reference="EBAY-REF-7824082255",
        ),
    ]


def _collision_payout_a_transactions() -> list[dict[str, Any]]:
    """Payout ``7818939487`` — 9 rows summing to ``667p`` (£6.67).

    ``3334 + 483 + 1137 + 269 − 240 − 269 − 3240 − 538 − 269``; the ``01-15395-60158`` pair
    (``SHIPPING_LABEL`` ``DEBIT`` ``-2.69`` + ``TRANSFER`` ``CREDIT`` ``+2.69``) sits side by
    side with the debit carrying the order id and the credit carrying only ``TRANSFER_FROM``.
    """
    return [
        debit_transaction(
            "NON_SALE_CHARGE",
            "FEE-8229729949419_11",
            amount="2.40",
            payout_id=COLLISION_PAYOUT_A_ID,
            date="2026-12-03T08:05:00.000Z",
            memo="Promoted Listings - General fee",
            fee_type="AD_FEE",
            references=[{"referenceId": "27-15351-06872", "referenceType": "ORDER_ID"}],
        ),
        sale_transaction(
            "27-15351-06872",
            order_id="27-15351-06872",
            line_item_id="LI-COL-A-1",
            amount="33.34",
            payout_id=COLLISION_PAYOUT_A_ID,
            date="2026-12-03T08:10:00.000Z",
        ),
        debit_transaction(
            "SHIPPING_LABEL",
            "23-15356-94349",
            amount="2.69",
            payout_id=COLLISION_PAYOUT_A_ID,
            date="2026-12-03T08:15:00.000Z",
            memo="Shipping label purchased",
        ),
        sale_transaction(
            "11-15351-03371",
            order_id="11-15351-03371",
            line_item_id="LI-COL-A-2",
            amount="4.83",
            payout_id=COLLISION_PAYOUT_A_ID,
            date="2026-12-03T09:00:00.000Z",
        ),
        debit_transaction(
            "SHIPPING_LABEL",
            "01-15395-60158",
            amount="2.69",
            payout_id=COLLISION_PAYOUT_A_ID,
            order_id="07-15381-56618",
            date="2026-12-03T09:30:00.000Z",
            memo="Shipping label purchased",
        ),
        credit_transaction(
            "TRANSFER",
            "01-15395-60158",
            amount="2.69",
            payout_id=COLLISION_PAYOUT_A_ID,
            date="2026-12-03T09:30:00.000Z",
            memo="TRANSFER_FROM",
        ),
        sale_transaction(
            "19-15362-74118",
            order_id="19-15362-74118",
            line_item_id="LI-COL-A-3",
            amount="11.37",
            payout_id=COLLISION_PAYOUT_A_ID,
            date="2026-12-03T10:15:00.000Z",
        ),
        debit_transaction(
            "NON_SALE_CHARGE",
            "INVOICE-8235485383701_10",
            amount="32.40",
            payout_id=COLLISION_PAYOUT_A_ID,
            date="2026-12-03T11:00:00.000Z",
            memo="2026-10-31 - 2026-11-29",
        ),
        debit_transaction(
            "SHIPPING_LABEL",
            "17-15358-21035",
            amount="5.38",
            payout_id=COLLISION_PAYOUT_A_ID,
            order_id="27-15351-06872",
            date="2026-12-03T11:45:00.000Z",
            memo="Shipping label purchased",
        ),
    ]


def _collision_payout_b_transactions() -> list[dict[str, Any]]:
    """Payout ``7824082255`` — 8 rows summing to ``12987p`` (£129.87).

    ``13171 + 1044 + 913 − 360 − 913 − 720 − 48 − 100``; the ``09-15391-63368`` pair is the
    same shipping-label ``SHIPPING_LABEL`` ``DEBIT`` + ``TRANSFER`` ``CREDIT`` collision.
    """
    return [
        debit_transaction(
            "NON_SALE_CHARGE",
            "FEE-8237296818119_11",
            amount="3.60",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T08:05:00.000Z",
            memo="Promoted Listings - General fee",
            fee_type="AD_FEE",
            references=[{"referenceId": "09-15379-64122", "referenceType": "ORDER_ID"}],
        ),
        sale_transaction(
            "09-15379-64122",
            order_id="09-15379-64122",
            line_item_id="LI-COL-B-1",
            amount="131.71",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T08:20:00.000Z",
        ),
        sale_transaction(
            "05-15383-10271",
            order_id="05-15383-10271",
            line_item_id="LI-COL-B-2",
            amount="10.44",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T08:40:00.000Z",
        ),
        debit_transaction(
            "SHIPPING_LABEL",
            "09-15391-63368",
            amount="9.13",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T09:10:00.000Z",
            memo="Shipping label purchased",
        ),
        credit_transaction(
            "TRANSFER",
            "09-15391-63368",
            amount="9.13",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T09:10:00.000Z",
            memo="TRANSFER_FROM",
        ),
        debit_transaction(
            "NON_SALE_CHARGE",
            "FEE-8237296818120_12",
            amount="7.20",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T10:00:00.000Z",
            memo="eBay store subscription",
        ),
        debit_transaction(
            "NON_SALE_CHARGE",
            "FEE-8237296818121_13",
            amount="0.48",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T10:05:00.000Z",
            memo="International fee",
        ),
        debit_transaction(
            "NON_SALE_CHARGE",
            "FEE-8237296818122_14",
            amount="1.00",
            payout_id=COLLISION_PAYOUT_B_ID,
            date="2026-12-04T10:10:00.000Z",
            memo="Regulatory operating fee",
        ),
    ]


def uk_collision_payout_transactions() -> list[dict[str, Any]]:
    """The 17 real movements of payouts ``7818939487`` and ``7824082255`` — the id collision.

    eBay UK emitted **two rows sharing one ``transactionId``** on each payout: buying a
    shipping label books a ``SHIPPING_LABEL`` ``DEBIT`` and a same-amount ``TRANSFER``
    ``CREDIT`` (``transactionMemo: "TRANSFER_FROM"``) side by side. Keying on the id alone
    overwrote the credit, leaving payout A at ``398p`` instead of ``667p`` and payout B at
    ``12074p`` instead of ``12987p``.
    """
    return [*_collision_payout_a_transactions(), *_collision_payout_b_transactions()]


#: ``getSellerFundsSummary`` answer: Available / Processing / On Hold in GBP.
UK_FUNDS_SUMMARY: dict[str, Any] = {
    "availableFunds": {"value": "412.37", "currency": "GBP"},
    "processingFunds": {"value": "29.29", "currency": "GBP"},
    "onHoldFunds": {"value": "5.00", "currency": "GBP"},
}


FULFILLMENT_POLICIES: dict[str, Any] = {
    "fulfillmentPolicies": [
        {"fulfillmentPolicyId": "60001", "name": "Standard Shipping"},
        {"fulfillmentPolicyId": "60002", "name": "Expedited Shipping"},
    ]
}
PAYMENT_POLICIES: dict[str, Any] = {
    "paymentPolicies": [{"paymentPolicyId": "70001", "name": "Managed payments"}]
}
RETURN_POLICIES: dict[str, Any] = {
    "returnPolicies": [
        {"returnPolicyId": "80001", "name": "30 day returns", "description": "Free returns"}
    ]
}

CATEGORY_TREE: dict[str, Any] = {
    "categoryTreeId": "0",
    "categoryTreeVersion": "134",
    "rootCategoryNode": {
        "category": {"categoryId": "0", "categoryName": "Root"},
        "childCategoryTreeNodes": [
            {
                "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
                "childCategoryTreeNodes": [
                    {"category": {"categoryId": "15687", "categoryName": "Men's T-Shirts"}},
                    {"category": {"categoryId": "15690", "categoryName": "Men's Jeans"}},
                ],
            },
            {"category": {"categoryId": "9355", "categoryName": "Cell Phones"}},
        ],
    },
}

#: ``getCategorySuggestions`` rows matching :data:`CATEGORY_TREE`: one leaf (15687, highest
#: relevancy), one parent (11450, shown disabled by the UI) and a second leaf (15690). The
#: shape copies eBay's own ``categorySuggestions[]`` entries.
CATEGORY_SUGGESTIONS: list[dict[str, Any]] = [
    {
        "category": {"categoryId": "15687", "categoryName": "Men's T-Shirts"},
        "categoryTreeNodeAncestors": [
            {
                "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
                "categoryTreeNodeLevel": 2,
            }
        ],
        "categoryTreeNodeLevel": 3,
        "relevancy": "1.0",
    },
    {
        "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
        "categoryTreeNodeAncestors": [],
        "categoryTreeNodeLevel": 2,
        "relevancy": "0.6",
    },
    {
        "category": {"categoryId": "15690", "categoryName": "Men's Jeans"},
        "categoryTreeNodeAncestors": [
            {
                "category": {"categoryId": "11450", "categoryName": "Clothing & Accessories"},
                "categoryTreeNodeLevel": 2,
            }
        ],
        "categoryTreeNodeLevel": 3,
        "relevancy": "0.5",
    },
]

ITEM_ASPECTS: dict[str, Any] = {
    "aspects": [
        {
            "localizedAspectName": "Brand",
            "aspectConstraint": {
                "aspectRequired": True,
                "aspectMode": "SELECTION_ONLY",
                "aspectDataType": "STRING",
                "itemToAspectCardinality": "SINGLE",
            },
            "aspectValues": [{"localizedValue": "Nike"}, {"localizedValue": "Adidas"}],
        },
        {
            "localizedAspectName": "Size",
            "aspectConstraint": {
                "aspectRequired": False,
                "aspectMode": "FREE_TEXT",
                "itemToAspectCardinality": "MULTI",
            },
            "aspectValues": [],
        },
    ]
}

#: Sell Metadata's answer for a leaf category that publishes only New / Used / For parts —
#: the shape that makes ``USED_GOOD`` invalid (eBay's ``25002``) and ``3000`` the only used
#: grade. ``conditionDescription`` is eBay's own display text, which the dropdown shows.
ITEM_CONDITIONS: dict[str, Any] = {
    "itemConditionPolicies": [
        {
            "categoryId": "15687",
            "categoryTreeId": "0",
            "itemConditions": [
                {"conditionId": 1000, "conditionDescription": "New"},
                {"conditionId": 3000, "conditionDescription": "Used"},
                {"conditionId": 7000, "conditionDescription": "For parts or not working"},
            ],
        }
    ]
}

#: The error body eBay puts *inside* ``responses[]`` for a rejected item.
ITEM_ERROR: dict[str, Any] = {
    "errorId": 25002,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Invalid condition.",
    "longMessage": "The item condition is not valid for this category.",
}

#: The error eBay returned for a GB offer priced in USD (captured verbatim from sandbox).
#: ``bulk_create_offer`` answers ``400`` **with the per-item envelope**, which is exactly why a
#: top-level-``errors[]``-only reader lost the reason and logged a bare "failed with HTTP 400".
OFFER_CURRENCY_ERROR: dict[str, Any] = {
    "errorId": 25016,
    "domain": "API_INVENTORY",
    "subdomain": "Selling",
    "category": "REQUEST",
    "message": "The Invalid currency for channel value is invalid.",
    "inputRefIds": ["currency"],
    "parameters": [{"name": "paramPath", "value": "USD"}],
}

#: eBay's answer when the SKU already has an offer — the error a naive retry trips over.
#: Note it is the same ``25002`` id as :data:`ITEM_ERROR`; only the message distinguishes them.
OFFER_EXISTS_ERROR: dict[str, Any] = {
    "errorId": 25002,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Offer entity already exists.",
    "longMessage": "A user error has occurred. Offer entity already exists.",
}

#: Captured from real eBay: ``GET /sell/inventory/v1/offer`` cannot be walked account-wide, it
#: needs a ``sku``. This is the ``400`` that used to abort a whole inventory sync.
MISSING_SKU_ERROR: dict[str, Any] = {
    "errorId": 25707,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Missing or invalid sku.",
    "longMessage": "A sku is required to search for offers.",
}

#: eBay's ``404`` for a SKU that has an inventory item but no offer yet — a state, not a failure.
OFFER_NOT_FOUND_ERROR: dict[str, Any] = {
    "errorId": 25710,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "Offer not found.",
}

#: eBay's answer to a price-changing ``PUT /offer/{offerId}`` on a **live** offer: the offer is
#: published, so it must be withdrawn before it is repriced. This is the hard reason the stock
#: refresh withdraws first and reprices second.
OFFER_LIVE_UPDATE_ERROR: dict[str, Any] = {
    "errorId": 25109,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "This offer is published; withdraw it before changing its price.",
}

#: eBay's answer to ``bulk_publish_offer`` for an offer that is already live: an offer is either
#: unpublished or published, never published twice.
OFFER_ALREADY_PUBLISHED_ERROR: dict[str, Any] = {
    "errorId": 25010,
    "domain": "API_INVENTORY",
    "category": "REQUEST",
    "message": "The offer is already published.",
}

#: The per-item rejection Sell Marketing's bulk ad endpoints put inside ``responses[]``.
AD_ITEM_ERROR: dict[str, Any] = {
    "errorId": 35002,
    "domain": "API_MARKETING",
    "category": "REQUEST",
    "message": "Ad rejected.",
    "longMessage": "The listing cannot be added to this campaign.",
}

#: Sell Marketing's ``404`` for a campaign id eBay does not hold.
CAMPAIGN_NOT_FOUND_ERROR: dict[str, Any] = {
    "errorId": 35001,
    "domain": "API_MARKETING",
    "category": "REQUEST",
    "message": "Campaign not found.",
}


@dataclass
class FakeEbay:
    """Transport handler plus the knobs each test needs."""

    #: SKUs rejected at the inventory stage (400 inside ``responses[]``).
    rejected_inventory_skus: set[str] = field(default_factory=set)
    #: SKUs rejected at the offer stage.
    rejected_offer_skus: set[str] = field(default_factory=set)
    #: SKUs for which eBay refuses to create an offer because one already exists (``25002``).
    duplicate_offer_skus: set[str] = field(default_factory=set)
    #: Offers eBay already holds, keyed by SKU — what ``GET /sell/inventory/v1/offer`` returns.
    existing_offers: dict[str, str] = field(default_factory=dict)
    #: Extra rows the offer lookup returns as-is (a second marketplace's offer, say).
    extra_offer_rows: list[dict[str, Any]] = field(default_factory=list)
    #: Bodies of every ``PUT /sell/inventory/v1/offer/{offerId}`` this fake received.
    updated_offers: list[dict[str, Any]] = field(default_factory=list)
    #: Offer ids rejected at the publish stage.
    rejected_publish_offer_ids: set[str] = field(default_factory=set)
    #: Queue of status codes returned *before* the success path (rate-limit tests).
    status_sequence: list[int] = field(default_factory=list)
    #: When set, the token endpoint answers with this status code.
    token_failure_status: int | None = None
    #: Error code reported by the token endpoint (``invalid_grant`` / ``invalid_scope``).
    token_failure_error: str = "invalid_grant"
    #: When True, a token request asking for the bare Commerce scope is refused with
    #: ``invalid_scope`` — a refresh token minted before that scope existed.
    token_rejects_commerce_scope: bool = False
    #: When True, a token request asking for ``sell.marketing`` is refused with ``invalid_scope``
    #: — a refresh token minted before P6 (the manager must fall back to the core scopes).
    token_rejects_marketing_scope: bool = False
    #: When set, every Commerce Taxonomy path answers with this status code (default: normal).
    taxonomy_failure_status: int | None = None
    #: When set, ``getCategorySuggestions`` only answers with this status code.
    suggestion_failure_status: int | None = None
    #: Default ``categorySuggestions[]`` rows served for any query.
    category_suggestions: list[dict[str, Any]] = field(
        default_factory=lambda: [dict(row) for row in CATEGORY_SUGGESTIONS]
    )
    #: Per-query overrides (keyed by the normalised, lower-cased ``q``).
    suggestions_by_query: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: When set, Sell Metadata's ``get_item_condition_policies`` answers with this status code.
    metadata_failure_status: int | None = None
    #: The condition policy body ``get_item_condition_policies`` serves.
    item_conditions: dict[str, Any] = field(default_factory=lambda: dict(ITEM_CONDITIONS))
    #: The aspect body ``get_item_aspects_for_category`` serves (tests swap in another category's
    #: vocabulary, e.g. ``Manufacturer Part Number`` instead of ``MPN``).
    item_aspects: dict[str, Any] = field(default_factory=lambda: dict(ITEM_ASPECTS))
    #: When set, the *whole* ``bulk_create_offer`` call fails with this status code (no
    #: per-item results) — the shape eBay uses for a payload it rejects outright.
    offer_failure_status: int | None = None
    #: ``errors[]`` returned with ``offer_failure_status`` (the batch error by default).
    offer_failure_errors: list[dict[str, Any]] | None = None
    #: Plain-text body for ``offer_failure_status`` (an error eBay did not describe as JSON).
    offer_failure_text: str | None = None
    #: Inventory locations that already exist on the account.
    existing_locations: set[str] = field(default_factory=lambda: {"default-location"})
    #: Bodies of every ``POST /sell/inventory/v1/location/{key}`` this fake received.
    created_locations: list[dict[str, Any]] = field(default_factory=list)

    # --- Inventory tab -------------------------------------------------- #
    #: Rows ``GET /sell/inventory/v1/inventory_item`` serves (paginated by the query string).
    inventory_items: list[dict[str, Any]] = field(default_factory=list)
    #: Every offer eBay holds. ``GET /sell/inventory/v1/offer`` is only readable per SKU, so a
    #: lookup filters these by their own ``sku`` field.
    all_offers: list[dict[str, Any]] = field(default_factory=list)
    #: SKUs whose offer lookup eBay rejects (``400`` / ``25707``) — a malformed local SKU.
    rejected_offer_lookup_skus: set[str] = field(default_factory=set)
    #: Rows ``GET /sell/fulfillment/v1/order`` serves.
    orders: list[dict[str, Any]] = field(default_factory=list)
    #: When set, the orders feed answers this status (a missing scope is ``403``).
    orders_failure_status: int | None = None
    #: orderId → the fulfillment records ``GET /order/{id}/shipping_fulfillment`` serves. An
    #: order missing from here answers ``404`` — eBay has no fulfillment for it yet.
    shipping_fulfillments: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    #: orderIds whose ``shipping_fulfillment`` this fake was asked for (the call budget proof).
    shipping_fulfillment_requests: list[str] = field(default_factory=list)
    #: When set, the shipping-fulfillment lookup answers this status instead of a payload.
    shipping_fulfillment_failure_status: int | None = None
    #: Bodies of every ``PUT /sell/inventory/v1/inventory_item/{sku}``.
    written_inventory_items: list[dict[str, Any]] = field(default_factory=list)
    #: Bodies of every ``bulk_update_price_quantity`` call.
    price_quantity_requests: list[dict[str, Any]] = field(default_factory=list)
    #: Offer ids whose ``withdraw`` this fake accepted.
    withdrawn_offers: list[str] = field(default_factory=list)
    #: SKUs the fake refuses in ``bulk_update_price_quantity``.
    rejected_price_quantity_skus: set[str] = field(default_factory=set)
    #: When set, ``withdraw`` answers with this status.
    withdraw_failure_status: int | None = None
    #: Offer ids this fake has published and not yet withdrawn: ``_publish`` adds, ``_withdraw``
    #: removes. A second ``bulk_publish_offer`` of a live offer is refused (``25010``), exactly
    #: as eBay does — an offer is either unpublished or published.
    live_offers: set[str] = field(default_factory=set)
    #: offerId → the listing id its current live listing has. ``_publish`` writes it, ``_withdraw``
    #: pops it and answers with it; a republish gets ``LISTING-{offerId}-2``, a third ``-3``, …
    live_listings: dict[str, str] = field(default_factory=dict)
    #: offerId → how many times this fake has published it (1-based).
    publish_counts: dict[str, int] = field(default_factory=dict)
    #: offerId → the price (``"24.50"``) the offer was created — or last repriced — with.
    offer_prices: dict[str, str] = field(default_factory=dict)
    #: When True, a ``PUT`` that changes the price of a LIVE offer is refused (``25109``): the
    #: refresh must withdraw before it reprices. Opt-in because the inventory drawer's content
    #: edit legitimately ``PUT``s a live offer (copy and price together) in existing tests.
    enforce_withdraw_before_repricing: bool = False
    #: Offer ids whose price-changing ``PUT`` was refused by the rule above.
    rejected_offer_updates: list[str] = field(default_factory=list)

    # --- Promoted Listings (Sell Marketing, P6) -------------------------- #
    #: Campaign rows ``GET /ad_campaign`` and ``GET /ad_campaign/{id}`` serve. A POST appends
    #: to this list, so a test can inspect what was created.
    campaigns: list[dict[str, Any]] = field(default_factory=list)
    #: Ads the fake holds, keyed by SKU: ``{adId, listingId, bidPercentage, adStatus}``.
    ads_by_sku: dict[str, dict[str, Any]] = field(default_factory=dict)
    #: Bodies of every ``bulk_create_ads_by_inventory_reference`` call (strictly validated).
    ad_create_bodies: list[dict[str, Any]] = field(default_factory=list)
    #: Inventory reference ids (SKUs) eBay was asked to remove via ``bulk_delete_ads_*``.
    ad_removed_ids: list[str] = field(default_factory=list)
    #: Bodies of every ``update_bid`` call: ``{campaign_id, ad_id, bidPercentage}``.
    ad_rate_updates: list[dict[str, Any]] = field(default_factory=list)
    #: SKUs the fake rejects per-item in the bulk ad endpoints.
    rejected_ad_skus: set[str] = field(default_factory=set)
    #: When set, every Sell Marketing path answers with this status code.
    marketing_failure_status: int | None = None

    # --- Sell Finances (P9) --------------------------------------------- #
    #: Payout rows ``GET /payout`` and ``GET /payout/{id}`` serve.
    payouts: list[dict[str, Any]] = field(default_factory=list)
    #: Transaction rows ``GET /transaction`` serves.
    transactions: list[dict[str, Any]] = field(default_factory=list)
    #: ``getSellerFundsSummary`` body (Available / Processing / On Hold).
    funds_summary: dict[str, Any] = field(default_factory=lambda: dict(UK_FUNDS_SUMMARY))
    #: When set, every Sell Finances path answers with this status code (403 = no scope).
    finances_failure_status: int | None = None
    #: ``errors[]`` returned with ``finances_failure_status`` (default: the 1100 scope error).
    finances_failure_errors: list[dict[str, Any]] | None = None
    #: When set, only ``seller_funds_summary`` answers with this status code.
    funds_summary_failure_status: int | None = None
    #: When True, ``seller_funds_summary`` answers 204 with no body.
    funds_summary_empty: bool = False
    #: When True, a token request asking for ``sell.finances`` is refused with ``invalid_scope``
    #: — a refresh token minted with Marketing but before P9.
    token_rejects_finances_scope: bool = False
    #: Bodies of every finances request, in arrival order: ``{path, host, params}``.
    finances_requests: list[dict[str, Any]] = field(default_factory=list)

    # --- Comps (Browse item summary search, P5) ------------------------- #
    #: ``itemSummaries[]`` rows the Browse search returns.
    comp_items: list[dict[str, Any]] = field(default_factory=list)
    #: When set, the Browse search answers with this status (403 = no Browse approval).
    comps_failure_status: int | None = None

    requests: list[httpx.Request] = field(default_factory=list)

    # -- Seller Hub mutations ------------------------------------------- #
    def set_quantity(self, sku: str, quantity: int) -> None:
        """Set (or add) the inventory item row's available quantity for ``sku``."""
        for item in self.inventory_items:
            if str(item.get("sku") or "") == sku:
                item.setdefault("availability", {})["shipToLocationAvailability"] = {
                    "quantity": quantity
                }
                return
        self.inventory_items.append(seller_hub_item(sku, quantity=quantity))

    def _store_inventory_item(self, sku: str, body: dict[str, Any]) -> None:
        """Replace the item row for ``sku`` with a ``PUT`` body (creating it when absent)."""
        row = {"sku": sku, **body}
        for index, item in enumerate(self.inventory_items):
            if str(item.get("sku") or "") == sku:
                self.inventory_items[index] = row
                return
        self.inventory_items.append(row)

    def set_offer(self, sku: str, **changes: Any) -> None:
        """Change fields on the offer row for ``sku`` (creating the row when absent)."""
        for row in self.all_offers:
            if str(row.get("sku") or "") == sku:
                row.update(changes)
                return
        row = seller_hub_offer(sku)
        row.update(changes)
        self.all_offers.append(row)

    def remove_listing(self, sku: str) -> None:
        """Forget a SKU entirely: both the item GET and the offer lookup answer 404."""
        self.inventory_items = [
            item for item in self.inventory_items if str(item.get("sku") or "") != sku
        ]
        self.all_offers = [
            row for row in self.all_offers if str(row.get("sku") or "") != sku
        ]

    # -- assertions ------------------------------------------------------ #
    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def count(self, suffix: str) -> int:
        """How many requests hit a path ending in ``suffix``."""
        return sum(1 for path in self.paths if path.endswith(suffix))

    def bulk_call_count(self) -> int:
        """Bulk stage calls only (token exchanges excluded) — the ledger's own metric."""
        return self.count(INVENTORY_PATH) + self.count(OFFER_PATH) + self.count(PUBLISH_PATH)

    @property
    def call_log(self) -> list[str]:
        """Every request in arrival order as ``"METHOD /path"`` — for call-order assertions.

        Token exchanges are included: a test that asserts "withdraw before PUT before publish"
        filters this list (or takes a slice of it), and the order is the same order eBay saw.
        """
        return [f"{request.method} {request.url.path}" for request in self.requests]

    def bodies_for(self, suffix: str) -> list[dict[str, Any]]:
        """Decoded JSON bodies of every request to ``suffix``."""
        bodies = []
        for request in self.requests:
            if request.url.path.endswith(suffix):
                bodies.append(json.loads(request.content or b"{}"))
        return bodies

    @property
    def token_request_scopes(self) -> list[list[str]]:
        """The scope list of every token exchange, in order."""
        return [
            _scopes(request) for request in self.requests if request.url.path.endswith(TOKEN_PATH)
        ]

    @property
    def offer_lookups(self) -> list[dict[str, str]]:
        """Query parameters of every ``GET /sell/inventory/v1/offer`` this fake received."""
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith(OFFERS_PATH)
        ]

    @property
    def condition_lookups(self) -> list[dict[str, str]]:
        """Query parameters of every Sell Metadata condition-policy request."""
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith(CONDITIONS_SUFFIX)
        ]

    @property
    def suggestion_lookups(self) -> list[dict[str, str]]:
        """Query parameters of every ``getCategorySuggestions`` request."""
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith(SUGGESTIONS_SUFFIX)
        ]

    @property
    def ad_lookups(self) -> list[dict[str, str]]:
        """Query parameters of every ``GET /ad_campaign/{id}/ad`` read."""
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith(CAMPAIGN_ADS_SUFFIX)
        ]

    def marketing_count(self) -> int:
        """Requests that reached any Sell Marketing path (token exchanges excluded)."""
        return sum(1 for path in self.paths if "/sell/marketing/" in path)

    def finances_count(self) -> int:
        """Requests that reached any Sell Finances path (token exchanges excluded)."""
        return sum(1 for path in self.paths if "/sell/finances/" in path)

    # -- transport ------------------------------------------------------- #
    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path

        if path.endswith(TOKEN_PATH):
            if self.token_failure_status is not None:
                return httpx.Response(
                    self.token_failure_status,
                    json={"error": self.token_failure_error, "error_description": "rejected"},
                )
            if self.token_rejects_commerce_scope and COMMERCE_SCOPE in _scopes(request):
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_scope",
                        "error_description": "exceeds the scope granted to the client",
                    },
                )
            if self.token_rejects_marketing_scope and MARKETING_SCOPE in _scopes(request):
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_scope",
                        "error_description": "exceeds the scope granted to the client",
                    },
                )
            if self.token_rejects_finances_scope and FINANCES_SCOPE in _scopes(request):
                return httpx.Response(
                    400,
                    json={
                        "error": "invalid_scope",
                        "error_description": "exceeds the scope granted to the client",
                    },
                )
            return httpx.Response(200, json={"access_token": ACCESS_TOKEN, "expires_in": 7200})

        host = request.url.host
        if "/sell/finances/" in path:
            # The Finances API lives on ``apiz``; hitting it on ``api`` is what a wrong base
            # looks like in production, so the fake refuses it exactly as eBay's gateway does.
            if host not in FINANCES_HOSTS:
                return httpx.Response(
                    404,
                    json={
                        "errors": [
                            {
                                "errorId": 404,
                                "message": f"sell/finances must use apiz, got {host}",
                            }
                        ]
                    },
                )
            self.finances_requests.append(
                {
                    "path": path,
                    "host": host,
                    "params": dict(request.url.params),
                    "headers": dict(request.headers),
                }
            )
            return self._finances(request, path)
        if host not in API_HOSTS:
            return httpx.Response(
                404,
                json={"errors": [{"errorId": 404, "message": f"unexpected host {host}"}]},
            )

        if self.status_sequence:
            queued = self.status_sequence.pop(0)
            if queued >= 400:
                return httpx.Response(
                    queued,
                    json={"errors": [{"errorId": 1001, "message": "Try again later."}]},
                    headers={"Retry-After": "0"},
                )

        body = json.loads(request.content or b"{}")
        if "/sell/marketing/" in path:
            return self._marketing(request, path, body)
        if path.endswith(BROWSE_SEARCH_PATH):
            return self._browse()
        if path.endswith(SHIPPING_FULFILLMENT_SUFFIX):
            return self._shipping_fulfillment(path)
        if path.endswith(ORDERS_PATH):
            return self._orders(request)
        if path.endswith(BULK_PRICE_QUANTITY_PATH):
            return self._bulk_price_quantity(body)
        # Withdrawal is checked before the generic ``offer/{id}`` update: both live under
        # ``/sell/inventory/v1/offer/``, and only the suffix tells them apart.
        if path.endswith(WITHDRAW_SUFFIX):
            return self._withdraw(path)
        if INVENTORY_ITEM_PATH in path:
            return self._inventory_item(request, body)
        if "/commerce/taxonomy/" in path:
            invalid = self._taxonomy_request_error(request)
            if invalid is not None:
                return invalid
        if self.taxonomy_failure_status is not None and "/commerce/taxonomy/" in path:

            return httpx.Response(
                self.taxonomy_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        if path.endswith(SUGGESTIONS_SUFFIX):
            return self._category_suggestions(request)
        if path.endswith(CONDITIONS_SUFFIX):
            return self._item_conditions()
        if path.endswith(INVENTORY_PATH):
            return self._inventory(body)
        if path.endswith(OFFER_PATH):
            if self.offer_failure_status is not None:
                return self._offer_failure(body)
            return self._offers(body)
        if path.endswith(PUBLISH_PATH):
            return self._publish(body)
        if path.endswith(OFFERS_PATH):
            return self._offer_lookup(request)
        if f"{OFFERS_PATH}/" in path:
            return self._offer_update(path, body)
        if path.endswith(LOCATION_PATH):
            return httpx.Response(200, json={"locations": self._location_rows()})
        if f"{LOCATION_PATH}/" in path:
            key = path.rsplit("/", 1)[-1]
            self.created_locations.append(body)
            self.existing_locations.add(key)
            return httpx.Response(204)
        if path.endswith(FULFILLMENT_PATH):
            return httpx.Response(200, json=FULFILLMENT_POLICIES)
        if path.endswith(PAYMENT_PATH):
            return httpx.Response(200, json=PAYMENT_POLICIES)
        if path.endswith(RETURN_PATH):
            return httpx.Response(200, json=RETURN_POLICIES)
        if path.endswith(TREE_ID_PATH):
            return httpx.Response(200, json={"categoryTreeId": "0"})
        if path.endswith(ASPECTS_SUFFIX):
            return httpx.Response(200, json=self.item_aspects)
        if TREE_PATH in path:
            return httpx.Response(200, json=CATEGORY_TREE)

        return httpx.Response(
            404, json={"errors": [{"errorId": 404, "message": f"unhandled {path}"}]}
        )

    # -- endpoint implementations ---------------------------------------- #
    def _taxonomy_request_error(self, request: httpx.Request) -> httpx.Response | None:
        """Reject anything eBay would reject with ``400 2004: Invalid request``.

        Every Commerce Taxonomy route the app uses is a ``GET`` with query parameters:
        ``get_default_category_tree_id`` and ``category_tree/{id}`` take ``marketplace_id``,
        ``get_item_aspects_for_category`` takes ``category_id`` and ``getCategorySuggestions``
        takes ``q``. Sending a wrong verb (or a JSON body) must fail tests immediately instead
        of silently answering 200 like the live API's 400 would.
        """
        path = request.url.path
        required: tuple[str, ...] = ()
        if path.endswith(ASPECTS_SUFFIX):
            required = ("category_id",)
        elif path.endswith(SUGGESTIONS_SUFFIX):
            required = ("q",)
        elif path.endswith(TREE_ID_PATH) or TREE_PATH in path:
            required = ("marketplace_id",)
        missing = [
            key for key in required if not str(request.url.params.get(key) or "").strip()
        ]
        if request.method != "GET" or missing or request.content:
            return httpx.Response(
                400, json={"errors": [{"errorId": 2004, "message": "Invalid request"}]}
            )
        return None

    def _item_conditions(self) -> httpx.Response:
        """``get_item_condition_policies`` — the grades one leaf category accepts."""
        if self.metadata_failure_status is not None:
            return httpx.Response(
                self.metadata_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        return httpx.Response(200, json=self.item_conditions)

    def _category_suggestions(self, request: httpx.Request) -> httpx.Response:
        """``getCategorySuggestions`` — per-query rows, with a failure knob for degradation."""
        if self.suggestion_failure_status is not None:
            return httpx.Response(
                self.suggestion_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        query = " ".join(str(request.url.params.get("q") or "").split()).lower()
        rows = self.suggestions_by_query.get(query, self.category_suggestions)
        return httpx.Response(200, json={"categorySuggestions": rows})

    def _inventory(self, body: dict[str, Any]) -> httpx.Response:
        responses = []
        for item in body.get("requests", []):
            sku = str(item.get("sku") or "")
            if sku in self.rejected_inventory_skus:
                responses.append({"statusCode": 400, "sku": sku, "errors": [ITEM_ERROR]})
            else:
                responses.append({"statusCode": 200, "sku": sku})
        return httpx.Response(200, json={"responses": responses})

    def _offers(self, body: dict[str, Any]) -> httpx.Response:
        responses = []
        for offer in body.get("requests", []):
            sku = str(offer.get("sku") or "")
            if sku in self.duplicate_offer_skus:
                # The SKU already has an offer: eBay refuses the create instead of replacing it.
                responses.append({"statusCode": 400, "sku": sku, "errors": [OFFER_EXISTS_ERROR]})
            elif sku in self.rejected_offer_skus:
                responses.append({"statusCode": 400, "sku": sku, "errors": [ITEM_ERROR]})
            else:
                offer_id = f"OFFER-{sku}"
                price = str(
                    ((offer.get("pricingSummary") or {}).get("price") or {}).get("value") or ""
                ).strip()
                if price:
                    self.offer_prices[offer_id] = price
                responses.append({"statusCode": 200, "sku": sku, "offerId": offer_id})
        return httpx.Response(200, json={"responses": responses})

    def _offer_lookup(self, request: httpx.Request) -> httpx.Response:
        """``GET /sell/inventory/v1/offer`` — one SKU's offers; ``sku`` is **not** optional.

        Real eBay cannot page this collection: without a ``sku`` it answers ``400`` /
        ``25707``, which is exactly how a whole sync run used to die.
        """
        sku = str(request.url.params.get("sku") or "").strip()
        if not sku or sku in self.rejected_offer_lookup_skus:
            return httpx.Response(400, json={"errors": [MISSING_SKU_ERROR]})
        rows = self._offers_for_sku(sku, request)
        if not rows:
            # An inventory item with no offer created yet: eBay answers 404, not an empty list.
            return httpx.Response(404, json={"errors": [OFFER_NOT_FOUND_ERROR]})
        return httpx.Response(200, json={"offers": rows, "total": len(rows)})

    def _offers_for_sku(self, sku: str, request: httpx.Request) -> list[dict[str, Any]]:
        """The offers this fake holds for ``sku`` — the pool plus a pre-existing offer."""
        marketplace_id = str(
            request.url.params.get("marketplace_id")
            or request.headers.get("x-ebay-c-marketplace-id")
            or ""
        )
        rows = [dict(row) for row in self.all_offers if str(row.get("sku") or "") == sku]
        offer_id = self.existing_offers.get(sku)
        if offer_id:
            rows.append(
                {
                    "offerId": offer_id,
                    "sku": sku,
                    "marketplaceId": marketplace_id,
                    "status": "UNPUBLISHED",
                }
            )
        rows.extend(dict(row) for row in self.extra_offer_rows)
        return rows


    def _offer_update(self, path: str, body: dict[str, Any]) -> httpx.Response:
        """``PUT /sell/inventory/v1/offer/{offerId}`` — eBay answers ``204`` with no body.

        With ``enforce_withdraw_before_repricing`` on, a price change on a *live* offer is
        refused (``25109``): the offer has to be withdrawn first, which is the invariant the
        stock refresh is built around. A content-only replace of a live offer still succeeds.
        """
        offer_id = path.rsplit("/", 1)[-1]
        price = str(
            ((body.get("pricingSummary") or {}).get("price") or {}).get("value") or ""
        ).strip()
        current = self.offer_prices.get(offer_id)
        if (
            self.enforce_withdraw_before_repricing
            and offer_id in self.live_offers
            and price
            and current is not None
            and price != current
        ):
            self.rejected_offer_updates.append(offer_id)
            return httpx.Response(400, json={"errors": [OFFER_LIVE_UPDATE_ERROR]})
        if price:
            self.offer_prices[offer_id] = price
        self.updated_offers.append({"offerId": offer_id, **body})
        return httpx.Response(204)

    # -- inventory management -------------------------------------------- #
    def _page(
        self, rows: list[dict[str, Any]], request: httpx.Request, key: str
    ) -> httpx.Response:
        """Serve one ``limit``/``offset`` window, exactly as eBay's collections do."""
        limit = max(1, _as_int(request.url.params.get("limit"), default=100))
        offset = max(0, _as_int(request.url.params.get("offset"), default=0))
        window = rows[offset : offset + limit]
        return httpx.Response(
            200, json={key: window, "total": len(rows), "size": len(window), "offset": offset}
        )

    def _inventory_item(self, request: httpx.Request, body: dict[str, Any]) -> httpx.Response:
        """The item collection (``GET``), one item (``GET``) and a replace (``PUT``)."""
        sku = request.url.path[len(INVENTORY_ITEM_PATH) :].strip("/")
        if request.method == "PUT":
            self.written_inventory_items.append({"sku": sku, **body})
            # `PUT` is a full replace, so the stored row *becomes* the body — otherwise a
            # push-then-sync test would read back the pre-edit item and prove nothing.
            self._store_inventory_item(sku, body)
            return httpx.Response(204)
        if not sku:
            return self._page(self.inventory_items, request, "inventoryItems")
        for item in self.inventory_items:
            if str(item.get("sku") or "") == sku:
                return httpx.Response(200, json=item)
        return httpx.Response(
            404, json={"errors": [{"errorId": 25710, "message": "Item not found."}]}
        )

    def _bulk_price_quantity(self, body: dict[str, Any]) -> httpx.Response:
        """``POST /bulk_update_price_quantity`` — the one call an inline edit spends.

        The two halves of a quantity are held by two different eBay resources, and the fake
        keeps them independent exactly as eBay does: ``shipToLocationAvailability.quantity`` on
        the request rewrites the *inventory item* (what ``GET /inventory_item`` and a catalogue
        sync read back) and ``offers[].availableQuantity`` rewrites the *offer*. A request that
        carries only one of them leaves the other at its old count — which is precisely the
        bug that made a quantity edit look saved and then get reverted by the next sync.
        """
        self.price_quantity_requests.append(body)
        responses = []
        for entry in body.get("requests", []):
            sku = str(entry.get("sku") or "")
            if sku in self.rejected_price_quantity_skus:
                responses.append({"statusCode": 400, "sku": sku, "errors": [ITEM_ERROR]})
                continue
            self._apply_price_quantity(entry, sku)
            responses.append({"statusCode": 200, "sku": sku})
        return httpx.Response(200, json={"responses": responses})

    def _apply_price_quantity(self, entry: dict[str, Any], sku: str) -> None:
        """Apply one ``bulk_update_price_quantity`` request to whichever stores it names."""
        availability = entry.get("shipToLocationAvailability")
        if isinstance(availability, dict):
            item_quantity = availability.get("quantity")
            if isinstance(item_quantity, int):
                self.set_quantity(sku, item_quantity)
        for offer in entry.get("offers") or []:
            available = offer.get("availableQuantity")
            if not isinstance(available, int):
                continue
            offer_id = str(offer.get("offerId") or "")
            for row in self.all_offers:
                if str(row.get("offerId") or "") == offer_id:
                    row["availableQuantity"] = available
                    break
            else:
                # The offer itself lives on eBay even when a test never seeded a row for it.
                self.set_offer(sku, offerId=offer_id, availableQuantity=available)

    def _withdraw(self, path: str) -> httpx.Response:
        """``POST /offer/{offerId}/withdraw`` — ends the offer and answers its ``listingId``."""
        if self.withdraw_failure_status is not None:
            return httpx.Response(
                self.withdraw_failure_status,
                json={"errors": [{"errorId": 25709, "message": "Cannot withdraw offer."}]},
            )
        offer_id = path.split("/")[-2]
        self.withdrawn_offers.append(offer_id)
        listing_id = self.live_listings.pop(offer_id, f"LISTING-{offer_id}")
        self.live_offers.discard(offer_id)
        return httpx.Response(200, json={"listingId": listing_id})

    def _browse(self) -> httpx.Response:
        """``GET /buy/browse/v1/item_summary/search`` — live asking prices only (P5)."""
        if self.comps_failure_status is not None:
            return httpx.Response(
                self.comps_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        return httpx.Response(
            200,
            json={"itemSummaries": self.comp_items, "total": len(self.comp_items)},
        )

    # -- Sell Finances (P9) ---------------------------------------------- #
    def _finances(self, request: httpx.Request, path: str) -> httpx.Response:
        """Sell Finances routes, strict about the things real eBay rejects.

        Only ``GET`` on the ``apiz`` host with the marketplace header and a ``filter`` on the
        collections: a wrong verb, missing header or missing filter is a 400, not a silent 200.
        """
        if self.finances_failure_status is not None:
            errors = self.finances_failure_errors or [
                {"errorId": 1100, "message": "Insufficient permissions."}
            ]
            return httpx.Response(self.finances_failure_status, json={"errors": errors})
        if request.method != "GET" or request.content:
            return self._bad_request()
        marketplace = str(request.headers.get("x-ebay-c-marketplace-id") or "").strip().upper()
        if marketplace not in {
            "EBAY_AU",
            "EBAY_CA",
            "EBAY_DE",
            "EBAY_ES",
            "EBAY_FR",
            "EBAY_GB",
            "EBAY_IT",
            "EBAY_US",
        }:
            return self._bad_request()
        if path in {PAYOUTS_PATH, TRANSACTIONS_PATH}:
            if not str(request.url.params.get("filter") or "").strip():
                return self._bad_request()
        if path == PAYOUTS_PATH:
            return self._page(self.payouts, request, "payouts")
        if path == TRANSACTIONS_PATH:
            return self._page(self.transactions, request, "transactions")
        if path == FUNDS_SUMMARY_PATH:
            if self.funds_summary_failure_status is not None:
                return httpx.Response(
                    self.funds_summary_failure_status,
                    json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
                )
            if self.funds_summary_empty:
                return httpx.Response(204)
            return httpx.Response(200, json=self.funds_summary)
        if path.startswith(f"{PAYOUTS_PATH}/"):
            payout_id = path.rsplit("/", 1)[-1]
            for row in self.payouts:
                if str(row.get("payoutId") or "") == payout_id:
                    return httpx.Response(200, json=row)
            return httpx.Response(
                404, json={"errors": [{"errorId": 404, "message": "Payout not found."}]}
            )
        return httpx.Response(
            404, json={"errors": [{"errorId": 404, "message": f"unhandled {path}"}]}
        )

    # -- Promoted Listings (Sell Marketing v1) --------------------------- #
    def _marketing(
        self, request: httpx.Request, path: str, body: dict[str, Any]
    ) -> httpx.Response:
        """Sell Marketing routes, validated as strictly as real eBay validates them.

        The 400s here are the whole point: a wrong verb, the single-item ``create_ads`` path, a
        ``campaignCriterion`` on a manual campaign, a non-1-decimal ``bidPercentage`` or a
        missing ``listing_ids`` filter must fail the test loudly instead of answering 200.
        """
        if self.marketing_failure_status is not None:
            return httpx.Response(
                self.marketing_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        invalid = self._marketing_request_error(request, path, body)
        if invalid is not None:
            return invalid
        if path.endswith(BULK_CREATE_ADS_SUFFIX):
            return self._ad_create(path, body)
        if path.endswith(BULK_DELETE_ADS_SUFFIX):
            return self._ad_delete(path, body)
        if path.endswith(UPDATE_BID_SUFFIX):
            return self._ad_update_bid(path, body)
        if path.endswith(CAMPAIGN_ADS_SUFFIX):
            return self._ad_read(request, path)
        if path == AD_CAMPAIGN_COLLECTION:
            if request.method == "POST":
                return self._campaign_create(body)
            return self._campaign_list(request)
        return self._campaign_get(path)

    def _bad_request(self) -> httpx.Response:
        return httpx.Response(
            400, json={"errors": [{"errorId": 2004, "message": "Invalid request."}]}
        )

    def _marketing_request_error(
        self, request: httpx.Request, path: str, body: dict[str, Any]
    ) -> httpx.Response | None:
        """Reject any request real eBay would reject with ``2004 Invalid request``."""
        method = request.method
        params = request.url.params
        if path.endswith(BULK_CREATE_ADS_SUFFIX):
            if method != "POST":
                return self._bad_request()
            requests = body.get("requests")
            if not isinstance(requests, list) or not requests:
                return self._bad_request()
            for entry in requests:
                if not isinstance(entry, dict):
                    return self._bad_request()
                if not str(entry.get("inventoryReferenceId") or "").strip():
                    return self._bad_request()
                if entry.get("inventoryReferenceType") != "INVENTORY_ITEM":
                    return self._bad_request()
                bid = entry.get("bidPercentage")
                if not isinstance(bid, str) or not _ONE_DECIMAL.fullmatch(bid):
                    return self._bad_request()
                if set(entry) - {
                    "inventoryReferenceId",
                    "inventoryReferenceType",
                    "bidPercentage",
                }:
                    return self._bad_request()
            return None
        if path.endswith(BULK_DELETE_ADS_SUFFIX):
            if method != "POST":
                return self._bad_request()
            requests = body.get("requests")
            if not isinstance(requests, list) or not requests:
                return self._bad_request()
            for entry in requests:
                if not isinstance(entry, dict):
                    return self._bad_request()
                if not str(entry.get("inventoryReferenceId") or "").strip():
                    return self._bad_request()
                if entry.get("inventoryReferenceType") != "INVENTORY_ITEM":
                    return self._bad_request()
                if set(entry) != {"inventoryReferenceId", "inventoryReferenceType"}:
                    return self._bad_request()
            return None
        if path.endswith(UPDATE_BID_SUFFIX):
            if method != "POST" or set(body) != {"bidPercentage"}:
                return self._bad_request()
            bid = body.get("bidPercentage")
            if not isinstance(bid, str) or not _ONE_DECIMAL.fullmatch(bid):
                return self._bad_request()
            return None
        if path.endswith(CAMPAIGN_ADS_SUFFIX):
            if method != "GET" or request.content:
                return self._bad_request()
            if not str(params.get("listing_ids") or "").strip():
                return self._bad_request()
            return None
        if path == AD_CAMPAIGN_COLLECTION:
            if method == "POST":
                return self._campaign_create_error(body)
            if method != "GET" or request.content:
                return self._bad_request()
            if not str(params.get("campaign_name") or "").strip():
                return self._bad_request()
            return None
        # /sell/marketing/v1/ad_campaign/{campaign_id}
        if method != "GET" or request.content or "/" in path[len(AD_CAMPAIGN_PREFIX) :]:
            return self._bad_request()
        return None

    def _campaign_create_error(self, body: dict[str, Any]) -> httpx.Response | None:
        """A manual CPS campaign: ``fundingStrategy`` CPS, ISO UTC ``startDate``, no criterion."""
        if "campaignCriterion" in body:
            return self._bad_request()
        if not str(body.get("campaignName") or "").strip():
            return self._bad_request()
        if not str(body.get("marketplaceId") or "").strip():
            return self._bad_request()
        funding = body.get("fundingStrategy")
        if not isinstance(funding, dict) or funding.get("fundingModel") != FUNDING_MODEL_CPS:
            return self._bad_request()
        start = body.get("startDate")
        if not isinstance(start, str) or not (
            start.endswith("Z") or start.endswith("+00:00") or start.endswith(".000Z")
        ):
            return self._bad_request()
        return None

    def _campaign_create(self, body: dict[str, Any]) -> httpx.Response:
        next_number = len(self.campaigns) + 1
        row = {
            "campaignId": f"CAMPAIGN-{next_number}",
            "campaignName": body["campaignName"],
            "fundingStrategy": {"fundingModel": FUNDING_MODEL_CPS},
            "campaignStatus": "RUNNING",
            "marketplaceId": body["marketplaceId"],
            "startDate": body["startDate"],
        }
        self.campaigns.append(row)
        return httpx.Response(201, json=row)

    def _campaign_list(self, request: httpx.Request) -> httpx.Response:
        wanted = str(request.url.params.get("campaign_name") or "").strip().lower()
        rows = [
            dict(row)
            for row in self.campaigns
            if wanted in str(row.get("campaignName") or "").lower()
        ]
        return httpx.Response(200, json={"campaigns": rows, "total": len(rows)})

    def _campaign_by_id(self, campaign_id: str) -> dict[str, Any] | None:
        for row in self.campaigns:
            if str(row.get("campaignId") or "") == campaign_id:
                return row
        return None

    def _campaign_get(self, path: str) -> httpx.Response:
        campaign_id = path[len(AD_CAMPAIGN_PREFIX) :].strip("/")
        row = self._campaign_by_id(campaign_id)
        if row is None:
            return httpx.Response(404, json={"errors": [CAMPAIGN_NOT_FOUND_ERROR]})
        return httpx.Response(200, json=dict(row))

    def _campaign_from_path(self, path: str) -> str:
        parts = path.split("/")
        try:
            index = parts.index("ad_campaign")
        except ValueError:  # pragma: no cover - only called on validated marketing paths
            return ""
        return parts[index + 1] if index + 1 < len(parts) else ""

    def _ad_create(self, path: str, body: dict[str, Any]) -> httpx.Response:
        self.ad_create_bodies.append(body)
        campaign_id = self._campaign_from_path(path)
        if self._campaign_by_id(campaign_id) is None:
            return httpx.Response(404, json={"errors": [CAMPAIGN_NOT_FOUND_ERROR]})
        responses: list[dict[str, Any]] = []
        for entry in body.get("requests", []):
            sku = str(entry.get("inventoryReferenceId") or "")
            if sku in self.rejected_ad_skus:
                responses.append(
                    {
                        "statusCode": 400,
                        "inventoryReferenceId": sku,
                        "inventoryReferenceType": "INVENTORY_ITEM",
                        "errors": [AD_ITEM_ERROR],
                    }
                )
                continue
            ad_id = f"AD-{sku}"
            # Same listing id the fake's publish stage hands back, so read-back lines up.
            self.ads_by_sku[sku] = {
                "adId": ad_id,
                "listingId": f"LISTING-OFFER-{sku}",
                "bidPercentage": entry["bidPercentage"],
                "adStatus": "ACTIVE",
            }
            responses.append(
                {
                    "statusCode": 200,
                    "inventoryReferenceId": sku,
                    "inventoryReferenceType": "INVENTORY_ITEM",
                    "adId": ad_id,
                }
            )
        return httpx.Response(200, json={"responses": responses})

    def _ad_delete(self, path: str, body: dict[str, Any]) -> httpx.Response:
        campaign_id = self._campaign_from_path(path)
        if self._campaign_by_id(campaign_id) is None:
            return httpx.Response(404, json={"errors": [CAMPAIGN_NOT_FOUND_ERROR]})
        responses: list[dict[str, Any]] = []
        for entry in body.get("requests", []):
            sku = str(entry.get("inventoryReferenceId") or "")
            self.ad_removed_ids.append(sku)
            if sku in self.rejected_ad_skus:
                responses.append(
                    {
                        "statusCode": 400,
                        "inventoryReferenceId": sku,
                        "inventoryReferenceType": "INVENTORY_ITEM",
                        "errors": [AD_ITEM_ERROR],
                    }
                )
                continue
            self.ads_by_sku.pop(sku, None)
            responses.append(
                {
                    "statusCode": 200,
                    "inventoryReferenceId": sku,
                    "inventoryReferenceType": "INVENTORY_ITEM",
                }
            )
        return httpx.Response(200, json={"responses": responses})

    def _ad_read(self, request: httpx.Request, path: str) -> httpx.Response:
        campaign_id = self._campaign_from_path(path)
        if self._campaign_by_id(campaign_id) is None:
            return httpx.Response(404, json={"errors": [CAMPAIGN_NOT_FOUND_ERROR]})
        wanted = {
            part.strip()
            for part in str(request.url.params.get("listing_ids") or "").split(",")
            if part.strip()
        }
        ads = [
            {"campaignId": campaign_id, **ad}
            for ad in self.ads_by_sku.values()
            if str(ad.get("listingId") or "") in wanted
        ]
        return httpx.Response(200, json={"ads": ads, "total": len(ads)})

    def _ad_update_bid(self, path: str, body: dict[str, Any]) -> httpx.Response:
        parts = path.split("/")
        ad_id = parts[-2] if len(parts) >= 2 else ""
        campaign_id = self._campaign_from_path(path)
        found: dict[str, Any] | None = None
        for ad in self.ads_by_sku.values():
            if str(ad.get("adId") or "") == ad_id:
                found = ad
                break
        if found is None:
            return httpx.Response(
                404,
                json={"errors": [{"errorId": 35003, "message": "Ad not found."}]},
            )
        found["bidPercentage"] = body["bidPercentage"]
        self.ad_rate_updates.append(
            {"campaign_id": campaign_id, "ad_id": ad_id, "bidPercentage": body["bidPercentage"]}
        )
        return httpx.Response(204)




    def _orders(self, request: httpx.Request) -> httpx.Response:
        """``GET /sell/fulfillment/v1/order`` — the sales window (403 when scope is missing)."""
        if self.orders_failure_status is not None:
            return httpx.Response(
                self.orders_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        return self._page(self.orders, request, "orders")

    def _shipping_fulfillment(self, path: str) -> httpx.Response:
        """``GET /sell/fulfillment/v1/order/{orderId}/shipping_fulfillment`` (one metered call).

        An order the test did not seed answers ``404`` — exactly what eBay says for an order with
        no fulfillment record yet — so a caller that forgot to seed the parcel is visible rather
        than silently plausible.
        """
        order_id = unquote(path.split("/order/", 1)[-1].split("/", 1)[0])
        self.shipping_fulfillment_requests.append(order_id)
        if self.shipping_fulfillment_failure_status is not None:
            return httpx.Response(
                self.shipping_fulfillment_failure_status,
                json={"errors": [{"errorId": 1100, "message": "Insufficient permissions."}]},
            )
        rows = self.shipping_fulfillments.get(order_id)
        if not rows:
            return httpx.Response(
                404, json={"errors": [{"errorId": 30000, "message": "Fulfillment not found."}]}
            )
        return httpx.Response(200, json={"fulfillments": rows})


    def _offer_failure(self, body: dict[str, Any]) -> httpx.Response:
        """A rejected batch: HTTP 4xx **with** eBay's per-item ``responses[]`` envelope."""
        status = int(self.offer_failure_status or 400)
        if self.offer_failure_text is not None:
            return httpx.Response(status, text=self.offer_failure_text)
        errors = self.offer_failure_errors or [OFFER_CURRENCY_ERROR]
        return httpx.Response(
            status,
            json={
                "responses": [
                    {
                        "statusCode": status,
                        "sku": str(offer.get("sku") or ""),
                        "marketplaceId": offer.get("marketplaceId"),
                        "format": offer.get("format"),
                        "warnings": [],
                        "errors": errors,
                    }
                    for offer in body.get("requests", [])
                ]
            },
        )

    def _location_rows(self) -> list[dict[str, Any]]:
        return [
            {"merchantLocationKey": key, "name": key, "merchantLocationStatus": "ENABLED"}
            for key in sorted(self.existing_locations)
        ]

    def _publish(self, body: dict[str, Any]) -> httpx.Response:
        """``bulk_publish_offer`` — a first publish is ``LISTING-{offerId}``, a republish adds
        ``-2`` (``-3``, …). publishing an offer that is already live is refused."""
        responses = []
        for entry in body.get("requests", []):
            offer_id = str(entry.get("offerId") or "")
            if offer_id in self.rejected_publish_offer_ids:
                responses.append({"statusCode": 400, "offerId": offer_id, "errors": [ITEM_ERROR]})
            elif offer_id in self.live_offers:
                responses.append(
                    {
                        "statusCode": 400,
                        "offerId": offer_id,
                        "errors": [OFFER_ALREADY_PUBLISHED_ERROR],
                    }
                )
            else:
                count = self.publish_counts.get(offer_id, 0) + 1
                self.publish_counts[offer_id] = count
                listing_id = (
                    f"LISTING-{offer_id}" if count == 1 else f"LISTING-{offer_id}-{count}"
                )
                self.live_offers.add(offer_id)
                self.live_listings[offer_id] = listing_id
                responses.append(
                    {"statusCode": 200, "offerId": offer_id, "listingId": listing_id}
                )
        return httpx.Response(200, json={"responses": responses})


def comp_row(
    title: str,
    price: str,
    *,
    condition: str = "Used",
    currency: str = "GBP",
    url: str = "https://www.ebay.co.uk/itm/1",
    country: str = "GB",
) -> dict[str, Any]:
    """One Browse ``itemSummaries[]`` row, shaped like eBay's own answer (P5 comps)."""
    return {
        "itemId": "v1|1|0",
        "title": title,
        "price": {"value": price, "currency": currency},
        "condition": condition,
        "itemWebUrl": url,
        "image": {"imageUrl": "https://i.ebayimg.com/images/g/1/s-l225.jpg"},
        "itemLocation": {"country": country},
    }


#: The opaque JWE a test signing key carries (eBay's is a long encrypted blob; any string works).
SIGNING_JWE = "fake-signing-jwe"


@dataclass(frozen=True)
class SigningKey:
    """A fresh Ed25519 key pair in the shapes ``.env`` stores (test-only, never an eBay key)."""

    private_key: Ed25519PrivateKey
    jwe: str = SIGNING_JWE

    @property
    def private_key_b64(self) -> str:
        """``EBAY_SIGNING_PRIVATE_KEY``: base64 PKCS#8 DER, exactly as eBay returns it."""
        der = self.private_key.private_bytes(
            encoding=serialization.Encoding.DER,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        return base64.b64encode(der).decode("ascii")

    @property
    def public_key(self) -> Ed25519PublicKey:
        return self.private_key.public_key()

    def settings(self, **overrides: Any) -> Settings:
        """``make_settings`` with this key wired into the three signing fields."""
        values: dict[str, Any] = {
            "ebay_signing_key_id": "KEY-TEST-1",
            "ebay_signing_jwe": self.jwe,
            "ebay_signing_private_key": self.private_key_b64,
        }
        values.update(overrides)
        return make_settings(**values)


def make_signing_key() -> SigningKey:
    """A fresh Ed25519 key pair — the signing counterpart of :func:`make_settings`."""
    return SigningKey(private_key=Ed25519PrivateKey.generate())


def signature_created(headers: Mapping[str, str]) -> int:
    """The ``created`` timestamp inside a ``Signature-Input`` header (``-1`` when absent)."""
    lookup = {str(key).lower(): str(value) for key, value in headers.items()}
    match = re.search(r"created=(\d+)", lookup.get("signature-input", ""))
    return int(match.group(1)) if match else -1


def verify_signature(
    key: SigningKey,
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None = None,
) -> None:
    """Assert the RFC 9421 headers carry a valid Ed25519 signature for ``key``.

    Raises (``InvalidSignature``) when the signature does not verify, so a test that calls this
    is proving the base eBay would rebuild — not trusting the signer to report its own honesty.
    """
    lookup = {str(header).lower(): str(value) for header, value in headers.items()}
    encoded = lookup.get("signature", "").removeprefix("sig1=").strip(":")
    base = signing.build_signature_base(
        method, url, created=signature_created(lookup), jwe=key.jwe, body=body
    )
    key.public_key.verify(base64.b64decode(encoded), base.encode("ascii"))


def make_client(fake: FakeEbay, settings: Settings) -> EbayClient:
    """An ``EbayClient`` wired to the fake transport (still the real client code)."""
    http_client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return EbayClient(settings, http_client=http_client)


def make_settings(**overrides: Any) -> Settings:
    """Settings with eBay credentials and resolved policies, and no retry sleeps."""
    values: dict[str, Any] = {
        "ebay_env": "sandbox",
        "ebay_client_id": "test-client-id",
        "ebay_client_secret": "test-client-secret",
        "ebay_refresh_token": "test-refresh-token",
        "ebay_marketplace_id": "EBAY_US",
        "ebay_category_tree_id": "0",
        "ebay_merchant_location_key": "default-location",
        "ebay_merchant_location_name": "Test warehouse",
        "ebay_merchant_location_city": "New York",
        "ebay_merchant_location_postal_code": "10001",
        "ebay_fulfillment_policy_id": "ENV-FULFILLMENT",
        "ebay_payment_policy_id": "ENV-PAYMENT",
        "ebay_return_policy_id": "ENV-RETURN",
        "ebay_bulk_chunk_size": 25,
        "ebay_sync_page_size": 100,
        "ebay_sync_max_pages": 20,
        "ebay_sales_lookback_days": 60,
        "ebay_sync_missing_grace_minutes": 60,
        "ebay_max_retries": 1,
        "ebay_retry_backoff_seconds": 0.0,
        "ebay_max_images_per_listing": 12,
        # Blank unless a test opts in with ``make_signing_key()``: unsigned is the default.
        "ebay_signing_key_id": "",
        "ebay_signing_jwe": "",
        "ebay_signing_private_key": "",
        "r2_key_prefix": "ebay/",
    }
    values.update(overrides)
    return Settings(**values)


def make_storage() -> LocalFakeStorage:
    """A fresh fake image host (per test, so ``upload_count`` starts at zero)."""
    return LocalFakeStorage()


__all__ = [
    "ACCESS_TOKEN",
    "AD_CAMPAIGN_COLLECTION",
    "AD_CAMPAIGN_PREFIX",
    "AD_ITEM_ERROR",
    "API_HOSTS",
    "ASPECTS_PATH",
    "ASPECTS_SUFFIX",
    "BROWSE_SEARCH_PATH",
    "BULK_CREATE_ADS_SUFFIX",
    "BULK_DELETE_ADS_SUFFIX",
    "BULK_PRICE_QUANTITY_PATH",
    "CAMPAIGN_ADS_SUFFIX",
    "CAMPAIGN_NOT_FOUND_ERROR",
    "CATEGORY_SUGGESTIONS",
    "CATEGORY_TREE",
    "COLLISION_PAYOUT_A_ID",
    "COLLISION_PAYOUT_B_ID",
    "COMMERCE_SCOPE",
    "CONDITIONS_SUFFIX",
    "FINANCES_HOSTS",
    "FINANCES_SCOPE",
    "FULFILLMENT_POLICIES",
    "FULFILLMENT_PATH",
    "FUNDS_SUMMARY_PATH",
    "FakeEbay",
    "INVENTORY_ITEM_PATH",
    "INVENTORY_PATH",
    "ITEM_ASPECTS",
    "ITEM_CONDITIONS",
    "ITEM_ERROR",
    "LOCATION_PATH",
    "MARKETING_SCOPE",
    "MISSING_SKU_ERROR",
    "OFFER_CURRENCY_ERROR",
    "OFFER_EXISTS_ERROR",
    "OFFER_NOT_FOUND_ERROR",
    "OFFER_PATH",
    "OFFERS_PATH",
    "ORDERS_PATH",
    "PAYMENT_POLICIES",
    "PAYMENT_PATH",
    "PAYOUTS_PATH",
    "PUBLISH_PATH",
    "RETURN_PAYOUT_ID",
    "RETURN_POLICIES",
    "RETURN_PATH",
    "SIGNING_JWE",
    "SUGGESTIONS_SUFFIX",
    "TOKEN_PATH",
    "TRANSACTIONS_PATH",
    "TREE_ID_PATH",
    "TREE_PATH",
    "UK_FUNDS_SUMMARY",
    "UPDATE_BID_SUFFIX",
    "WITHDRAW_SUFFIX",
    "campaign_row",
    "comp_row",
    "credit_transaction",
    "debit_transaction",
    "fee_line",
    "refund_transaction",
    "SigningKey",
    "make_client",
    "make_settings",
    "make_signing_key",
    "make_storage",
    "payout_row",
    "sale_transaction",
    "seller_hub_item",
    "seller_hub_offer",
    "ship_to_contact",
    "signature_created",
    "uk_collision_payout_transactions",
    "uk_collision_payouts",
    "uk_payout_transactions",
    "uk_return_payout_transactions",
    "verify_signature",
]

