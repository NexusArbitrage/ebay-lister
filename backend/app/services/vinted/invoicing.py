"""Vinted invoicing (Phase 1B): VAT resolution, payout apportionment, invoices and credit notes.

Everything here is **local** — every function makes 0 Dotb calls. The mirror is read from
SQLite, the document is written to ``vinted_invoices`` and the PDF is rendered from the
snapshot on that row.

The three rules that carry the business meaning:

**VAT resolution (three tiers, fail safe).** A line's treatment is the first of:
``vinted_order_items.vat_treatment_override`` (a per-order correction) →
``products.vat_treatment`` (the product the item links to by SKU) → the item's
``catalog_id`` being listed in ``accounting.vinted_invoicing.zero_rated_catalog_ids`` →
``STANDARD``. A blank or unknown stored value is *unset*, never a crash and never zero
(under-charging VAT by accident is the one failure this rule refuses).

**Payout apportionment (largest remainder, integer cents only).** The invoice is for what
the seller actually receives, so ``payout_cents`` is split across the item lines in
proportion to their prices using the largest-remainder method: ``floor(payout × gᵢ / Σg)``
for every line, then one extra penny to the lines with the largest remainders (ties: the
largest price, then the lowest index). Negative or missing line prices weigh 0 and, when no
line has a price at all, the lines weigh equally. That guarantees ``0 ≤ grossᵢ``,
``Σ grossᵢ == payout_cents`` and — through ``netᵢ = grossᵢ − vatᵢ`` — the table's CHECK
(``gross_cents = net_cents + vat_cents``) without a single float. The difference between a
line's gross and its Vinted price (`apportioned_delta_cents`) is kept on the line for audit
and is **not** printed as postage: the HMRC document carries no shipping or Buyer Protection
fee line at all (those stay in the ``/vinted`` order drawer).

**The header rate.** A VAT-registered seller left at ``vat_rate_pct`` 0 falls back to the UK
standard 20% (the stored 0 means "not configured", not "charge nothing"); an unregistered
seller charges 0. ``MIXED`` is decided by the treatments present, not by rounded pennies:
all standard → the rate (``"20"``), all zero-rated → ``"0"``, both → ``"MIXED"``.

Documents are immutable snapshots: the lines, the VAT breakdown, the footer note, the seller
identity and the buyer/order details are copied onto the invoice row at issue time, so a
later settings or product edit never rewrites an issued document. Consequently the per-order
item override is refused (``409 VINTED_ORDER_INVOICED``) once the order has an invoice.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError
from app.db.base import utcnow
from app.db.enums import VintedInvoiceDocType, VintedOrderLifecycle, VintedVatTreatment
from app.models.product import Product
from app.models.vinted import VintedInvoice, VintedOrder, VintedOrderItem
from app.services import settings_service, vinted_service
from app.services.vinted.errors import (
    VintedCreditNoteExistsError,
    VintedCreditNoteNotAllowedError,
    VintedInvoicingDisabledError,
    VintedOrderInvoicedError,
    VintedOrderNotIssuableError,
    VintedVatReviewHoldError,
)
from app.services.vinted.payouts import (
    TAX_POINT_SOURCE_ISSUED,
    TAX_POINT_SOURCE_PAYOUT,
    TAX_POINT_SOURCE_REFUND,
)

#: The UK standard rate, used when a VAT-registered seller has left ``vat_rate_pct`` at 0.
UK_STANDARD_VAT_RATE_PCT = 20.0
#: Upper bound for a stored rate — a percentage of the gross, so 100% is already absurd.
MAX_VAT_RATE_PCT = 100.0

#: When an order becomes issuable: its lifecycle must be at least this far along.
ISSUE_ON_VALUES: tuple[str, ...] = ("DELIVERED_HOLD", "CLEARED_AVAILABLE")
DEFAULT_ISSUE_ON = "CLEARED_AVAILABLE"
#: Lifecycle rank for the threshold comparison; anything missing ranks below every threshold.
LIFECYCLE_RANK: dict[VintedOrderLifecycle, int] = {
    VintedOrderLifecycle.IN_TRANSIT: 0,
    VintedOrderLifecycle.DELIVERED_HOLD: 1,
    VintedOrderLifecycle.CLEARED_AVAILABLE: 2,
}

#: Lifecycle states under which an invoiced order owes a credit note (and a never-invoiced
#: order is skipped as ``refunded``).
REFUND_LIFECYCLES: tuple[VintedOrderLifecycle, ...] = (
    VintedOrderLifecycle.RETURNED_REFUNDED,
    VintedOrderLifecycle.CANCELLED,
)

#: The reasons ``generate_invoices`` reports for an order it did not invoice.
SKIP_ALREADY_INVOICED = "already_invoiced"
SKIP_NOT_READY = "not_ready"
SKIP_REFUNDED = "refunded"
SKIP_PAYOUT_MISSING = "payout_missing"
SKIP_NO_ITEMS = "no_items"
SKIP_VAT_REVIEW = "vat_review"
SKIP_UNKNOWN_ORDER = "unknown_order"

#: Longest prefix/counter text the settings document may carry.
MAX_PREFIX_CHARS = 12


# --------------------------------------------------------------------------- #
# Settings: small coercers, dataclasses, normalisers and loaders
# --------------------------------------------------------------------------- #
def _flag(value: Any, default: bool) -> bool:
    """Accept real JSON booleans plus the obvious string/number spellings."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def _text(value: Any, fallback: str = "") -> str:
    if value is None:
        return fallback
    return str(value).strip()


