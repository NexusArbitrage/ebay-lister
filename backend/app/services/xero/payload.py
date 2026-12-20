"""Pure Xero document building — payout invoice/bill lines, split-month rollover, COGS journal.

No database, no HTTP: everything here is arithmetic on a payout row, its transactions (with
fee lines) and the normalised ``accounting.xero_mapping`` document, so the exact JSON bodies
the API would send are unit-testable without a fake Xero server.

**The mapping** (``LMB40``-``LMB49``, taken from a real LinkMyBooks chart of accounts):

* ``sales`` LMB40 eBay Sales ``OUTPUT2`` — buyer-paid gross on UK ``SALE`` rows;
* ``refunds`` LMB41 eBay Refunds ``OUTPUT2`` — gross ``REFUND`` rows (negative);
* ``shipping`` LMB42 / ``shipping_refunds`` LMB43 ``OUTPUT2`` — reserved (eBay's payload has
  no separate buyer-paid shipping amount, so nothing is routed here);
* ``fees`` LMB44 eBay Fees ``INPUT2`` — every fee line **and** balance-deducted eBay shipping
  labels (InPost / Royal Mail Tracked 48 carry 20% UK VAT);
* ``clearing`` LMB45 eBay Dispute Reserved Balances ``NONE`` — dispute holds, hold releases
  and ``TRANSFER`` top-ups (``other_charges_cents``);
* ``rollover`` LMB46 eBay Split Month Rollovers ``NONE`` — the split-month balancing line ONLY;
* ``sales_tax`` LMB47 ``NONE`` — reserved (eBay-collected tax is informational only);
* ``loans`` LMB48 / ``purchases`` LMB49 ``NONE`` — never used (never COGS).

Export (GSP/eIS) ``SALE``/``REFUND`` rows — orders named in ``zero_rated_orders`` — override the
line's tax type with ``export_tax_type`` (``ZERORATEDOUTPUT``) while keeping the ``LMB40``/``LMB41``
account. Fee lines are **itemized** (Final Value Fee, Final Value Fee Fixed Per Order, Regulatory
Operating Fee, Advertisement Fee, Shipping labels, Other Fees) and use ``signed_fee_cents`` so a
refund's returned fees and an ad-fee credit net their own fee line down.

**The line algebra** is the payout identity exactly: ``gross sales + refunds − Σ fee lines +
shipping labels + other charges == payout amount`` (an ``NON_SALE_CHARGE`` whose amount *is* its
fee nets to zero in ``other`` because the movement adds the fee lines back). With
``LineAmountTypes: "Inclusive"`` the lines' ``UnitAmount``s sum to the bank deposit —
``124.98 − 0.52 − 0.96 − 5.52 − 5.38 − 15.05 == 97.55`` for payout ``7901262943``.

**Split-month rollovers** (LinkMyBooks style, two documents): when transactions fall in the
calendar month *before* the payout's (Europe/London for every transaction type):

* ``rollover_prev`` — dated the **last day of Month 1**, Month 1's real lines (real
  ``LMB40``/``LMB41``/``LMB44``/``LMB45`` codes and real VAT) plus the balancing ``LMB46``
  (``NONE``) line so the total is **£0.00**; reference ``(£0.00) eBay-{payout_id}-M1``;
* ``payout`` — dated **``payout_date``**, Month 2's lines plus the exact opposite ``LMB46`` line
  so ``LMB46`` nets to zero across the pair and the total is the bank deposit; reference
  ``(£{total}) eBay-{payout_id}``.

A span of three or more months (or a later month) is flagged for manual review and the push is
blocked.

**Header fields**: ``Date = DueDate = payout_date`` (Xero requires a due date for an
``AUTHORISED`` invoice) and ``Status = XERO_PUSH_STATUS`` (``AUTHORISED`` by default, ``DRAFT``
optional). The identifier is ``(£{amount}) eBay-{payout_id}`` (``(-£{abs}) eBay-{payout_id}`` for
an ``ACCPAY`` bill). On an ``ACCREC`` invoice ``InvoiceNumber`` is **omitted** so Xero
auto-numbers ``INV-xxxx``; on an ``ACCPAY`` bill the identifier is written to **both** ``Reference``
and ``InvoiceNumber``, because ``Reference`` only applies to ``ACCREC`` while Xero's bill
"Reference" field *is* ``InvoiceNumber``.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Final, Protocol
from zoneinfo import ZoneInfo

from app.services import finance_breakdown

#: ``app_settings`` key holding the Xero chart-of-accounts mapping (seeded by migration 0016).
XERO_MAPPING_KEY: Final = "accounting.xero_mapping"
XERO_MAPPING_DESCRIPTION: Final = (
    "Xero chart-of-accounts mapping (LMB40-LMB49) and tax types for the payout invoice/bill, "
    "the split-month rollover and the opt-in COGS manual journal."
)

#: Xero document types this integration creates (never a credit note, never a ``GET /Journals``).
DOC_TYPE_ACCREC: Final = "ACCREC"
DOC_TYPE_ACCPAY: Final = "ACCPAY"
DOC_TYPE_MANUAL_JOURNAL: Final = "MANUAL_JOURNAL"

#: The ``part`` of a document inside one payout: one document, or the split-month pair.
PART_SINGLE: Final = "single"
PART_ROLLOVER_PREV: Final = "rollover_prev"
PART_PAYOUT: Final = "payout"

#: The Xero contact every invoice/bill is booked against (created by name on a fresh company).
CONTACT_NAME: Final = "eBay"

#: Timezone deciding which calendar month a transaction belongs to.
LONDON: Final = ZoneInfo("Europe/London")

#: The seeded chart-of-accounts slots: ``(slot, default name, default code, default tax type)``.
XERO_ACCOUNT_SLOTS: Final[tuple[tuple[str, str, str, str], ...]] = (
    ("sales", "eBay Sales", "LMB40", "OUTPUT2"),
    ("refunds", "eBay Refunds", "LMB41", "OUTPUT2"),
    ("shipping", "eBay Shipping", "LMB42", "OUTPUT2"),
    ("shipping_refunds", "eBay Shipping Refunds", "LMB43", "OUTPUT2"),
    ("fees", "eBay Fees", "LMB44", "INPUT2"),
    ("clearing", "eBay Dispute Reserved Balances", "LMB45", "NONE"),
    ("rollover", "eBay Split Month Rollovers", "LMB46", "NONE"),
    ("sales_tax", "eBay Sales Tax", "LMB47", "NONE"),
    ("loans", "eBay Loans", "LMB48", "NONE"),
    ("purchases", "eBay Purchases", "LMB49", "NONE"),
)

#: Itemized fee lines, in the order they appear on the invoice, keyed by fee bucket.
FEE_LINE_ORDER: Final[tuple[str, ...]] = (
    "FINAL_VALUE_FEE",
    "FINAL_VALUE_FEE_FIXED_PER_ORDER",
    "REGULATORY_OPERATING_FEE",
    "AD_FEE",
    "SHIPPING_LABEL",
    "OTHER_FEES",
)
FEE_LINE_DESCRIPTIONS: Final[dict[str, str]] = {
    "FINAL_VALUE_FEE": "eBay Fees - Final Value Fee",
    "FINAL_VALUE_FEE_FIXED_PER_ORDER": "eBay Fees - Final Value Fee Fixed Per Order",
    "REGULATORY_OPERATING_FEE": "eBay Fees - Regulatory Operating Fee",
    "AD_FEE": "eBay Fees - Advertisement Fee",
    "SHIPPING_LABEL": "eBay Fees - Shipping labels",
    "OTHER_FEES": "eBay Fees - Other Fees",
}

#: Line descriptions for the non-fee lines.
SALES_DESCRIPTION: Final = "eBay Sales"
EXPORT_SALES_DESCRIPTION: Final = "eBay Sales - Principal - Sales shipped outside UK"
REFUNDS_DESCRIPTION: Final = "eBay Refunds"
EXPORT_REFUNDS_DESCRIPTION: Final = "eBay Refunds - Sales shipped outside UK"
CLEARING_DESCRIPTION: Final = "eBay clearing - disputes, holds & transfers"
ROLLOVER_DESCRIPTION: Final = "eBay Split Month Rollover"

#: Tax types the mapping card offers (any other well-formed token is kept verbatim).
SUPPORTED_TAX_TYPES: Final[tuple[str, ...]] = (
    "OUTPUT2",
    "ZERORATEDOUTPUT",
    "INPUT2",
    "NONE",
)

#: Why a push is refused — codes carried in :attr:`PayoutPlan.blocked`.
BLOCK_PAYOUT_DATE_MISSING: Final = "XERO_PAYOUT_DATE_MISSING"
BLOCK_PAYOUT_NOT_RECONCILED: Final = "XERO_PAYOUT_NOT_RECONCILED"
BLOCK_LINES_DO_NOT_MATCH: Final = "XERO_LINES_DO_NOT_MATCH"
BLOCK_SPLIT_SPAN_UNSUPPORTED: Final = "XERO_SPLIT_SPAN_UNSUPPORTED"
BLOCK_COGS_ACCOUNTS_MISSING: Final = "XERO_COGS_ACCOUNTS_MISSING"
BLOCK_COGS_INCOMPLETE: Final = "XERO_COGS_INCOMPLETE"
BLOCK_COGS_ZERO: Final = "XERO_COGS_ZERO"

_CURRENCY_SYMBOLS: Final[dict[str, str]] = {
    "GBP": "£",
    "EUR": "€",
    "USD": "$",
    "AUD": "A$",
    "CAD": "C$",
    "NZD": "NZ$",
}
_TAX_TYPE_RE: Final = re.compile(r"[A-Za-z0-9 _-]{1,32}")
_ACCOUNT_CODE_RE: Final = re.compile(r"[A-Za-z0-9._-]{1,32}")
_UNSAFE_FILENAME_CHARS: Final = re.compile(r'[<>:"/\\|?*\x00+]+')
_SPACE_RUN: Final = re.compile(r"\s+")


class FeeRow(Protocol):
    """What the builder reads from one fee line."""

    fee_type: str
    amount_cents: int
    currency: str
    booking_entry: str | None


class TransactionRow(Protocol):
    """What the builder reads from one transaction row."""

    transaction_id: str
    transaction_type: str
    booking_entry: str | None
    amount_cents: int
    currency: str
    order_id: str | None
    transaction_date: datetime | None

    @property
    def fees(self) -> Sequence[FeeRow]: ...


# --------------------------------------------------------------------------- #
# The mapping document
# --------------------------------------------------------------------------- #
def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def _tax_type(value: Any, default: str) -> str:
    token = str(value or "").strip().upper()
    if token and _TAX_TYPE_RE.fullmatch(token):
        return token
    return default


def _account_code(value: Any, default: str) -> str:
    token = str(value or "").strip()
    if token and _ACCOUNT_CODE_RE.fullmatch(token):
        return token
    return default


def default_xero_mapping() -> dict[str, Any]:
    """A fresh copy of the seeded mapping: LMB40-LMB49 codes, tax types, nothing verified.

    Identical to ``XERO_MAPPING_SEED`` in migration ``0016`` (``test_schema.py`` asserts it).
    """
    return {
        "accounts": {
            slot: {"code": code, "name": name, "tax_type": tax_type}
            for slot, name, code, tax_type in XERO_ACCOUNT_SLOTS
        },
        "export_tax_type": "ZERORATEDOUTPUT",
        "zero_rated_orders": [],
        "verified": False,
        "cogs_expense_account": "",
        "inventory_asset_account": "",
    }


def normalise_xero_mapping(raw: Any) -> dict[str, Any]:
    """Merge a stored ``accounting.xero_mapping`` document over the seeded defaults."""
    stored = raw if isinstance(raw, dict) else {}
    accounts_value = stored.get("accounts")
    raw_accounts: Mapping[str, Any] = accounts_value if isinstance(accounts_value, dict) else {}
    accounts: dict[str, dict[str, str]] = {}
    for slot, name, code, tax_type in XERO_ACCOUNT_SLOTS:
        raw_entry = raw_accounts.get(slot)
        entry: Mapping[str, Any] = raw_entry if isinstance(raw_entry, dict) else {}
        accounts[slot] = {
            "code": _account_code(entry.get("code"), code),
            "name": str(entry.get("name") or name).strip() or name,
            "tax_type": _tax_type(entry.get("tax_type"), tax_type),
        }

    raw_orders = stored.get("zero_rated_orders")
    if isinstance(raw_orders, str):
        raw_orders = raw_orders.replace(",", "\n").splitlines()
    orders: list[str] = []
    if isinstance(raw_orders, (list, tuple)):
        for item in raw_orders:
            text = str(item).strip()
            if text and text not in orders:
                orders.append(text)

    return {
        "accounts": accounts,
        "export_tax_type": _tax_type(stored.get("export_tax_type"), "ZERORATEDOUTPUT"),
        "zero_rated_orders": orders,
        "verified": _as_bool(stored.get("verified"), False),
        "cogs_expense_account": str(stored.get("cogs_expense_account") or "").strip(),
        "inventory_asset_account": str(stored.get("inventory_asset_account") or "").strip(),
    }


# --------------------------------------------------------------------------- #
# Small pure helpers
# --------------------------------------------------------------------------- #
def london_date(moment: datetime) -> date:
    """Calendar date in ``Europe/London`` — a naive datetime is treated as UTC."""
    aware = moment.replace(tzinfo=ZoneInfo("UTC")) if moment.tzinfo is None else moment
    return aware.astimezone(LONDON).date()


def _month_key(day: date) -> tuple[int, int]:
    return (day.year, day.month)


def _previous_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _last_day_of_month(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def currency_symbol(currency: str) -> str:
    token = (currency or "GBP").strip().upper()
    return _CURRENCY_SYMBOLS.get(token, f"{token} ")


def _money(cents: int, currency: str) -> str:
    return f"{'-' if cents < 0 else ''}{currency_symbol(currency)}{abs(cents) / 100:.2f}"


def payout_reference(amount_cents: int, currency: str, payout_id: str, *, suffix: str = "") -> str:
    """``(£97.55) eBay-7901262943`` / ``(-£14.00) eBay-{id}`` / ``(£0.00) eBay-{id}-M1``."""
    symbol = currency_symbol(currency)
    amount = abs(int(amount_cents))
    sign = "-" if amount_cents < 0 else ""
    return f"({sign}{symbol}{amount / 100:.2f}) eBay-{payout_id}{suffix}"


def cogs_reference(payout_id: str) -> str:
    """Local reference recorded for the opt-in COGS manual journal (journals have no Ref)."""
    return f"COGS eBay-{payout_id}"


def sanitise_filename(name: str) -> str:
    """Strip every character Xero refuses in an attachment path: ``< > : " / \\ | ? * \\0 +``."""
    cleaned = _UNSAFE_FILENAME_CHARS.sub("", name or "").replace("\r", "").replace("\n", "")
    cleaned = _SPACE_RUN.sub(" ", cleaned).strip(" .")
    return cleaned[:200] or "attachment"


