"""UK margin maths — what a sale actually leaves behind.

One item, one sale, four numbers: what the buyer pays, what eBay takes, what the parcel costs
and what the item cost to acquire. Everything here is pure arithmetic over stored pence, so a
margin costs **zero eBay calls** and can be recomputed on every keystroke::

    selling price            +   product.price_cents
    buyer-paid postage       +   the parcel class's ``charged_cents``
    -----------------------------
    = gross
      final value fee        -   gross x final_value_fee_percent
      fixed fee              -   fixed_fee_cents, once per sale
      ad fee                 -   gross x ad_rate_percent   (Promoted Listings, on gross)
    -----------------------------
    = fees
      postage cost           -   product.postage_cost_cents ?? the class's ``cost_cents``
      COGS                   -   product.cost_cents
    -----------------------------
    = net profit

The rates live in ``app_settings['pricing.margin_defaults']`` rather than in this module, because
they are **assumptions, not facts**: eBay UK's final value fee depends on the category, the
seller type (private sellers pay none on most categories) and any promotions running. The seeded
12.8% + £0.30 is a business-seller starting point the owner is expected to tune on the Settings
page — the same rule ``ebay.postage_presets`` and ``listing.seo_rules`` follow.

The rule that shapes this module is **``NULL`` is not zero**. An item whose owner has not typed
a purchase cost has an *unknown* margin, not a 100%-margin one, so ``cost_cents is None`` makes
``net_profit_cents``/``margin_percent``/``roi_percent`` ``None`` — never ``-fees`` and never
``£0.00``. :func:`summarise_margins` follows the same rule: it totals only the rows it can price
and says how many it covered (``net_profit_items``) and how many are missing a cost
(``cost_missing``), so no report can silently understate or overstate profit.

Rounding is ``Decimal`` + ``ROUND_HALF_UP`` to the penny — the discipline
``app.services.ebay.mapper.money_to_cents`` already uses — so a margin never drifts by a cent
through binary floats.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Final, Literal

from sqlalchemy.orm import Session

from app.services import settings_service
from app.services.ebay import postage

#: ``app_settings`` key holding the fee assumptions.
MARGIN_DEFAULTS_KEY: Final = "pricing.margin_defaults"

MARGIN_DEFAULTS_DESCRIPTION: Final = (
    "UK margin assumptions: final value fee %, per-order fixed fee, optional ad rate and each "
    "parcel class's cost/buyer-paid postage. Starting points, not eBay's live rates."
)

DEFAULT_CURRENCY: Final = "GBP"
DEFAULT_FINAL_VALUE_FEE_PERCENT: Final = 12.8
DEFAULT_AD_RATE_PERCENT: Final = 0.0
DEFAULT_FIXED_FEE_CENTS: Final = 30

#: eBay Promoted Listings Standard's bid-percentage bounds. A per-item override may be blank
#: (inherit the account default), ``0`` (explicit opt-out) or a rate inside this range.
AD_RATE_MIN: Final = 2.0
AD_RATE_MAX: Final = 100.0

#: An ad rate carries at most one decimal place (eBay's ``bidPercentage`` is a 1-dp string).
AD_RATE_MAX_DECIMALS: Final = 1

#: Why an advertised item charges the rate it does: the item's own override, or the account
#: default from ``pricing.margin_defaults``.
AdRateSource = Literal["product", "default"]

#: The field-mapped 422 code every entry point raises for an invalid ``ad_rate_pct``.
AD_RATE_OUT_OF_RANGE_CODE: Final = "AD_RATE_OUT_OF_RANGE"

#: Seller cost / buyer-paid postage per built-in parcel class, in pence. The table is keyed by
#: :data:`app.services.ebay.postage.DEFAULT_PRESET_LABELS` rather than by a second literal list,
#: so the lookup can never miss a class P3 introduced — a drifted key is a ``KeyError`` at
#: import time (loud) instead of a silent £0.00 postage (quiet, and wrong).
_POSTAGE_MONEY: Final[dict[str, tuple[int, int]]] = {
    "large_letter": (165, 165),
    "small_parcel": (295, 295),
    "medium_parcel": (495, 495),
    "tracked": (545, 545),
}

DEFAULT_POSTAGE_ASSUMPTIONS: Final[dict[str, tuple[int, int]]] = {
    name: _POSTAGE_MONEY[name] for name, _label in postage.DEFAULT_PRESET_LABELS
}

#: Where the postage *cost* came from: the product's own estimate, or the parcel class default.
PostageCostSource = Literal["product", "preset"]



# --------------------------------------------------------------------------- #
# The assumptions document
# --------------------------------------------------------------------------- #
def default_margin_defaults() -> dict[str, Any]:
    """A fresh copy of the seeded document (the four UK parcel classes included)."""
    return {
        "currency": DEFAULT_CURRENCY,
        "final_value_fee_percent": DEFAULT_FINAL_VALUE_FEE_PERCENT,
        "fixed_fee_cents": DEFAULT_FIXED_FEE_CENTS,
        "ad_rate_percent": DEFAULT_AD_RATE_PERCENT,
        "postage": {
            name: {"cost_cents": cost, "charged_cents": charged}
            for name, (cost, charged) in DEFAULT_POSTAGE_ASSUMPTIONS.items()
        },
    }


def normalise_margin_defaults(raw: Any) -> dict[str, Any]:
    """Merge a stored document over the defaults, so a half-filled row still prices an item.

    * the four built-in parcel classes always exist — deleting one from the JSON must not make
      the calculator fall back to zero postage;
    * extra classes the owner adds are kept, after the built-ins, and start at zero until they
      are priced;
    * percentages are clamped to ``0..100`` and money to a non-negative whole number of pence,
      because a hand-edited JSON row is untrusted input;
    * a missing/garbled currency falls back to ``GBP`` — this calculator models eBay UK only.
    """
    stored = raw if isinstance(raw, dict) else {}

    currency = str(stored.get("currency") or DEFAULT_CURRENCY).strip().upper()
    if len(currency) != 3:
        currency = DEFAULT_CURRENCY

    stored_postage = stored.get("postage")
    entries = stored_postage if isinstance(stored_postage, dict) else {}

    merged: dict[str, dict[str, int]] = {
        name: {"cost_cents": cost, "charged_cents": charged}
        for name, (cost, charged) in DEFAULT_POSTAGE_ASSUMPTIONS.items()
    }
    for key, value in entries.items():
        name = str(key).strip().lower()
        if not name:
            continue
        entry = value if isinstance(value, dict) else {}
        fallback = merged.get(name, {"cost_cents": 0, "charged_cents": 0})
        merged[name] = {
            "cost_cents": _cents(entry.get("cost_cents"), int(fallback["cost_cents"])),
            "charged_cents": _cents(
                entry.get("charged_cents"), int(fallback["charged_cents"])
            ),
        }

    return {
        "currency": currency,
        "final_value_fee_percent": _percent(
            stored.get("final_value_fee_percent"), DEFAULT_FINAL_VALUE_FEE_PERCENT
        ),
        "fixed_fee_cents": _cents(stored.get("fixed_fee_cents"), DEFAULT_FIXED_FEE_CENTS),
        "ad_rate_percent": _percent(stored.get("ad_rate_percent"), DEFAULT_AD_RATE_PERCENT),
        "postage": merged,
    }


def margin_defaults(db: Session) -> dict[str, Any]:
    """The normalised assumptions for this install (one row read, 0 eBay calls)."""
    return normalise_margin_defaults(
        settings_service.get_value(db, MARGIN_DEFAULTS_KEY, default_margin_defaults())
    )


def default_preset_name(db: Session) -> str:
    """The class an item that names none ships under (``ebay.postage_presets['default']``)."""
    stored = settings_service.get_value(db, postage.POSTAGE_PRESETS_KEY)
    return postage.default_preset(stored).name


def effective_preset(db: Session, product: Any) -> str:
    """The parcel class to price an item under: its own choice, else the account default.

    Mirrors ``app.services.ebay.postage`` rather than inventing a second default: the class the
    listing actually ships under is the one whose postage should be deducted from its profit.
    """
    selected = str(getattr(product, "postage_preset", "") or "").strip()
    if selected:
        return selected
    return default_preset_name(db)


def resolved_preset(document: Any, preset: str | None) -> str:
    """The class name :func:`postage_assumption` actually used (for the UI's "assumes" line)."""
    table = normalise_margin_defaults(document)["postage"]
    wanted = str(preset or "").strip().lower()
    if wanted in table:
        return wanted
    if postage.DEFAULT_PRESET_NAME in table:
        return postage.DEFAULT_PRESET_NAME
    return next(iter(table), postage.DEFAULT_PRESET_NAME)


def postage_assumption(document: Any, preset: str | None) -> tuple[int, int]:
    """``(seller cost, buyer-paid postage)`` in pence for one parcel class.

    An unknown or blank class uses ``postage.DEFAULT_PRESET_NAME`` — the same fallback the
    mapper applies — so a product with no preset still shows a realistic margin.
    """
    name = resolved_preset(document, preset)
    table = normalise_margin_defaults(document)["postage"]
    entry = table.get(name) or {"cost_cents": 0, "charged_cents": 0}
    return int(entry["cost_cents"]), int(entry["charged_cents"])



# --------------------------------------------------------------------------- #
# The breakdown
# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Per-item ad rate validation (Promoted Listings, P6)
# --------------------------------------------------------------------------- #
def ad_rate_pct_error(value: Any) -> str | None:
    """Why ``value`` is not a valid per-item ad rate, or ``None`` when it is.

    The valid shapes are exactly three: blank (``None`` — inherit the account default), ``0``
    (explicit opt-out: no ad, no ad fee) and ``2.0..100.0`` with at most one decimal place
    (eBay's Promoted Listings minimum is 2%). Anything else is rejected before it is stored or
    sent, so eBay never has to refuse a ``bidPercentage`` with a generic 400.
    """
    if value is None:
        return None
    parsed = _number(value)
    if parsed is None:
        return "Enter a number, or leave blank to use the account default."
    if parsed < 0 or parsed > Decimal(str(AD_RATE_MAX)):
        return f"Enter 0 to opt out, or a rate between {AD_RATE_MIN:.1f}% and {AD_RATE_MAX:.1f}%."
    if Decimal(0) < parsed < Decimal(str(AD_RATE_MIN)):
        return (
            f"eBay's minimum Promoted Listings rate is {AD_RATE_MIN:.1f}% "
            "(use 0 to exclude this item)."
        )
    exponent = parsed.normalize().as_tuple().exponent
    decimals = max(0, -int(exponent)) if isinstance(exponent, int) else 0
    if decimals > AD_RATE_MAX_DECIMALS:
        return "Use at most one decimal place (for example 5.0 or 12.5)."
    return None


def normalise_ad_rate_pct(value: Any) -> float | None:
    """The storable form of a valid ad rate: ``None``, ``0.0`` or one decimal place."""
    if value is None:
        return None
    parsed = _number(value)
    if parsed is None:
        return None
    if parsed <= 0:
        return 0.0
    quantised = parsed.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return float(quantised)


def effective_ad_rate_pct(override: float | None, account_default: Any) -> float | None:
    """The rate an ad would run at, or ``None`` when the item must not be promoted.

    ``NULL`` inherits the account default (``pricing.margin_defaults.ad_rate_percent``); ``0``
    is an explicit opt-out. A rate below eBay's minimum (including the seeded default ``0.0``)
    means "no ad", never a zero-percent campaign line.
    """
    if override is None:
        rate = _percent(account_default, DEFAULT_AD_RATE_PERCENT)
    else:
        rate = _percent(override, 0.0)
    if rate < AD_RATE_MIN:
        return None
    return float(rate)


@dataclass(frozen=True, slots=True)
class MarginBreakdown:
    """One item's margin, with every line the UI shows kept separate.

    ``net_profit_cents`` is ``None`` whenever the price or the purchase cost is unknown; the
    fee lines are still filled in, because "what eBay would take" is knowable without a COGS.
    """

    currency: str
    price_cents: int | None
    buyer_postage_cents: int
    gross_cents: int | None

    final_value_fee_percent: float
    final_value_fee_cents: int | None
    fixed_fee_cents: int
    ad_rate_percent: float
    ad_rate_source: AdRateSource
    ad_fee_cents: int | None
    total_fees_cents: int | None

    cost_cents: int | None
    cost_known: bool
    postage_cost_cents: int
    postage_cost_source: PostageCostSource
    postage_preset: str

    net_profit_cents: int | None
    margin_percent: float | None
    roi_percent: float | None
    break_even_price_cents: int | None


@dataclass(frozen=True, slots=True)
class MarginSummary:
    """Totals across many items — honest about what they cover.

    ``net_profit_cents`` sums only the items that have both a price and a cost; ``items`` counts
    every row considered, ``cost_known``/``cost_missing`` split them, and ``net_profit_items``
    says how many rows are behind the total.
    """

    #: The currency every total is in (they all share the assumptions' currency).
    currency: str = DEFAULT_CURRENCY
    items: int = 0
    cost_known: int = 0
    cost_missing: int = 0
    net_profit_items: int = 0
    gross_cents: int = 0
    fees_cents: int = 0
    postage_cents: int = 0
    cogs_cents: int = 0
    net_profit_cents: int | None = None
    margin_percent: float | None = None


def compute_margin(
    price_cents: int | None,
    *,
    cost_cents: int | None,
    postage_cost_cents: int | None = None,
    postage_preset: str | None = None,
    ad_rate_pct: float | None = None,
    defaults: Any = None,
) -> MarginBreakdown:
    """Price one item. Pure: no session, no I/O, no eBay call.

    ``defaults`` is the stored document (raw or normalised); ``None`` uses the seeded rates.
    An explicit ``postage_cost_cents`` beats the parcel-class default and is reported as
    ``postage_cost_source == "product"``. ``ad_rate_pct`` is the item's Promoted Listings
    override: ``None`` charges the account default (``ad_rate_source == "default"``), ``0``
    charges no ad fee, and any other rate is charged on ``gross`` (item price + buyer postage,
    the base eBay UK uses for Promoted Listings Standard).
    """
    document = normalise_margin_defaults(
        default_margin_defaults() if defaults is None else defaults
    )
    fee_rate = _rate(document["final_value_fee_percent"])
    if ad_rate_pct is None:
        ad_rate_value = float(document["ad_rate_percent"])
        ad_rate_source: AdRateSource = "default"
    else:
        ad_rate_value = _percent(ad_rate_pct, 0.0)
        ad_rate_source = "product"
    ad_rate = _rate(ad_rate_value)
    fixed_fee = int(document["fixed_fee_cents"])
    preset_name = resolved_preset(document, postage_preset)
    preset_cost, buyer_postage = postage_assumption(document, postage_preset)

    cost = None if cost_cents is None else max(0, int(cost_cents))
    source: PostageCostSource = "preset" if postage_cost_cents is None else "product"
    postage_cost = (
        preset_cost if postage_cost_cents is None else max(0, int(postage_cost_cents))
    )
    price = None if price_cents is None else int(price_cents)

    gross = None if price is None or price <= 0 else price + buyer_postage
    fvf = None if gross is None else _fee(gross, fee_rate)
    ad_fee = None if gross is None else _fee(gross, ad_rate)
    total_fees = None if fvf is None or ad_fee is None else fvf + fixed_fee + ad_fee

    if gross is None or total_fees is None or cost is None:
        net_profit: int | None = None
        margin: float | None = None
        roi: float | None = None
    else:
        net_profit = gross - total_fees - postage_cost - cost
        margin = _ratio(net_profit, gross)
        roi = _ratio(net_profit, cost)

    return MarginBreakdown(
        currency=str(document["currency"]),
        price_cents=price,
        buyer_postage_cents=buyer_postage,
        gross_cents=gross,
        final_value_fee_percent=float(document["final_value_fee_percent"]),
        final_value_fee_cents=fvf,
        fixed_fee_cents=fixed_fee,
        ad_rate_percent=float(ad_rate_value),
        ad_rate_source=ad_rate_source,
        ad_fee_cents=ad_fee,
        total_fees_cents=total_fees,
        cost_cents=cost,
        cost_known=cost is not None,
        postage_cost_cents=postage_cost,
        postage_cost_source=source,
        postage_preset=preset_name,
        net_profit_cents=net_profit,
        margin_percent=margin,
        roi_percent=roi,
        break_even_price_cents=_break_even_price(
            cost=cost,
            postage_cost=postage_cost,
            buyer_postage=buyer_postage,
            fixed_fee=fixed_fee,
            fee_rate=fee_rate,
            ad_rate=ad_rate,
        ),
    )


def summarise_margins(breakdowns: Iterable[MarginBreakdown]) -> MarginSummary:
    """Total a set of breakdowns without ever reading an unknown cost as zero."""
    items = cost_known = net_items = 0
    gross = fees = postage_cost = cogs = net = 0
    currency = DEFAULT_CURRENCY
    for breakdown in breakdowns:
        if items == 0:
            currency = breakdown.currency
        items += 1
        if breakdown.cost_known:
            cost_known += 1
        if breakdown.net_profit_cents is None or breakdown.gross_cents is None:
            continue
        net_items += 1
        gross += breakdown.gross_cents
        fees += breakdown.total_fees_cents or 0
        postage_cost += breakdown.postage_cost_cents
        cogs += breakdown.cost_cents or 0
        net += breakdown.net_profit_cents

    return MarginSummary(
        currency=currency,
        items=items,
        cost_known=cost_known,
        cost_missing=items - cost_known,
        net_profit_items=net_items,
        gross_cents=gross,
        fees_cents=fees,
        postage_cents=postage_cost,
        cogs_cents=cogs,
        net_profit_cents=net if net_items else None,
        margin_percent=_ratio(net, gross) if net_items else None,
    )


# --------------------------------------------------------------------------- #
# Stock refresh: markdown & margin floor (P7, 0 eBay calls)
# --------------------------------------------------------------------------- #
#: Hard ceiling on an auto-markdown and on a target margin (percent). A refresh may never cut
#: a price by 100%, nor chase a margin no fee model can reach.
MARKDOWN_MAX_PERCENT: Final = 90.0
TARGET_MARGIN_MAX_PERCENT: Final = 90.0

#: The highest price :func:`minimum_price_for_margin` will search (a sanity ceiling, not a
#: business rule): £10,000,000 — far above any single eBay listing this tool manages.
_MARGIN_FLOOR_CEILING_CENTS: Final = 1_000_000_000


def discounted_price_cents(price_cents: int, markdown_pct: Any) -> int:
    """``price_cents`` cut by ``markdown_pct`` percent, rounded half-up to the penny.

    Pure arithmetic (0 eBay calls). The result never drops below 1p (a zero price cannot be
    published) and the markdown is clamped to :data:`MARKDOWN_MAX_PERCENT`. A blank or zero
    markdown returns the price unchanged.
    """
    price = max(0, int(price_cents))
    if price == 0:
        return 0
    percent = min(max(_percent(markdown_pct, 0.0), 0.0), MARKDOWN_MAX_PERCENT)
    if percent <= 0:
        return price
    cut = (Decimal(price) * Decimal(str(percent)) / Decimal(100)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return max(1, int(Decimal(price) - cut))


def minimum_price_for_margin(
    target_margin_pct: Any,
    *,
    cost_cents: int | None,
    postage_cost_cents: int | None = None,
    postage_preset: str | None = None,
    ad_rate_pct: float | None = None,
    defaults: Any = None,
) -> int | None:
    """The cheapest price whose reported margin is at least ``target_margin_pct``.

    The floor an auto-markdown may not cross. ``None`` when the purchase cost is unknown
    (``NULL`` is not zero — see the module docstring) or when the fee assumptions leave no
    price that can reach the target (fee rate + ad rate at or above 100%).

    A binary search over whole pence on the *same* arithmetic :func:`compute_margin` reports
    (``net / gross`` quantised to two decimals), so the floor never disagrees with the margin
    the table shows by a rounding penny. A target of ``0`` yields the break-even price.
    """
    if cost_cents is None:
        return None
    target = min(max(_percent(target_margin_pct, 0.0), 0.0), TARGET_MARGIN_MAX_PERCENT)
    document = normalise_margin_defaults(
        default_margin_defaults() if defaults is None else defaults
    )
    fee_rate = _rate(document["final_value_fee_percent"])
    if ad_rate_pct is None:
        ad_rate_value = float(document["ad_rate_percent"])
    else:
        ad_rate_value = _percent(ad_rate_pct, 0.0)
    ad_rate = _rate(ad_rate_value)
    if Decimal(1) - fee_rate - ad_rate <= 0:
        return None
    fixed_fee = int(document["fixed_fee_cents"])
    preset_cost, buyer_postage = postage_assumption(document, postage_preset)
    postage_cost = preset_cost if postage_cost_cents is None else max(0, int(postage_cost_cents))
    cost = max(0, int(cost_cents))

    def margin_at(price: int) -> float | None:
        gross = price + buyer_postage
        if gross <= 0:
            return None
        net = _net_at_price(
            price,
            cost=cost,
            postage_cost=postage_cost,
            buyer_postage=buyer_postage,
            fixed_fee=fixed_fee,
            fee_rate=fee_rate,
            ad_rate=ad_rate,
        )
        return _ratio(net, gross)

    def meets(price: int) -> bool:
        value = margin_at(price)
        return value is not None and value >= target

    low = 0
    high = max(100, cost * 2)
    while not meets(high):
        low = high
        high *= 2
        if high > _MARGIN_FLOOR_CEILING_CENTS:
            return None
    while low + 1 < high:
        middle = (low + high) // 2
        if meets(middle):
            high = middle
        else:
            low = middle
    return high


# --------------------------------------------------------------------------- #
# Arithmetic
# --------------------------------------------------------------------------- #
def _fee(amount_cents: int, rate: Decimal) -> int:
    """A percentage of a pence amount, rounded half-up to a whole penny."""
    value = (Decimal(int(amount_cents)) * rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return int(value)


def _rate(percent: Any) -> Decimal:
    """``12.8`` → ``Decimal("0.128")`` (the stored document keeps percents human-readable)."""
    parsed = _number(percent)
    return (parsed if parsed is not None else Decimal(0)) / Decimal(100)


def _ratio(numerator: int, denominator: int) -> float | None:
    """``numerator`` as a percentage of ``denominator``, or ``None`` when that is meaningless."""
    if denominator <= 0:
        return None
    value = (Decimal(numerator) * 100 / Decimal(denominator)).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    return float(value)


def _net_at_price(
    price: int,
    *,
    cost: int,
    postage_cost: int,
    buyer_postage: int,
    fixed_fee: int,
    fee_rate: Decimal,
    ad_rate: Decimal,
) -> int:
    """Net profit at a hypothetical price — the same model :func:`compute_margin` applies."""
    gross = price + buyer_postage
    fees = _fee(gross, fee_rate) + fixed_fee + _fee(gross, ad_rate)
    return gross - fees - postage_cost - cost


def _break_even_price(
    *,
    cost: int | None,
    postage_cost: int,
    buyer_postage: int,
    fixed_fee: int,
    fee_rate: Decimal,
    ad_rate: Decimal,
) -> int | None:
    """The cheapest price whose net profit is not negative (rounded pennies included).

    Solving ``(p + charged)(1 - r - a) - fixed - postage - cost = 0`` for ``p`` gives the exact
    answer; the correction loops then move by a penny until the *reported* model agrees, so the
    UI never shows "break even at £5.36" beside a £-0.01 profit.
    """
    if cost is None:
        return None
    denominator = Decimal(1) - fee_rate - ad_rate
    if denominator <= 0:
        return None

    exact = Decimal(cost + postage_cost + fixed_fee) / denominator - Decimal(buyer_postage)
    candidate = max(0, int(exact.to_integral_value(rounding=ROUND_CEILING)))

    def net_at(price: int) -> int:
        return _net_at_price(
            price,
            cost=cost,
            postage_cost=postage_cost,
            buyer_postage=buyer_postage,
            fixed_fee=fixed_fee,
            fee_rate=fee_rate,
            ad_rate=ad_rate,
        )

    for _ in range(4):
        if candidate > 0 and net_at(candidate - 1) >= 0:
            candidate -= 1
        else:
            break
    for _ in range(4):
        if net_at(candidate) < 0:
            candidate += 1
        else:
            break
    return candidate


def _number(value: Any) -> Decimal | None:
    """Parse a stored number/string into a finite ``Decimal``; ``None`` when it is neither."""
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip().replace(",", ""))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _percent(value: Any, fallback: float) -> float:
    """A percentage clamped to ``0..100`` and rounded to two decimals."""
    parsed = _number(value)
    if parsed is None:
        parsed = Decimal(str(fallback))
    clamped = min(max(parsed, Decimal(0)), Decimal(100))
    return float(clamped.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _cents(value: Any, fallback: int) -> int:
    """A pence amount: whole pence, never negative; the fallback when absent/unparseable."""
    parsed = _number(value)
    if parsed is None:
        return fallback
    if parsed <= 0:
        return 0
    return int(parsed.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


__all__ = [
    "AD_RATE_MAX",
    "AD_RATE_MAX_DECIMALS",
    "AD_RATE_MIN",
    "AD_RATE_OUT_OF_RANGE_CODE",
    "DEFAULT_AD_RATE_PERCENT",
    "DEFAULT_CURRENCY",
    "DEFAULT_FINAL_VALUE_FEE_PERCENT",
    "DEFAULT_FIXED_FEE_CENTS",
    "DEFAULT_POSTAGE_ASSUMPTIONS",
    "MARGIN_DEFAULTS_DESCRIPTION",
    "MARGIN_DEFAULTS_KEY",
    "MARKDOWN_MAX_PERCENT",
    "TARGET_MARGIN_MAX_PERCENT",
    "AdRateSource",
    "MarginBreakdown",
    "MarginSummary",
    "PostageCostSource",
    "ad_rate_pct_error",
    "compute_margin",
    "default_margin_defaults",
    "default_preset_name",
    "discounted_price_cents",
    "effective_ad_rate_pct",
    "effective_preset",
    "margin_defaults",
    "minimum_price_for_margin",
    "normalise_ad_rate_pct",
    "normalise_margin_defaults",
    "postage_assumption",
    "resolved_preset",
    "summarise_margins",
]

