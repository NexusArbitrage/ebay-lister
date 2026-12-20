"""Pure payout arithmetic — what one eBay payout actually contains, in integer pence.

No database, no HTTP: :func:`build_breakdown` takes a payout row, its transactions (with fee
lines), the normalised ``accounting.uk_vat`` document and an ``order_id → COGS`` map, and
returns one :class:`PayoutBreakdown`. That is what makes ``GET /finances/*`` a **0-call** read
and the numbers unit-testable without a fake eBay.

The buckets, all in the payout's own currency (signed pence unless noted):

* ``gross_sales`` — what buyers paid on ``SALE`` transactions. eBay's ``amount`` is the **net**
  credit after the selling fees deducted from that sale, so the buyer-paid gross is
  ``amount + Σ fee lines`` (which equals ``totalFeeBasisAmount`` on UK domestic sales, while
  staying immune to eBay-collected tax);
* ``refunds`` — ``REFUND`` transactions (negative);
* ``shipping_labels`` — ``SHIPPING_LABEL`` transactions (negative — eBay labels);
* ``other_charges`` — disputes, non-fee ``NON_SALE_CHARGE`` rows, credits/debits/transfers
  and unknown types;
* ``selling_fees`` — **signed** pence: final value, fixed-per-order, regulatory operating,
  international, payment processing and similar fee lines (plus the ``TOTAL_FEES`` aggregate
  used when a payload carried only ``totalFeeAmount``). A fee credit — a ``REFUND``'s
  ``marketplaceFees[]`` or a fee-typed credit — is negative and reduces the bucket;
* ``ad_fees`` — ``AD_FEE`` and any ``PROMOTED_*`` fee type: Promoted Listings spend, whether
  it arrives as a fee line or as a ``NON_SALE_CHARGE`` whose amount *is* the fee (a
  ``NON_SALE_CHARGE``/``CREDIT`` ad-fee refund is negative and nets the bucket down);
* ``other_fees`` — every fee type not named above (insertion, subscription, dispute and
  unknown future types land here, never in an error), signed the same way;
* ``ebay_collected_tax`` — tax eBay collected and remitted (informational; kept apart from
  the seller's own output VAT).

Fee rows store eBay's positive magnitude plus a ``bookingEntry``; :func:`signed_fee_cents`
decides the sign: ``CREDIT`` is a fee credit, and a fee line with no ``bookingEntry`` on a
``REFUND`` is treated as a credit too (so rows imported before credit parsing still sign
correctly). Everything else is a charge.

Two identities make the report checkable rather than asserted. eBay reports every movement
net of the fees attached to it, so each transaction contributes ``amount + Σ signed fee
lines`` to its movement bucket and ``Σ signed fee lines`` to the fee buckets (a
``NON_SALE_CHARGE`` whose amount *is* its fee therefore contributes 0 to ``other_charges`` in
either direction, never double-counting):

* ``gross_sales + refunds - total_fees + shipping_labels + other_charges == transaction_total``
  where ``transaction_total`` is ``Σ signed amounts`` — the movements are partitioned by type,
  so nothing can be silently dropped or counted twice;
* ``transaction_total == payout.amount_cents`` → ``reconciled``; otherwise the exact
  ``difference_cents`` is shown.

**VAT.** ``seller_output_vat_cents`` is 0 for ``NONE`` (not registered). ``STANDARD`` treats the
buyer-paid gross as VAT-inclusive (UK retail prices are) and returns
``gross × rate / (100 + rate)``;
``FLAT_RATE`` returns ``gross × flat_rate_pct``; ``MARGIN`` (second-hand goods) returns
``margin × rate / (100 + rate)`` with ``margin = net sales − matched COGS``. VAT rounding is
``Decimal`` + ``ROUND_HALF_UP``, the discipline ``app.services.pricing`` already uses, and the
sign is preserved: a refund-only payout (``net sales < 0``) or net fee credits
(``total_fees < 0``) produce **negative** VAT (a reversal), never clamped to 0, so per-payout
VAT stays additive across the period.

**Realized net profit** = ``net_payout_after_shipping_cents − seller_output_vat_cents −
matched_cogs_cents``. ``net_payout_after_shipping_cents`` is the banked payout: eBay's shipping
labels are already deducted inside it, so they are never subtracted twice. Following
``app.services.pricing``'s rule that ``NULL`` is not zero, the profit is ``None`` until every
``SALE`` order in the payout has a known COGS (``profit_cogs_complete`` says which).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Final, Protocol

#: The four VAT states the ``accounting.uk_vat`` card offers.
VAT_SCHEMES: Final[tuple[str, ...]] = ("NONE", "STANDARD", "FLAT_RATE", "MARGIN")

#: Fee types that are Promoted Listings spend, not selling fees. Any ``PROMOTED_*`` token is
#: treated the same way by :func:`_fee_bucket`, so eBay's future spellings stay classified.
AD_FEE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "AD_FEE",
        "PROMOTED_LISTINGS_FEE",
        "PROMOTED_LISTINGS_STANDARD_FEE",
        "PROMOTED_LISTINGS_GENERAL_FEE",
    }
)

#: The aggregate fee line the importer synthesises from ``totalFeeAmount`` when a payload has
#: no per-fee lines (``orderLineItems[].marketplaceFees`` / ``marketplaceFees``); it is a
#: selling fee, not a separate kind of charge.
AGGREGATE_FEE_TYPE: Final = "TOTAL_FEES"

#: Fee types that belong to the "selling fees" bucket. Anything not listed (and not an ad fee)
#: goes to ``other_fees`` — an unknown future type is reported, never dropped or crashed on.
SELLING_FEE_TYPES: Final[frozenset[str]] = frozenset(
    {
        "FINAL_VALUE_FEE",
        "FINAL_VALUE_FEE_FIXED_PER_ORDER",
        "INTERNATIONAL_FEE",
        "PAYMENT_PROCESSING_FEE",
        "REGULATORY_OPERATING_FEE",
        "VERIFICATION_FEE",
        "INTERNATIONAL_LISTING_FEE",
        AGGREGATE_FEE_TYPE,
    }
)

#: Transaction types that are sales / refunds / eBay shipping labels; the rest are "other".
SALE_TYPES: Final[frozenset[str]] = frozenset({"SALE"})
REFUND_TYPES: Final[frozenset[str]] = frozenset({"REFUND"})
SHIPPING_LABEL_TYPES: Final[frozenset[str]] = frozenset({"SHIPPING_LABEL"})

DEFAULT_VAT_RATE_PCT: Final[float] = 20.0
DEFAULT_FLAT_RATE_PCT: Final[float] = 10.0


class FeeLine(Protocol):
    """The attributes the breakdown reads from one fee row."""

    fee_type: str
    amount_cents: int
    currency: str
    booking_entry: str | None


class TransactionRow(Protocol):
    """The attributes the breakdown reads from one transaction row."""

    transaction_id: str
    transaction_type: str
    booking_entry: str | None
    amount_cents: int
    currency: str
    order_id: str | None
    ebay_collected_tax_cents: int | None

    @property
    def fees(self) -> Sequence[FeeLine]: ...


class PayoutRow(Protocol):
    """The attributes the breakdown reads from one payout row."""

    payout_id: str
    payout_status: str
    payout_date: datetime | None
    amount_cents: int
    currency: str


@dataclass(frozen=True, slots=True)
class PayoutBreakdown:
    """Everything one payout adds up to — see the module docstring for the identities."""

    payout_id: str
    payout_status: str
    payout_date: datetime | None
    currency: str
    payout_amount_cents: int
    transaction_count: int

    # --- movements (signed pence, payout currency) ---------------------- #
    gross_sales_cents: int
    refunds_cents: int
    shipping_labels_cents: int
    other_charges_cents: int
    transaction_total_cents: int

    # --- fee lines (signed pence: charges positive, credits negative) ---- #
    selling_fees_cents: int
    ad_fees_cents: int
    other_fees_cents: int
    total_fees_cents: int
    ebay_collected_tax_cents: int

    # --- reconciliation proof ------------------------------------------- #
    reconciled: bool
    difference_cents: int
    foreign_currency_transactions: int

    # --- net + profit ---------------------------------------------------- #
    net_payout_after_shipping_cents: int
    matched_cogs_cents: int
    cogs_matched_orders: int
    missing_cogs_orders: tuple[str, ...]
    profit_cogs_complete: bool
    realized_net_profit_cents: int | None

    # --- VAT ------------------------------------------------------------- #
    vat_scheme: str
    seller_output_vat_cents: int
    fee_input_vat_cents: int

    currencies: tuple[str, ...]
    currency_mismatch: bool
    warnings: tuple[str, ...]


def _round_half_up(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _pct(vat: Mapping[str, Any], key: str, default: float) -> float:
    raw = vat.get(key, default)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return min(max(value, 0.0), 100.0)


def _flag(vat: Mapping[str, Any], key: str, default: bool) -> bool:
    raw = vat.get(key, default)
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    return default


def vat_scheme(vat: Mapping[str, Any]) -> str:
    """The normalised scheme token: one of :data:`VAT_SCHEMES`, fallback ``NONE``."""
    raw = str(vat.get("vat_scheme") or "NONE").strip().upper()
    return raw if raw in VAT_SCHEMES else "NONE"


def seller_output_vat_cents(
    net_sales_cents: int,
    *,
    scheme: str,
    vat_rate_pct: float,
    flat_rate_pct: float,
    matched_cogs_cents: int,
) -> int:
    """Output VAT owed on the period's net sales under ``scheme`` (0 for ``NONE``).

    The sign is preserved: a negative ``net_sales_cents`` (a refund-only payout) returns a
    negative VAT reversal rather than 0, so payout-level VAT sums stay additive.
    """
    if scheme == "NONE":
        return 0
    rate = Decimal(str(vat_rate_pct))
    sales = Decimal(net_sales_cents)
    if scheme == "STANDARD":
        # UK retail prices are VAT-inclusive: VAT = gross x rate / (100 + rate).
        return _round_half_up(sales * rate / (Decimal(100) + rate))
    if scheme == "FLAT_RATE":
        return _round_half_up(sales * Decimal(str(flat_rate_pct)) / Decimal(100))
    if scheme == "MARGIN":
        margin = Decimal(net_sales_cents - int(matched_cogs_cents))
        return _round_half_up(margin * rate / (Decimal(100) + rate))
    return 0


def fee_input_vat_cents(
    total_fees_cents: int, *, vat_rate_pct: float, fees_include_vat: bool
) -> int:
    """VAT included in eBay's fees (informational: reclaimable on the standard scheme).

    Negative ``total_fees_cents`` (net fee credits) returns negative input VAT, so fee credits
    reverse the reclaim instead of being clamped to 0.
    """
    if not fees_include_vat:
        return 0
    rate = Decimal(str(vat_rate_pct))
    fees = Decimal(total_fees_cents)
    return _round_half_up(fees * rate / (Decimal(100) + rate))


def signed_fee_cents(fee: FeeLine, transaction_type: str | None) -> int:
    """One fee row as signed pence: credits negative, charges positive.

    ``booking_entry == "CREDIT"`` marks a fee credit (a ``REFUND``'s ``marketplaceFees[]``, an
    ad-fee refund, a fee-typed ``NON_SALE_CHARGE``/``CREDIT``). A fee row stored with no
    ``booking_entry`` on a ``REFUND`` parent is treated as a credit as well — the safety net
    for rows imported before credit parsing. Everything else is a charge.
    """
    booking = getattr(fee, "booking_entry", None)
    credit = booking == "CREDIT" or (
        booking is None and (transaction_type or "").strip().upper() == "REFUND"
    )
    amount = abs(int(fee.amount_cents or 0))
    return -amount if credit else amount


def _fee_bucket(fee_type: str) -> str:
    token = (fee_type or "").strip().upper()
    if token in AD_FEE_TYPES or token.startswith("PROMOTED_"):
        return "ad"
    if token in SELLING_FEE_TYPES or token.startswith("FINAL_VALUE_FEE"):
        return "selling"
    return "other"


def _money(cents: int, currency: str) -> str:
    return f"{Decimal(cents) / Decimal(100):+.2f} {currency}"


def build_breakdown(
    payout: PayoutRow,
    transactions: Sequence[TransactionRow],
    *,
    vat: Mapping[str, Any],
    cogs_by_order: Mapping[str, int | None],
) -> PayoutBreakdown:
    """Bucket one payout's movements, fees, VAT and profit — pure arithmetic, no I/O."""
    payout_currency = (payout.currency or "GBP").strip().upper()
    gross = refunds = labels = other = 0
    selling = ad = other_fees = total_fees = collected_tax = 0
    movements = 0
    foreign = 0
    currencies: set[str] = {payout_currency}
    sale_orders: list[str] = []
    seen_orders: set[str] = set()

    for tx in transactions:
        tx_currency = (tx.currency or payout_currency).strip().upper()
        currencies.add(tx_currency)
        if tx_currency != payout_currency:
            # Never sum unlike currencies: the row is counted, flagged and left out of totals.
            foreign += 1
            continue
        amount = int(tx.amount_cents or 0)
        kind = (tx.transaction_type or "").strip().upper()
        # eBay's amount is already net of the fees attached to this transaction: the signed fee
        # lines are bucketed as fees and added back here so each movement is counted at its
        # pre-fee value. A NON_SALE_CHARGE whose amount *is* the fee nets to 0 in the movement
        # buckets in either direction (charge or credit).
        row_fee_total = 0
        for fee in tx.fees or ():
            fee_currency = (fee.currency or payout_currency).strip().upper()
            if fee_currency != payout_currency:
                continue
            cents = signed_fee_cents(fee, kind)
            row_fee_total += cents
            total_fees += cents
            bucket = _fee_bucket(fee.fee_type)
            if bucket == "ad":
                ad += cents
            elif bucket == "selling":
                selling += cents
            else:
                other_fees += cents
        movement = amount + row_fee_total
        movements += amount
        if kind in SALE_TYPES:
            gross += movement
            if amount > 0:
                order = (tx.order_id or "").strip() or f"transaction:{tx.transaction_id}"
                if order not in seen_orders:
                    seen_orders.add(order)
                    sale_orders.append(order)
        elif kind in REFUND_TYPES:
            refunds += movement
        elif kind in SHIPPING_LABEL_TYPES:
            labels += movement
        else:
            other += movement
        if tx.ebay_collected_tax_cents:
            collected_tax += int(tx.ebay_collected_tax_cents)

    transaction_total = movements
    payout_amount = int(payout.amount_cents or 0)
    difference = transaction_total - payout_amount
    reconciled = difference == 0 and foreign == 0

    matched_cogs = 0
    missing: list[str] = []
    for order in sale_orders:
        cost = cogs_by_order.get(order)
        if cost is None:
            missing.append(order)
        else:
            matched_cogs += int(cost)
    profit_cogs_complete = not missing

    scheme = vat_scheme(vat)
    vat_rate = _pct(vat, "vat_rate_pct", DEFAULT_VAT_RATE_PCT)
    flat_rate = _pct(vat, "flat_rate_pct", DEFAULT_FLAT_RATE_PCT)
    net_sales = gross + refunds
    output_vat = seller_output_vat_cents(
        net_sales,
        scheme=scheme,
        vat_rate_pct=vat_rate,
        flat_rate_pct=flat_rate,
        matched_cogs_cents=matched_cogs,
    )
    fee_vat = (
        0
        if scheme == "NONE"
        else fee_input_vat_cents(
            total_fees,
            vat_rate_pct=vat_rate,
            fees_include_vat=_flag(vat, "ebay_fees_include_vat", True),
        )
    )
    # eBay's shipping labels are already deducted inside the banked payout, so "after shipping"
    # is the payout itself — never subtract the label cost a second time.
    net_after_shipping = payout_amount
    realized_profit = (
        None if not profit_cogs_complete else net_after_shipping - output_vat - matched_cogs
    )

    warnings: list[str] = []
    if foreign:
        warnings.append(
            f"{foreign} transaction(s) in another currency were left out of the totals."
        )
    if difference != 0:
        warnings.append(
            f"Transactions total {_money(transaction_total, payout_currency)} but the payout is "
            f"{_money(payout_amount, payout_currency)} (difference "
            f"{_money(difference, payout_currency)})."
        )
    if missing:
        listed = ", ".join(missing[:5]) + (" ..." if len(missing) > 5 else "")
        warnings.append(
            f"COGS missing for {len(missing)} order(s) ({listed}); realized profit stays unset "
            "until each order has a cost."
        )

    return PayoutBreakdown(
        payout_id=payout.payout_id,
        payout_status=payout.payout_status,
        payout_date=payout.payout_date,
        currency=payout_currency,
        payout_amount_cents=payout_amount,
        transaction_count=len(transactions),
        gross_sales_cents=gross,
        refunds_cents=refunds,
        shipping_labels_cents=labels,
        other_charges_cents=other,
        transaction_total_cents=transaction_total,
        selling_fees_cents=selling,
        ad_fees_cents=ad,
        other_fees_cents=other_fees,
        total_fees_cents=total_fees,
        ebay_collected_tax_cents=collected_tax,
        reconciled=reconciled,
        difference_cents=difference,
        foreign_currency_transactions=foreign,
        net_payout_after_shipping_cents=net_after_shipping,
        matched_cogs_cents=matched_cogs,
        cogs_matched_orders=len(sale_orders) - len(missing),
        missing_cogs_orders=tuple(missing),
        profit_cogs_complete=profit_cogs_complete,
        realized_net_profit_cents=realized_profit,
        vat_scheme=scheme,
        seller_output_vat_cents=output_vat,
        fee_input_vat_cents=fee_vat,
        currencies=tuple(sorted(currencies)),
        currency_mismatch=len(currencies) > 1,
        warnings=tuple(warnings),
    )


__all__ = [
    "AD_FEE_TYPES",
    "AGGREGATE_FEE_TYPE",
    "DEFAULT_FLAT_RATE_PCT",
    "DEFAULT_VAT_RATE_PCT",
    "REFUND_TYPES",
    "SALE_TYPES",
    "SELLING_FEE_TYPES",
    "SHIPPING_LABEL_TYPES",
    "VAT_SCHEMES",
    "PayoutBreakdown",
    "build_breakdown",
    "fee_input_vat_cents",
    "seller_output_vat_cents",
    "signed_fee_cents",
    "vat_scheme",
]