def _positive_int(value: Any, fallback: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return fallback
    return number if number >= 1 else fallback


def _rate(value: Any, fallback: float = 0.0) -> float:
    """A VAT rate as a percentage in ``[0, 100]``, rounded to two decimals."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return fallback
    if number != number or number < 0:  # NaN or negative
        return fallback
    return round(min(number, MAX_VAT_RATE_PCT), 2)


def _prefix(value: Any, fallback: str) -> str:
    cleaned = "".join(ch for ch in _text(value) if ch.isalnum() or ch in "-_")[:MAX_PREFIX_CHARS]
    return cleaned or fallback


def _catalog_ids(value: Any) -> tuple[int, ...]:
    """Vinted catalog ids as a sorted, de-duplicated tuple of positive ints."""
    if not isinstance(value, (list, tuple)):
        return ()
    ids: set[int] = set()
    for entry in value:
        if isinstance(entry, bool):
            continue
        try:
            number = int(str(entry).strip()) if not isinstance(entry, (int, float)) else int(entry)
        except (TypeError, ValueError):
            continue
        if number > 0:
            ids.add(number)
    return tuple(sorted(ids))


@dataclass(frozen=True, slots=True)
class SellerIdentity:
    """The seller block printed on every Vinted invoice (``accounting.seller_identity``)."""

    legal_name: str
    trading_name: str
    address_line1: str
    address_line2: str
    city: str
    postal_code: str
    country_code: str
    email: str
    phone: str
    vat_registered: bool
    vat_number: str
    company_number: str
    place_of_registration: str

    def as_dict(self) -> dict[str, Any]:
        """The snapshot shape stored on ``vinted_invoices.seller_snapshot``."""
        return {
            "legal_name": self.legal_name,
            "trading_name": self.trading_name,
            "address_line1": self.address_line1,
            "address_line2": self.address_line2,
            "city": self.city,
            "postal_code": self.postal_code,
            "country_code": self.country_code,
            "email": self.email,
            "phone": self.phone,
            "vat_registered": self.vat_registered,
            "vat_number": self.vat_number,
            "company_number": self.company_number,
            "place_of_registration": self.place_of_registration,
        }

    @property
    def display_name(self) -> str:
        """Legal name when set, else the trading name (what the PDF prints as the seller)."""
        return self.legal_name or self.trading_name



@dataclass(frozen=True, slots=True)
class InvoicingSettings:
    """The effective invoicing document (``accounting.vinted_invoicing``, defaults merged)."""

    enabled: bool
    invoice_prefix: str
    next_invoice_number: int
    credit_note_prefix: str
    next_credit_note_number: int
    vat_rate_pct: float
    issue_on: str
    notes: str
    zero_rated_catalog_ids: tuple[int, ...]
    auto_issue_on_sync: bool
    hold_unlinked_for_vat_review: bool

    def as_dict(self) -> dict[str, Any]:
        """The JSON document shape (as stored in ``app_settings``)."""
        return {
            "enabled": self.enabled,
            "invoice_prefix": self.invoice_prefix,
            "next_invoice_number": self.next_invoice_number,
            "credit_note_prefix": self.credit_note_prefix,
            "next_credit_note_number": self.next_credit_note_number,
            "vat_rate_pct": self.vat_rate_pct,
            "issue_on": self.issue_on,
            "notes": self.notes,
            "zero_rated_catalog_ids": list(self.zero_rated_catalog_ids),
            "auto_issue_on_sync": self.auto_issue_on_sync,
            "hold_unlinked_for_vat_review": self.hold_unlinked_for_vat_review,
        }


def normalise_seller_identity(raw: Any) -> SellerIdentity:
    """Merge a stored document over the defaults; every field becomes a safe value."""
    stored = raw if isinstance(raw, Mapping) else {}
    defaults = vinted_service.default_seller_identity()
    return SellerIdentity(
        legal_name=_text(stored.get("legal_name"), defaults["legal_name"]),
        trading_name=_text(stored.get("trading_name"), defaults["trading_name"]),
        address_line1=_text(stored.get("address_line1"), defaults["address_line1"]),
        address_line2=_text(stored.get("address_line2"), defaults["address_line2"]),
        city=_text(stored.get("city"), defaults["city"]),
        postal_code=_text(stored.get("postal_code"), defaults["postal_code"]),
        country_code=_text(stored.get("country_code"), defaults["country_code"]),
        email=_text(stored.get("email"), defaults["email"]),
        phone=_text(stored.get("phone"), defaults["phone"]),
        vat_registered=_flag(stored.get("vat_registered"), False),
        vat_number=_text(stored.get("vat_number"), defaults["vat_number"]),
        company_number=_text(stored.get("company_number"), defaults["company_number"]),
        place_of_registration=_text(
            stored.get("place_of_registration"), defaults["place_of_registration"]
        ),
    )


def normalise_invoicing_settings(raw: Any) -> InvoicingSettings:
    """Merge a stored document over the defaults, clamping every field into range."""
    stored = raw if isinstance(raw, Mapping) else {}
    defaults = vinted_service.default_vinted_invoicing()
    issue_on = _text(stored.get("issue_on"), defaults["issue_on"]).upper()
    if issue_on not in ISSUE_ON_VALUES:
        issue_on = DEFAULT_ISSUE_ON
    return InvoicingSettings(
        enabled=_flag(stored.get("enabled"), False),
        invoice_prefix=_prefix(stored.get("invoice_prefix"), "VIN"),
        next_invoice_number=_positive_int(stored.get("next_invoice_number"), 1),
        credit_note_prefix=_prefix(stored.get("credit_note_prefix"), "VCN"),
        next_credit_note_number=_positive_int(stored.get("next_credit_note_number"), 1),
        vat_rate_pct=_rate(stored.get("vat_rate_pct"), 0.0),
        issue_on=issue_on,
        notes=_text(stored.get("notes")),
        zero_rated_catalog_ids=_catalog_ids(stored.get("zero_rated_catalog_ids")),
        auto_issue_on_sync=_flag(stored.get("auto_issue_on_sync"), False),
        hold_unlinked_for_vat_review=_flag(stored.get("hold_unlinked_for_vat_review"), True),
    )


def load_seller_identity(db: Session) -> SellerIdentity:
    """The seller identity as currently stored (0 Dotb calls)."""
    raw = settings_service.get_value(db, vinted_service.SELLER_IDENTITY_KEY, {})
    return normalise_seller_identity(raw)


def load_invoicing_settings(db: Session) -> InvoicingSettings:
    """The effective invoicing settings (0 Dotb calls)."""
    raw = settings_service.get_value(db, vinted_service.VINTED_INVOICING_KEY, {})
    return normalise_invoicing_settings(raw)


def effective_vat_rate_pct(seller: SellerIdentity, config: InvoicingSettings) -> float:
    """The rate applied to a ``STANDARD`` line.

    Not registered → 0 (no VAT is charged). Registered → the stored rate, or the UK 20%
    standard when the stored rate is 0 (the seed value means "not configured yet").
    """
    if not seller.vat_registered:
        return 0.0
    if config.vat_rate_pct <= 0:
        return UK_STANDARD_VAT_RATE_PCT
    return config.vat_rate_pct


# --------------------------------------------------------------------------- #
# VAT resolution (the three tiers, fail safe to STANDARD)
# --------------------------------------------------------------------------- #
def vat_treatment_from(value: Any) -> VintedVatTreatment | None:
    """Parse a stored override/flag; blank or unknown is ``None`` (unset), never a crash."""
    if isinstance(value, VintedVatTreatment):
        return value
    if value is None:
        return None
    text = str(value).strip().upper()
    for treatment in VintedVatTreatment:
        if treatment.value == text:
            return treatment
    return None


def resolve_vat_treatment(
    *,
    override: Any = None,
    product_treatment: Any = None,
    catalog_id: int | None = None,
    zero_rated_catalog_ids: Sequence[int] = (),
) -> VintedVatTreatment:
    """The treatment for one line: override → product → zero-rated catalog → ``STANDARD``.

    Unknown values at any tier are *unset* and fall through to the next tier; the final
    fallback is always ``STANDARD`` so VAT is never under-charged by a typo.
    """
    override_treatment = vat_treatment_from(override)
    if override_treatment is not None:
        return override_treatment
    product_choice = vat_treatment_from(product_treatment)
    if product_choice is not None:
        return product_choice
    if catalog_id is not None and int(catalog_id) in {
        int(entry) for entry in zero_rated_catalog_ids
    }:
        return VintedVatTreatment.ZERO
    return VintedVatTreatment.STANDARD


def item_held_for_vat_review(
    item: VintedOrderItem,
    *,
    zero_rated_catalog_ids: Sequence[int] = (),
) -> bool:
    """``True`` when nothing can classify this line: unlinked, no override and no catalog hit.

    A linked product resolves (or defaults to standard), an explicit override resolves, and
    a zero-rated catalog hit resolves — an order containing a line that matches none of
    those waits for the owner's review while ``hold_unlinked_for_vat_review`` is on.
    """
    if item.vat_treatment_override is not None:
        return False
    if item.product_id is not None:
        return False
    if item.catalog_id is not None and int(item.catalog_id) in {
        int(entry) for entry in zero_rated_catalog_ids
    }:
        return False
    return True


# --------------------------------------------------------------------------- #
# Money: payout apportionment, VAT split, rate labels
# --------------------------------------------------------------------------- #
def apportion_payout(payout_cents: int, item_prices: Sequence[int | None]) -> list[int]:
    """Split ``payout_cents`` over the lines by largest remainder (integer cents only).

    Every line receives ``floor(payout × gᵢ / Σg)``, then the lines with the largest
    fractional remainders each take one extra penny until the shares sum to the payout
    exactly (ties broken by the largest price, then the lowest index). Negative or missing
    prices weigh 0; when *no* line carries a price the lines weigh equally, so the split is
    always defined. The result is mathematically bounded: every share is ≥ 0 whenever the
    payout is ≥ 0, and ``sum(result) == payout_cents`` for either sign of the payout.
    """
    count = len(item_prices)
    if count == 0:
        return []
    weights = [max(int(price), 0) if price is not None else 0 for price in item_prices]
    if sum(weights) == 0:
        weights = [1] * count
    total_weight = sum(weights)
    floors: list[int] = []
    remainders: list[int] = []
    for weight in weights:
        quotient, remainder = divmod(payout_cents * weight, total_weight)
        floors.append(quotient)
        remainders.append(remainder)
    deficit = payout_cents - sum(floors)
    shares = list(floors)
    if deficit > 0:
        order = sorted(range(count), key=lambda index: (-remainders[index], -weights[index], index))
        for index in order[:deficit]:
            shares[index] += 1
    return shares


def split_vat(gross_cents: int, rate_pct: float) -> tuple[int, int]:
    """``(net_cents, vat_cents)`` for a VAT-inclusive gross at ``rate_pct`` (half-up on VAT)."""
    if rate_pct <= 0:
        return gross_cents, 0
    try:
        rate = Decimal(str(rate_pct))
        vat = int(
            (Decimal(gross_cents) * rate / (Decimal(100) + rate)).quantize(
                Decimal("1"), rounding=ROUND_HALF_UP
            )
        )
    except InvalidOperation:  # pragma: no cover - Decimal(str(float)) is always parseable
        vat = 0
    return gross_cents - vat, vat


def format_rate_pct(rate_pct: float) -> str:
    """The printed rate label: ``20.0`` → ``"20"``, ``17.5`` → ``"17.5"``, ``0`` → ``"0"``."""
    text = f"{float(rate_pct):.2f}".rstrip("0").rstrip(".")
    return text or "0"


# --------------------------------------------------------------------------- #
# Building the document (pure: no database, no I/O)
# --------------------------------------------------------------------------- #
#: One line (or one VAT-breakdown row) as stored in the invoice's JSON snapshots.
Line = dict[str, Any]
#: ``products.id`` → the product, for the product tier of the VAT resolution.
ProductMap = Mapping[int, Product]


@dataclass(frozen=True, slots=True)
class InvoiceDocument:
    """The computed amounts of one invoice: lines, per-rate breakdown and header totals."""

    lines: tuple[Line, ...]
    vat_breakdown: tuple[Line, ...]
    net_cents: int
    vat_cents: int
    gross_cents: int
    vat_rate: str


def header_vat_rate(
    seller: SellerIdentity,
    applied_rate_pct: float,
    treatments: Sequence[VintedVatTreatment],
) -> str:
    """The rate printed in the header: ``"20"``, ``"0"`` or ``"MIXED"``.

    Decided by the treatments present, not by rounded pennies: an unregistered seller
    charges no VAT (``"0"``), all-zero lines are ``"0"``, all-standard lines print the
    applied rate and a bundle holding both is ``"MIXED"``.
    """
    if not seller.vat_registered or applied_rate_pct <= 0:
        return "0"
    present = set(treatments)
    if present == {VintedVatTreatment.STANDARD}:
        return format_rate_pct(applied_rate_pct)
    if not present or present == {VintedVatTreatment.ZERO}:
        return "0"
    return "MIXED"


def _vat_breakdown(lines: Sequence[Line]) -> tuple[Line, ...]:
    """One row per (rate, treatment) pair, largest rate first (the HMRC breakdown table)."""
    buckets: dict[tuple[str, str], Line] = {}
    for line in lines:
        key = (str(line["vat_rate"]), str(line["vat_treatment"]))
        bucket = buckets.get(key)
        if bucket is None:
            bucket = {
                "vat_rate": key[0],
                "vat_rate_pct": float(line["vat_rate_pct"]),
                "vat_treatment": key[1],
                "net_cents": 0,
                "vat_cents": 0,
                "gross_cents": 0,
            }
            buckets[key] = bucket
        bucket["net_cents"] = int(bucket["net_cents"]) + int(line["net_cents"])
        bucket["vat_cents"] = int(bucket["vat_cents"]) + int(line["vat_cents"])
        bucket["gross_cents"] = int(bucket["gross_cents"]) + int(line["gross_cents"])
    rows = sorted(
        buckets.values(),
        key=lambda row: (-float(row["vat_rate_pct"]), str(row["vat_treatment"])),
    )
    return tuple(rows)


def _price_of(item: VintedOrderItem | None) -> int:
    """The Vinted line price used as the apportionment weight (0 when unknown)."""
    if item is None or item.selling_price_cents is None:
        return 0
    return int(item.selling_price_cents)


def _line_treatment(
    item: VintedOrderItem, products: ProductMap, config: InvoicingSettings
) -> VintedVatTreatment:
    """The three-tier resolution for one linked item (see the module docstring)."""
    product = products.get(item.product_id) if item.product_id is not None else None
    return resolve_vat_treatment(
        override=item.vat_treatment_override,
        product_treatment=product.vat_treatment if product is not None else None,
        catalog_id=item.catalog_id,
        zero_rated_catalog_ids=config.zero_rated_catalog_ids,
    )


def _line_identity(order: VintedOrder, item: VintedOrderItem | None) -> Line:
    """The description half of one line (a zero-item order becomes one whole-payout line)."""
    if item is None:
        return {
            "dotb_order_item_id": None,
            "sku": None,
            "title": (order.title or "").strip()[:512] or "Vinted sale",
            "catalog_id": None,
            "product_id": None,
            "quantity": 1,
        }
    return {
        "dotb_order_item_id": item.dotb_order_item_id,
        "sku": item.sku,
        "title": (item.title or "").strip()[:512] or "Vinted item",
        "catalog_id": item.catalog_id,
        "product_id": item.product_id,
        "quantity": 1,
    }


def build_invoice_document(
    *,
    order: VintedOrder,
    items: Sequence[VintedOrderItem],
    products: ProductMap,
    seller: SellerIdentity,
    config: InvoicingSettings,
) -> InvoiceDocument:
    """Apportion ``payout_cents`` across the lines and split each line's VAT.

    An order with **no** items (issuable only via ``include_unlinked``) becomes one line
    for the whole payout, treated as standard; with items, every item is one line whose
    gross is its share of the payout (``apportioned_delta_cents`` records the difference
    from the Vinted price for audit). No shipping or Buyer Protection amount is ever
    added — the payout *is* the document total, so ``Σ gross == payout_cents``.
    """
    payout = int(order.payout_cents or 0)
    applied_rate = effective_vat_rate_pct(seller, config)
    priced: list[VintedOrderItem | None] = list(items) if items else [None]
    shares = apportion_payout(payout, [_price_of(item) for item in priced])

    lines: list[Line] = []
    for index, item in enumerate(priced):
        gross = int(shares[index])
        treatment = (
            VintedVatTreatment.STANDARD
            if item is None
            else _line_treatment(item, products, config)
        )
        line_rate = applied_rate if treatment is VintedVatTreatment.STANDARD else 0.0
        price = payout if item is None else _price_of(item)
        net, vat = split_vat(gross, line_rate)
        line = _line_identity(order, item)
        line.update(
            {
                "vat_treatment": treatment.value,
                "vat_rate": format_rate_pct(line_rate),
                "vat_rate_pct": float(line_rate),
                "item_price_cents": price,
                "apportioned_delta_cents": gross - price,
                "net_cents": net,
                "vat_cents": vat,
                "gross_cents": gross,
            }
        )
        lines.append(line)

    treatments = [VintedVatTreatment(str(line["vat_treatment"])) for line in lines]
    return InvoiceDocument(
        lines=tuple(lines),
        vat_breakdown=_vat_breakdown(lines),
        net_cents=sum(int(line["net_cents"]) for line in lines),
        vat_cents=sum(int(line["vat_cents"]) for line in lines),
        gross_cents=sum(int(line["gross_cents"]) for line in lines),
        vat_rate=header_vat_rate(seller, applied_rate, treatments),
    )


def buyer_snapshot(order: VintedOrder) -> dict[str, Any]:
    """The buyer/order block frozen onto the invoice at issue time."""
    return {
        "dotb_order_id": order.dotb_order_id,
        "order_date": order.order_date.isoformat() if order.order_date else None,
        "title": order.title,
        "buyer_login": order.buyer_login,
        "buyer_name": order.buyer_name,
        "buyer_country_code": order.buyer_country_code,
        "ship_name": order.ship_name,
        "ship_line1": order.ship_line1,
        "ship_line2": order.ship_line2,
        "ship_city": order.ship_city,
        "ship_postal_code": order.ship_postal_code,
        "ship_country_code": order.ship_country_code,
        "account_login": order.account_login,
    }


# --------------------------------------------------------------------------- #
# Issuing documents (database-facing; still 0 Dotb calls)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class SkippedOrder:
    """One order ``generate_invoices`` did not invoice, and why."""

    dotb_order_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class GenerateOutcome:
    """What one ``generate_invoices`` run issued and what it left alone."""

    invoices: tuple[VintedInvoice, ...]
    skipped: tuple[SkippedOrder, ...]
    #: Credit notes auto-issued for invoiced orders that are now refunded or cancelled.
    credit_notes: tuple[VintedInvoice, ...] = ()


@dataclass(frozen=True, slots=True)
class InvoicePageView:
    """One page of issued documents plus the total matching the filters."""

    items: tuple[VintedInvoice, ...]
    total: int
    limit: int
    offset: int


def products_for_items(db: Session, items: Sequence[VintedOrderItem]) -> dict[int, Product]:
    """The linked products for ``items`` keyed by id (one query; empty when none linked)."""
    product_ids = {item.product_id for item in items if item.product_id is not None}
    if not product_ids:
        return {}
    rows = db.scalars(select(Product).where(Product.id.in_(product_ids)))
    return {int(product.id): product for product in rows}


def items_for_order(db: Session, order: VintedOrder) -> list[VintedOrderItem]:
    """The order's line items in mirror order."""
    return list(
        db.scalars(
            select(VintedOrderItem)
            .where(VintedOrderItem.order_id == order.id)
            .order_by(VintedOrderItem.id)
        )
    )


def order_held_for_vat_review(
    items: Sequence[VintedOrderItem], config: InvoicingSettings
) -> bool:
    """``True`` while the hold switch is on and the order cannot be classified yet.

    An order with no lines at all is held too (the drawer can still issue it with
    ``include_unlinked``); a line that is unlinked with no override and no zero-rated
    catalog hit holds the order regardless.
    """
    if not config.hold_unlinked_for_vat_review:
        return False
    if not items:
        return True
    return any(
        item_held_for_vat_review(item, zero_rated_catalog_ids=config.zero_rated_catalog_ids)
        for item in items
    )


def _issue_threshold_rank(config: InvoicingSettings) -> int:
    try:
        state = VintedOrderLifecycle(config.issue_on)
    except ValueError:
        state = VintedOrderLifecycle.CLEARED_AVAILABLE
    return LIFECYCLE_RANK.get(state, LIFECYCLE_RANK[VintedOrderLifecycle.CLEARED_AVAILABLE])


def skip_reason(
    order: VintedOrder,
    items: Sequence[VintedOrderItem],
    config: InvoicingSettings,
    *,
    include_unlinked: bool = False,
) -> str | None:
    """Why ``order`` cannot be invoiced right now, or ``None`` when it can."""
    if order.lifecycle_state in REFUND_LIFECYCLES:
        return SKIP_REFUNDED
    rank = LIFECYCLE_RANK.get(order.lifecycle_state, -1)
    if rank < _issue_threshold_rank(config):
        return SKIP_NOT_READY
    if order.payout_cents is None:
        return SKIP_PAYOUT_MISSING
    if not config.hold_unlinked_for_vat_review:
        return None
    if not items:
        return None if include_unlinked else SKIP_NO_ITEMS
    if order_held_for_vat_review(items, config):
        return SKIP_VAT_REVIEW
    return None


def _error_for_skip(reason: str) -> Exception:
    if reason in (SKIP_NO_ITEMS, SKIP_VAT_REVIEW):
        return VintedVatReviewHoldError()
    return VintedOrderNotIssuableError(reason)


def _merged_invoicing_document(db: Session) -> dict[str, Any]:
    """The stored invoicing document with every default key filled in (owner edits kept)."""
    raw = settings_service.get_value(db, vinted_service.VINTED_INVOICING_KEY, {})
    document = dict(raw) if isinstance(raw, Mapping) else {}
    for key, value in vinted_service.default_vinted_invoicing().items():
        document.setdefault(key, value)
    return document


def _allocate_number(db: Session, doc_type: VintedInvoiceDocType) -> tuple[str, int]:
    """Take the next document number and persist the incremented counter (``VIN-0001`` …)."""
    document = _merged_invoicing_document(db)
    config = normalise_invoicing_settings(document)
    if doc_type is VintedInvoiceDocType.CREDIT_NOTE:
        prefix, sequence, key = (
            config.credit_note_prefix,
            config.next_credit_note_number,
            "next_credit_note_number",
        )
    else:
        prefix, sequence, key = (
            config.invoice_prefix,
            config.next_invoice_number,
            "next_invoice_number",
        )
    updated = config.as_dict()
    updated[key] = sequence + 1
    setting = settings_service.set_value(
        db,
        vinted_service.VINTED_INVOICING_KEY,
        updated,
        description=vinted_service.VINTED_INVOICING_DESCRIPTION,
    )
    setting.updated_at = utcnow()
    db.flush()
    return f"{prefix}-{sequence:04d}", sequence


def _currency_of(order: VintedOrder | None) -> str:
    value = (order.currency or "").strip().upper() if order is not None else ""
    return value[:8] or "GBP"


def _midnight(moment: datetime) -> datetime:
    """``2026-12-21 14:03`` → ``2026-12-21 00:00`` — a tax point is a date, stored at midnight."""
    return datetime.combine(moment.date(), time.min)


def invoice_tax_point(order: VintedOrder) -> tuple[datetime | None, str | None]:
    """The cash-basis tax point an invoice takes at issue (Phase 2A).

    Under UK VAT Cash Accounting the tax point is the **withdrawal**, so an invoice issued for
    an order that is already batched (``withdrawn_at`` stamped by the payout ledger) is dated by
    that withdrawal. An order no payout has matched yet keeps ``NULL`` — the PDF prints the
    cash-accounting wording and the payout stamps the date when the money lands.
    """
    if order.withdrawn_at is None:
        return None, None
    return _midnight(order.withdrawn_at), TAX_POINT_SOURCE_PAYOUT


def credit_note_tax_point(
    order: VintedOrder | None, moment: datetime
) -> tuple[datetime, str]:
    """The tax point of a credit note: the refund date, else the issue date as a fallback.

    ``REFUND`` when the mirrored order carries ``refunded_at`` or ``cancelled_at`` (the day the
    money went back); otherwise ``ISSUED`` — the credit note is dated by the moment it was
    issued and the VAT summary flags it as an estimated tax point.
    """
    refund_moment = (
        (order.refunded_at or order.cancelled_at) if order is not None else None
    )
    if refund_moment is not None:
        return _midnight(refund_moment), TAX_POINT_SOURCE_REFUND
    return _midnight(moment), TAX_POINT_SOURCE_ISSUED


def _build_invoice(
    db: Session,
    order: VintedOrder,
    items: Sequence[VintedOrderItem],
    *,
    seller: SellerIdentity,
    config: InvoicingSettings,
    now: datetime,
) -> VintedInvoice:
    """Compute, number and store one ``INVOICE`` row for ``order`` (caller commits)."""
    products = products_for_items(db, items)
    document = build_invoice_document(
        order=order, items=items, products=products, seller=seller, config=config
    )
    number, sequence = _allocate_number(db, VintedInvoiceDocType.INVOICE)
    tax_point_date, tax_point_source = invoice_tax_point(order)
    invoice = VintedInvoice(
        order_id=order.id,
        invoice_number=number,
        doc_type=VintedInvoiceDocType.INVOICE,
        sequence_number=sequence,
        issued_at=now,
        # Under UK VAT Cash Accounting the tax point is the withdrawal, never the issue
        # moment: NULL until a payout batches the order (Phase 2A stamps PAYOUT here).
        tax_point_date=tax_point_date,
        tax_point_source=tax_point_source,
        currency=_currency_of(order),
        net_cents=document.net_cents,
        vat_cents=document.vat_cents,
        gross_cents=document.gross_cents,
        vat_rate=document.vat_rate,
        lines=[dict(line) for line in document.lines],
        vat_breakdown=[dict(row) for row in document.vat_breakdown],
        # Frozen here so a later settings edit never rewrites an issued document.
        notes=config.notes.strip() or None,
        seller_snapshot=seller.as_dict(),
        buyer_snapshot=buyer_snapshot(order),
    )
    db.add(invoice)
    db.flush()
    return invoice


def invoice_for_order(db: Session, order_id: int) -> VintedInvoice | None:
    """The order's invoice (the one ``INVOICE`` document), or ``None``."""
    return db.scalar(
        select(VintedInvoice).where(
            VintedInvoice.order_id == order_id,
            VintedInvoice.doc_type == VintedInvoiceDocType.INVOICE,
        )
    )


def issue_invoice(
    db: Session,
    order: VintedOrder,
    *,
    include_unlinked: bool = False,
    now: datetime | None = None,
) -> VintedInvoice:
    """Issue the one invoice for ``order`` (raises the typed 409s when it cannot)."""
    if invoice_for_order(db, order.id) is not None:
        raise VintedOrderInvoicedError()
    config = load_invoicing_settings(db)
    items = items_for_order(db, order)
    reason = skip_reason(order, items, config, include_unlinked=include_unlinked)
    if reason is not None:
        raise _error_for_skip(reason)
    return _build_invoice(
        db,
        order,
        items,
        seller=load_seller_identity(db),
        config=config,
        now=now or utcnow(),
    )


def generate_invoices(
    db: Session,
    *,
    include_unlinked: bool = False,
    dotb_order_ids: Sequence[str] | None = None,
    now: datetime | None = None,
    require_enabled: bool = True,
) -> GenerateOutcome:
    """Issue every due invoice and credit note (0 Dotb calls), reporting what was skipped.

    Without ``dotb_order_ids`` every mirrored order is considered in order-date order;
    with them, only those orders (unknown ids are reported, not an error). Manual runs
    refuse while the invoicing switch is off; the sync's auto-issue passes
    ``require_enabled=False`` after checking the switch itself.

    An order that already has an invoice and has since become refunded or cancelled gets
    its one linked credit note from the same run (exactly once); a refunded order that was
    never invoiced stays skipped as ``refunded`` and gets no credit note.
    """
    config = load_invoicing_settings(db)
    if require_enabled and not config.enabled:
        raise VintedInvoicingDisabledError()
    seller = load_seller_identity(db)
    moment = now or utcnow()
    invoices_by_order: dict[int, VintedInvoice] = {}
    for invoice in db.scalars(
        select(VintedInvoice).where(
            VintedInvoice.order_id.is_not(None),
            VintedInvoice.doc_type == VintedInvoiceDocType.INVOICE,
        )
    ):
        if invoice.order_id is not None:
            invoices_by_order[int(invoice.order_id)] = invoice
    credited: set[int] = {
        int(invoice_id)
        for invoice_id in db.scalars(
            select(VintedInvoice.related_invoice_id).where(
                VintedInvoice.doc_type == VintedInvoiceDocType.CREDIT_NOTE,
                VintedInvoice.related_invoice_id.is_not(None),
            )
        )
        if invoice_id is not None
    }
    skipped: list[SkippedOrder] = []
    orders: list[VintedOrder] = []
    if dotb_order_ids is not None:
        for raw_id in dotb_order_ids:
            order_id = str(raw_id).strip()
            if not order_id:
                continue
            order = db.scalar(select(VintedOrder).where(VintedOrder.dotb_order_id == order_id))
            if order is None:
                skipped.append(SkippedOrder(dotb_order_id=order_id, reason=SKIP_UNKNOWN_ORDER))
                continue
            orders.append(order)
    else:
        orders = list(
            db.scalars(
                select(VintedOrder).order_by(
                    VintedOrder.order_date.asc().nullsfirst(), VintedOrder.id.asc()
                )
            )
        )

    issued: list[VintedInvoice] = []
    credit_notes: list[VintedInvoice] = []
    for order in orders:
        existing = invoices_by_order.get(int(order.id))
        if existing is not None:
            if order.lifecycle_state in REFUND_LIFECYCLES and int(existing.id) not in credited:
                credit_notes.append(issue_credit_note(db, existing.invoice_number, now=moment))
                credited.add(int(existing.id))
            else:
                skipped.append(
                    SkippedOrder(dotb_order_id=order.dotb_order_id, reason=SKIP_ALREADY_INVOICED)
                )
            continue
        items = items_for_order(db, order)
        reason = skip_reason(order, items, config, include_unlinked=include_unlinked)
        if reason is not None:
            skipped.append(SkippedOrder(dotb_order_id=order.dotb_order_id, reason=reason))
            continue
        invoice = _build_invoice(db, order, items, seller=seller, config=config, now=moment)
        issued.append(invoice)
        invoices_by_order[int(order.id)] = invoice
    return GenerateOutcome(
        invoices=tuple(issued),
        skipped=tuple(skipped),
        credit_notes=tuple(credit_notes),
    )


# --------------------------------------------------------------------------- #
# Credit notes
# --------------------------------------------------------------------------- #
#: The money fields negated on a credit note's line and breakdown snapshots.
NEGATED_LINE_KEYS = ("apportioned_delta_cents", "net_cents", "vat_cents", "gross_cents")
NEGATED_BREAKDOWN_KEYS = ("net_cents", "vat_cents", "gross_cents")


def credit_note_for_invoice(db: Session, invoice_id: int) -> VintedInvoice | None:
    """The credit note that cancels ``invoice_id``, or ``None``."""
    return db.scalar(
        select(VintedInvoice).where(
            VintedInvoice.related_invoice_id == invoice_id,
            VintedInvoice.doc_type == VintedInvoiceDocType.CREDIT_NOTE,
        )
    )


def _negate(rows: Sequence[Mapping[str, Any]], keys: Sequence[str]) -> list[dict[str, Any]]:
    """A copy of snapshot rows with the money fields negated (the credit-note mirror)."""
    negated: list[dict[str, Any]] = []
    for row in rows:
        copy = dict(row)
        for key in keys:
            if key in copy:
                copy[key] = -int(copy.get(key) or 0)
        negated.append(copy)
    return negated


def issue_credit_note(
    db: Session, invoice_number: str, *, now: datetime | None = None
) -> VintedInvoice:
    """Issue the one credit note for ``invoice_number`` (negated snapshot, 0 Dotb calls)."""
    invoice = get_invoice(db, invoice_number)
    if invoice.doc_type is not VintedInvoiceDocType.INVOICE:
        raise VintedCreditNoteNotAllowedError()
    if credit_note_for_invoice(db, int(invoice.id)) is not None:
        raise VintedCreditNoteExistsError()
    moment = now or utcnow()
    number, sequence = _allocate_number(db, VintedInvoiceDocType.CREDIT_NOTE)
    order = db.get(VintedOrder, invoice.order_id) if invoice.order_id is not None else None
    # Phase 2A: a credit note is dated by the refund itself (REFUND), or by its issue moment
    # (ISSUED) when the mirror carried no refund date — the VAT summary flags those.
    tax_point_date, tax_point_source = credit_note_tax_point(order, moment)
    credit_note = VintedInvoice(
        order_id=invoice.order_id,
        invoice_number=number,
        doc_type=VintedInvoiceDocType.CREDIT_NOTE,
        sequence_number=sequence,
        issued_at=moment,
        tax_point_date=tax_point_date,
        tax_point_source=tax_point_source,
        currency=invoice.currency,
        net_cents=-int(invoice.net_cents),
        vat_cents=-int(invoice.vat_cents),
        gross_cents=-int(invoice.gross_cents),
        vat_rate=invoice.vat_rate,
        related_invoice_id=int(invoice.id),
        lines=_negate(invoice.lines or [], NEGATED_LINE_KEYS),
        vat_breakdown=_negate(invoice.vat_breakdown or [], NEGATED_BREAKDOWN_KEYS),
        # The credit note keeps the invoice's frozen footer note.
        notes=invoice.notes,
        seller_snapshot=dict(invoice.seller_snapshot or {}),
        buyer_snapshot=dict(invoice.buyer_snapshot or {}),
    )
    db.add(credit_note)
    db.flush()
    return credit_note


def related_invoice_number(db: Session, invoice: VintedInvoice) -> str | None:
    """The invoice number a credit note points at (``None`` for an invoice)."""
    if invoice.related_invoice_id is None:
        return None
    return db.scalar(
        select(VintedInvoice.invoice_number).where(VintedInvoice.id == invoice.related_invoice_id)
    )


# --------------------------------------------------------------------------- #
# Queries and the per-order VAT override
# --------------------------------------------------------------------------- #
def list_invoices(
    db: Session,
    *,
    doc_type: VintedInvoiceDocType | None = None,
    dotb_order_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> InvoicePageView:
    """One page of issued documents, newest first (0 Dotb calls)."""
    conditions = []
    if doc_type is not None:
        conditions.append(VintedInvoice.doc_type == doc_type)
    order_ref = (dotb_order_id or "").strip()
    if order_ref:
        conditions.append(
            VintedInvoice.order_id.in_(
                select(VintedOrder.id).where(VintedOrder.dotb_order_id == order_ref)
            )
        )
    total = int(
        db.scalar(select(func.count()).select_from(VintedInvoice).where(*conditions)) or 0
    )
    statement = (
        select(VintedInvoice)
        .where(*conditions)
        .order_by(VintedInvoice.issued_at.desc().nullslast(), VintedInvoice.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return InvoicePageView(
        items=tuple(db.scalars(statement)), total=total, limit=limit, offset=offset
    )


def get_invoice(db: Session, invoice_number: str) -> VintedInvoice:
    """One document by its number; ``NotFoundError`` when it was never issued."""
    reference = invoice_number.strip()
    invoice = db.scalar(select(VintedInvoice).where(VintedInvoice.invoice_number == reference))
    if invoice is None:
        raise NotFoundError(
            f"Vinted invoice {invoice_number!r} does not exist.",
            details={"invoice_number": invoice_number},
        )
    return invoice


def item_resolutions(
    db: Session, items: Sequence[VintedOrderItem]
) -> list[tuple[VintedOrderItem, VintedVatTreatment]]:
    """Every item paired with the treatment an invoice would print for it right now."""
    config = load_invoicing_settings(db)
    products = products_for_items(db, items)
    return [(item, _line_treatment(item, products, config)) for item in items]


def set_item_vat_treatment(
    db: Session,
    *,
    dotb_order_id: str,
    dotb_order_item_id: str,
    treatment: VintedVatTreatment | None,
) -> tuple[VintedOrderItem, VintedVatTreatment]:
    """Set (or clear, with ``None``) one line's VAT override; ``409`` once invoiced."""
    order = db.scalar(
        select(VintedOrder).where(VintedOrder.dotb_order_id == dotb_order_id.strip())
    )
    if order is None:
        raise NotFoundError(
            f"Vinted order {dotb_order_id!r} is not in the mirror. Run a sync first.",
            details={"dotb_order_id": dotb_order_id},
        )
    item = db.scalar(
        select(VintedOrderItem).where(
            VintedOrderItem.order_id == order.id,
            VintedOrderItem.dotb_order_item_id == dotb_order_item_id.strip(),
        )
    )
    if item is None:
        raise NotFoundError(
            f"Vinted order {dotb_order_id!r} has no item {dotb_order_item_id!r}.",
            details={"dotb_order_id": dotb_order_id, "dotb_order_item_id": dotb_order_item_id},
        )
    if invoice_for_order(db, int(order.id)) is not None:
        raise VintedOrderInvoicedError(
            "The order's VAT treatment is locked: its invoice already snapshots the "
            "treatment it was issued with.",
            details={"dotb_order_id": order.dotb_order_id, "invoice_locked": True},
        )
    item.vat_treatment_override = treatment
    db.flush()
    config = load_invoicing_settings(db)
    resolved = _line_treatment(item, products_for_items(db, [item]), config)
    return item, resolved


__all__ = [
    "DEFAULT_ISSUE_ON",
    "ISSUE_ON_VALUES",
    "MAX_VAT_RATE_PCT",
    "REFUND_LIFECYCLES",
    "SKIP_ALREADY_INVOICED",
    "SKIP_NO_ITEMS",
    "SKIP_NOT_READY",
    "SKIP_PAYOUT_MISSING",
    "SKIP_REFUNDED",
    "SKIP_UNKNOWN_ORDER",
    "SKIP_VAT_REVIEW",
    "UK_STANDARD_VAT_RATE_PCT",
    "GenerateOutcome",
    "InvoicingSettings",
    "InvoiceDocument",
    "InvoicePageView",
    "SellerIdentity",
    "SkippedOrder",
    "apportion_payout",
    "build_invoice_document",
    "buyer_snapshot",
    "credit_note_for_invoice",
    "credit_note_tax_point",
    "effective_vat_rate_pct",
    "format_rate_pct",
    "generate_invoices",
    "get_invoice",
    "header_vat_rate",
    "invoice_for_order",
    "issue_credit_note",
    "invoice_tax_point",
    "issue_invoice",
    "item_held_for_vat_review",
    "item_resolutions",
    "items_for_order",
    "list_invoices",
    "load_invoicing_settings",
    "load_seller_identity",
    "normalise_invoicing_settings",
    "normalise_seller_identity",
    "order_held_for_vat_review",
    "products_for_items",
    "related_invoice_number",
    "resolve_vat_treatment",
    "set_item_vat_treatment",
    "skip_reason",
    "split_vat",
    "vat_treatment_from",
]