def attachment_filename(payout_id: str) -> str:
    """The reconciled CSV attachment's file name for a payout."""
    return sanitise_filename(f"ebay-payout-{payout_id}.csv")


def payload_hash(payload: Mapping[str, Any]) -> str:
    """SHA-256 of the canonical JSON payload — the document's content fingerprint."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def idempotency_key(payout_id: str, doc_type: str, part: str, content_hash: str) -> str:
    """A deterministic UUIDv5 for the ``Idempotency-Key`` header.

    Xero wants a UUID, so the stable fingerprint (payout, document type, part, payload hash)
    is hashed into a UUIDv5: the same staged document always sends the same key, so a retried
    ``POST /Invoices`` / ``POST /ManualJournals`` cannot double-post.
    """
    name = f"ebay-lister:xero:{payout_id}:{doc_type}:{part}:{content_hash}"
    return str(uuid.uuid5(uuid.NAMESPACE_URL, name))


# --------------------------------------------------------------------------- #
# Lines + planned documents
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class XeroLine:
    """One invoice/bill line: a signed, tax-inclusive amount on a mapped account."""

    description: str
    account_code: str
    tax_type: str
    amount_cents: int
    slot: str

    def as_line_item(self) -> dict[str, Any]:
        return {
            "Description": self.description,
            "Quantity": 1,
            "UnitAmount": round(self.amount_cents / 100, 2),
            "AccountCode": self.account_code,
            "TaxType": self.tax_type,
        }


@dataclass(frozen=True, slots=True)
class PlannedDocument:
    """A complete Xero document ready to stage or push."""

    doc_type: str
    part: str
    date: date
    reference: str
    total_cents: int
    currency: str
    status: str
    payload: dict[str, Any]
    lines: tuple[XeroLine, ...]
    content_hash: str
    idempotency_key: str


@dataclass(frozen=True, slots=True)
class PayoutPlan:
    """The documents one payout plans, plus warnings and the reasons a push is blocked."""

    documents: tuple[PlannedDocument, ...] = ()
    warnings: tuple[str, ...] = ()
    blocked: tuple[str, ...] = ()

    @property
    def pushable(self) -> bool:
        return not self.blocked


@dataclass(slots=True)
class _Buckets:
    """Signed pence per line bucket for one set of transactions."""

    uk_sales: int = 0
    export_sales: int = 0
    uk_refunds: int = 0
    export_refunds: int = 0
    labels: int = 0
    other: int = 0
    fees: dict[str, int] = field(default_factory=dict)


def _fee_line_key(fee_type: str | None) -> str:
    """Which itemized fee line a fee type belongs to."""
    token = (fee_type or "").strip().upper()
    if token in finance_breakdown.AD_FEE_TYPES or token.startswith("PROMOTED_"):
        return "AD_FEE"
    if token.startswith("FINAL_VALUE_FEE_FIXED_PER_ORDER"):
        return "FINAL_VALUE_FEE_FIXED_PER_ORDER"
    if token.startswith("FINAL_VALUE_FEE"):
        return "FINAL_VALUE_FEE"
    if token == "REGULATORY_OPERATING_FEE":
        return "REGULATORY_OPERATING_FEE"
    if token == "SHIPPING_LABEL":
        return "SHIPPING_LABEL"
    return "OTHER_FEES"


def _aggregate(
    transactions: Sequence[TransactionRow], currency: str, zero_rated_orders: set[str]
) -> _Buckets:
    """Bucket one set of transactions exactly as ``finance_breakdown`` does."""
    buckets = _Buckets()
    for tx in transactions:
        tx_currency = (tx.currency or currency).strip().upper()
        if tx_currency != currency:
            continue
        amount = int(tx.amount_cents or 0)
        kind = (tx.transaction_type or "").strip().upper()
        row_fee_total = 0
        for fee in tx.fees or ():
            fee_currency = (fee.currency or currency).strip().upper()
            if fee_currency != currency:
                continue
            signed = finance_breakdown.signed_fee_cents(fee, kind)
            row_fee_total += signed
            key = _fee_line_key(fee.fee_type)
            if key == "SHIPPING_LABEL":
                # The SHIPPING_LABEL movement below already carries this cost; never twice.
                continue
            buckets.fees[key] = buckets.fees.get(key, 0) + signed
        movement = amount + row_fee_total
        is_export = bool(tx.order_id) and str(tx.order_id).strip() in zero_rated_orders
        if kind in finance_breakdown.SALE_TYPES:
            if is_export:
                buckets.export_sales += movement
            else:
                buckets.uk_sales += movement
        elif kind in finance_breakdown.REFUND_TYPES:
            if is_export:
                buckets.export_refunds += movement
            else:
                buckets.uk_refunds += movement
        elif kind in finance_breakdown.SHIPPING_LABEL_TYPES:
            buckets.labels += movement
        else:
            buckets.other += movement
    return buckets


def _lines_from_buckets(
    buckets: _Buckets, mapping: Mapping[str, Any], currency: str
) -> list[XeroLine]:
    """Turn buckets into itemized, tax-inclusive lines whose sum is the payout movement."""
    accounts: Mapping[str, Mapping[str, str]] = mapping["accounts"]
    export_tax_type = str(mapping["export_tax_type"])
    lines: list[XeroLine] = []

    def add(
        description: str,
        slot: str,
        amount_cents: int,
        *,
        tax_override: str | None = None,
    ) -> None:
        if amount_cents == 0:
            return
        account = accounts[slot]
        lines.append(
            XeroLine(
                description=description,
                account_code=account["code"],
                tax_type=tax_override or account["tax_type"],
                amount_cents=amount_cents,
                slot=slot,
            )
        )

    add(SALES_DESCRIPTION, "sales", buckets.uk_sales)
    add(EXPORT_SALES_DESCRIPTION, "sales", buckets.export_sales, tax_override=export_tax_type)
    add(REFUNDS_DESCRIPTION, "refunds", buckets.uk_refunds)
    add(
        EXPORT_REFUNDS_DESCRIPTION,
        "refunds",
        buckets.export_refunds,
        tax_override=export_tax_type,
    )
    for key in FEE_LINE_ORDER:
        if key == "SHIPPING_LABEL":
            # The label movement is already negative (cash out); fee charges are negative lines.
            add(FEE_LINE_DESCRIPTIONS[key], "fees", buckets.labels)
            continue
        net_fee = buckets.fees.get(key, 0)
        add(FEE_LINE_DESCRIPTIONS[key], "fees", -net_fee)
    add(CLEARING_DESCRIPTION, "clearing", buckets.other)
    return lines


def _invoice_payload(
    *,
    doc_type: str,
    document_date: date,
    reference: str,
    currency: str,
    status: str,
    lines: Sequence[XeroLine],
) -> dict[str, Any]:
    """The exact ``POST /Invoices`` body.

    ``InvoiceNumber`` is deliberately omitted on an ``ACCREC`` invoice so Xero auto-numbers it
    (``INV-xxxx``). An ``ACCPAY`` bill has no usable ``Reference`` in Xero — the bill's
    Reference field *is* ``InvoiceNumber`` — so the same identifier is also sent as
    ``InvoiceNumber`` (alongside ``Reference``, which Xero ignores on a bill).
    """
    payload: dict[str, Any] = {
        "Type": doc_type,
        "Contact": {"Name": CONTACT_NAME},
        "Date": document_date.isoformat(),
        "DueDate": document_date.isoformat(),
        "Reference": reference,
        "LineAmountTypes": "Inclusive",
        "Status": status,
        "CurrencyCode": currency,
        "LineItems": [line.as_line_item() for line in lines],
    }
    if doc_type == DOC_TYPE_ACCPAY:
        payload["InvoiceNumber"] = reference
    return payload


def _planned_invoice(
    *,
    payout_id: str,
    doc_type: str,
    part: str,
    document_date: date,
    reference: str,
    currency: str,
    status: str,
    lines: Sequence[XeroLine],
) -> PlannedDocument:
    payload = _invoice_payload(
        doc_type=doc_type,
        document_date=document_date,
        reference=reference,
        currency=currency,
        status=status,
        lines=lines,
    )
    content_hash = payload_hash(payload)
    return PlannedDocument(
        doc_type=doc_type,
        part=part,
        date=document_date,
        reference=reference,
        total_cents=sum(line.amount_cents for line in lines),
        currency=currency,
        status=status,
        payload=payload,
        lines=tuple(lines),
        content_hash=content_hash,
        idempotency_key=idempotency_key(payout_id, doc_type, part, content_hash),
    )


def build_payout_plan(
    *,
    payout_id: str,
    payout_date: datetime | None,
    amount_cents: int,
    currency: str = "GBP",
    transactions: Sequence[TransactionRow] = (),
    mapping: Mapping[str, Any] | None = None,
    push_status: str = "AUTHORISED",
    reconciled: bool = True,
    difference_cents: int = 0,
) -> PayoutPlan:
    """Plan the invoice/bill (or split-month pair) for one payout — pure, 0 calls."""
    normalised = normalise_xero_mapping(mapping)
    cur = (currency or "GBP").strip().upper()
    status = push_status.strip().upper() if push_status else "AUTHORISED"
    warnings: list[str] = []
    blocked: list[str] = []
    if payout_date is None:
        return PayoutPlan(
            warnings=("The payout has no payout_date, so a Xero document cannot be dated.",),
            blocked=(BLOCK_PAYOUT_DATE_MISSING,),
        )
    payout_day = london_date(payout_date)
    if not reconciled:
        blocked.append(BLOCK_PAYOUT_NOT_RECONCILED)
        warnings.append(
            f"Transactions do not sum to the {_money(amount_cents, cur)} payout (difference "
            f"{_money(difference_cents, cur)}); the push is blocked until a sync reconciles it."
        )

    txs = list(transactions)
    zero_rated = {str(order).strip() for order in normalised["zero_rated_orders"]}
    doc_type = DOC_TYPE_ACCPAY if amount_cents < 0 else DOC_TYPE_ACCREC
    payout_month = _month_key(payout_day)
    prev_month = _previous_month(*payout_month)

    def month_of(tx: TransactionRow) -> tuple[int, int] | None:
        if tx.transaction_date is None:
            return None
        return _month_key(london_date(tx.transaction_date))

    months = sorted({key for key in (month_of(tx) for tx in txs) if key is not None})
    documents: list[PlannedDocument] = []

    if not months or months == [payout_month]:
        lines = _lines_from_buckets(_aggregate(txs, cur, zero_rated), normalised, cur)
        total = sum(line.amount_cents for line in lines)
        if total != amount_cents:
            blocked.append(BLOCK_LINES_DO_NOT_MATCH)
            warnings.append(
                f"The mapped lines total {_money(total, cur)} but the payout is "
                f"{_money(amount_cents, cur)}."
            )
        documents.append(
            _planned_invoice(
                payout_id=payout_id,
                doc_type=doc_type,
                part=PART_SINGLE,
                document_date=payout_day,
                reference=payout_reference(amount_cents, cur, payout_id),
                currency=cur,
                status=status,
                lines=lines,
            )
        )
    elif months == sorted([prev_month, payout_month]):
        rollover = normalised["accounts"]["rollover"]

        def rollover_line(rollover_cents: int) -> XeroLine:
            return XeroLine(
                description=f"{ROLLOVER_DESCRIPTION} - {payout_id}",
                account_code=rollover["code"],
                tax_type=rollover["tax_type"],
                amount_cents=rollover_cents,
                slot="rollover",
            )

        first = [tx for tx in txs if month_of(tx) == prev_month]
        second = [tx for tx in txs if month_of(tx) != prev_month]
        first_lines = _lines_from_buckets(_aggregate(first, cur, zero_rated), normalised, cur)
        first_total = sum(line.amount_cents for line in first_lines)
        if first_total:
            first_lines.append(rollover_line(-first_total))
        prev_day = _last_day_of_month(*prev_month)
        documents.append(
            _planned_invoice(
                payout_id=payout_id,
                doc_type=doc_type,
                part=PART_ROLLOVER_PREV,
                document_date=prev_day,
                reference=payout_reference(0, cur, payout_id, suffix="-M1"),
                currency=cur,
                status=status,
                lines=first_lines,
            )
        )

        second_lines = _lines_from_buckets(_aggregate(second, cur, zero_rated), normalised, cur)
        if first_total:
            second_lines.append(rollover_line(first_total))
        total = sum(line.amount_cents for line in second_lines)
        if total != amount_cents:
            blocked.append(BLOCK_LINES_DO_NOT_MATCH)
            warnings.append(
                f"The mapped lines total {_money(total, cur)} but the payout is "
                f"{_money(amount_cents, cur)}."
            )
        documents.append(
            _planned_invoice(
                payout_id=payout_id,
                doc_type=doc_type,
                part=PART_PAYOUT,
                document_date=payout_day,
                reference=payout_reference(amount_cents, cur, payout_id),
                currency=cur,
                status=status,
                lines=second_lines,
            )
        )
        warnings.append(
            f"Split-month payout: {calendar.month_name[prev_month[1]]} {prev_month[0]} lines go "
            f"on a Month 1 document dated {prev_day.isoformat()} (total {_money(0, cur)}, ref "
            f"{payout_reference(0, cur, payout_id, suffix='-M1')}) with an LMB46 rollover of "
            f"{_money(-first_total, cur)}; the {payout_day.isoformat()} document carries the "
            "opposite LMB46 line, so the rollover account nets to zero."
        )
    else:
        blocked.append(BLOCK_SPLIT_SPAN_UNSUPPORTED)
        names = ", ".join(f"{calendar.month_name[month]}-{year:04d}" for year, month in months)
        warnings.append(
            f"Transactions fall in {len(months)} calendar months ({names}); only a two-month "
            "split (prior month + payout month, Europe/London) is supported. The push is "
            "blocked — review this payout manually."
        )
    return PayoutPlan(documents=tuple(documents), warnings=tuple(warnings), blocked=tuple(blocked))


def build_cogs_plan(
    *,
    payout_id: str,
    payout_date: datetime | None,
    currency: str = "GBP",
    matched_cogs_cents: int = 0,
    profit_cogs_complete: bool = False,
    missing_cogs_orders: Sequence[str] = (),
    mapping: Mapping[str, Any] | None = None,
    push_status: str = "AUTHORISED",
) -> PayoutPlan:
    """Plan the opt-in COGS manual journal (``Dr cogs_expense`` / ``Cr inventory_asset``).

    Dormant by design: nothing stages or pushes it automatically, it needs BOTH
    ``cogs_expense_account`` and ``inventory_asset_account`` in the mapping (never ``LMB48`` or
    ``LMB49``) and every SALE order in the payout must have a known cost. ``LineAmountTypes``
    is ``"NoTax"`` and the journal status is ``POSTED`` (or ``DRAFT`` when
    ``XERO_PUSH_STATUS=DRAFT`` — manual journals do not accept ``AUTHORISED``).
    """
    normalised = normalise_xero_mapping(mapping)
    cur = (currency or "GBP").strip().upper()
    journal_status = "DRAFT" if (push_status or "").strip().upper() == "DRAFT" else "POSTED"
    warnings: list[str] = []
    blocked: list[str] = []
    if payout_date is None:
        return PayoutPlan(
            warnings=("The payout has no payout_date, so the journal cannot be dated.",),
            blocked=(BLOCK_PAYOUT_DATE_MISSING,),
        )
    expense = normalised["cogs_expense_account"]
    inventory = normalised["inventory_asset_account"]
    if not expense or not inventory:
        blocked.append(BLOCK_COGS_ACCOUNTS_MISSING)
        warnings.append(
            "Set both cogs_expense_account and inventory_asset_account in "
            "accounting.xero_mapping (LMB48 eBay Loans / LMB49 eBay Purchases are never COGS)."
        )
    if not profit_cogs_complete:
        blocked.append(BLOCK_COGS_INCOMPLETE)
        listed = ", ".join(list(missing_cogs_orders)[:5]) or "one or more orders"
        warnings.append(
            f"COGS is incomplete for this payout ({listed}); the journal is blocked until every "
            "SALE order in the payout has a known cost."
        )
    elif matched_cogs_cents <= 0:
        blocked.append(BLOCK_COGS_ZERO)
        warnings.append("There is no matched COGS on this payout to journal.")
    if blocked:
        return PayoutPlan(warnings=tuple(warnings), blocked=tuple(blocked))
    day = london_date(payout_date)
    payload: dict[str, Any] = {
        "Narration": f"COGS for eBay payout {payout_id}",
        "Date": day.isoformat(),
        "Status": journal_status,
        "LineAmountTypes": "NoTax",
        "JournalLines": [
            {
                "LineAmount": round(matched_cogs_cents / 100, 2),
                "AccountCode": expense,
                "Description": f"Cost of goods sold - eBay payout {payout_id}",
            },
            {
                "LineAmount": round(-matched_cogs_cents / 100, 2),
                "AccountCode": inventory,
                "Description": f"Inventory relief - eBay payout {payout_id}",
            },
        ],
    }
    content_hash = payload_hash(payload)
    document = PlannedDocument(
        doc_type=DOC_TYPE_MANUAL_JOURNAL,
        part=PART_SINGLE,
        date=day,
        reference=cogs_reference(payout_id),
        total_cents=matched_cogs_cents,
        currency=cur,
        status=journal_status,
        payload=payload,
        lines=(),
        content_hash=content_hash,
        idempotency_key=idempotency_key(
            payout_id, DOC_TYPE_MANUAL_JOURNAL, PART_SINGLE, content_hash
        ),
    )
    return PayoutPlan(documents=(document,), warnings=tuple(warnings))


__all__ = [
    "BLOCK_COGS_ACCOUNTS_MISSING",
    "BLOCK_COGS_INCOMPLETE",
    "BLOCK_COGS_ZERO",
    "BLOCK_LINES_DO_NOT_MATCH",
    "BLOCK_PAYOUT_DATE_MISSING",
    "BLOCK_PAYOUT_NOT_RECONCILED",
    "BLOCK_SPLIT_SPAN_UNSUPPORTED",
    "CLEARING_DESCRIPTION",
    "CONTACT_NAME",
    "DOC_TYPE_ACCPAY",
    "DOC_TYPE_ACCREC",
    "DOC_TYPE_MANUAL_JOURNAL",
    "EXPORT_REFUNDS_DESCRIPTION",
    "EXPORT_SALES_DESCRIPTION",
    "FEE_LINE_DESCRIPTIONS",
    "FEE_LINE_ORDER",
    "LONDON",
    "PART_PAYOUT",
    "PART_ROLLOVER_PREV",
    "PART_SINGLE",
    "REFUNDS_DESCRIPTION",
    "ROLLOVER_DESCRIPTION",
    "SALES_DESCRIPTION",
    "SUPPORTED_TAX_TYPES",
    "XERO_ACCOUNT_SLOTS",
    "XERO_MAPPING_DESCRIPTION",
    "XERO_MAPPING_KEY",
    "PayoutPlan",
    "PlannedDocument",
    "XeroLine",
    "attachment_filename",
    "build_cogs_plan",
    "build_payout_plan",
    "cogs_reference",
    "currency_symbol",
    "default_xero_mapping",
    "idempotency_key",
    "london_date",
    "normalise_xero_mapping",
    "payload_hash",
    "payout_reference",
    "sanitise_filename",
]
