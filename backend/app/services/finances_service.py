"""eBay Finances service — sync payouts/fees into SQLite, then answer everything locally.

The whole module is shaped by one rule: **spending calls is the exception, reading is free.**

* ``estimate_sync`` — 0 calls: prices a sync (3 calls minimum) and counts what is cached;
* ``run_sync`` — the only write path. Fetches payouts, transactions and the funds summary,
  upserts by natural key (``payout_id``; transactions by
  ``(transaction_id, transaction_type, booking_entry)`` — eBay reuses one ``transactionId``
  for the ``SHIPPING_LABEL``/``DEBIT`` + ``TRANSFER``/``CREDIT`` pair a label purchase
  emits), replaces fee lines wholesale and reconciles ``SUM(transactions.amount_cents)``
  against each payout amount. Fully re-runnable: a second run corrects rows rather than
  duplicating them;
* ``summary`` / ``list_payouts`` / ``payout_detail`` / ``export_csv`` — 0 calls. They read the
  mirror through :mod:`app.services.finance_breakdown`, whose sums are integer pence.

**Fee lines** are parsed from real ``apiz.ebay.com`` payloads, in this order: the per-line
``orderLineItems[].marketplaceFees[]`` (where eBay UK actually sends selling fees), then a
top-level ``marketplaceFees[]``, then a legacy top-level ``fees[]``. Fee rows keep eBay's
positive magnitude in ``amount_cents``; ``booking_entry`` carries the direction. A
``REFUND``'s fee lines are fee **credits** (``booking_entry = "CREDIT"``). When a payload
carries no fee lines at all, :func:`_derived_fee_rows` derives them so the math still
reconciles: a ``NON_SALE_CHARGE`` with a top-level ``feeType`` *is* its fee in either
direction (``AD_FEE`` → Promoted Listings; a ``CREDIT`` is an ad-fee refund recorded with
``booking_entry = "CREDIT"``), and any other transaction with ``totalFeeAmount`` gets one
``TOTAL_FEES`` line (a charge, or a credit when the parent is a ``REFUND``).
``order_id`` falls back to ``references[].referenceId`` where ``referenceType == "ORDER_ID"``
(Promoted Listings charges link back to their order that way).

``run_sync(force=False)`` short-circuits when a completed sync finished less than
:data:`MIN_SYNC_INTERVAL_SECONDS` ago (a double-clicked button must not spend calls twice);
``force=True`` always re-fetches.

``payout_detail(refresh=True, ...)`` is the one read that can spend a call: exactly 1
(``getPayout``) to refresh a payout's bank metadata, after which the payout's stored raw
transaction payloads are **re-parsed locally** (0 extra calls) so rows pick up the current
fee/order parsing in place. Transaction *data* still only changes on a sync.
"""

from __future__ import annotations

import csv
import io
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app.core.config import Settings, get_settings
from app.core.exceptions import NotFoundError, ValidationAppError
from app.core.logging import get_logger
from app.db.base import utcnow
from app.models.dispatch import DispatchUnit
from app.models.finance import (
    EbayFinanceSyncRun,
    EbayFinanceTransaction,
    EbayPayout,
    EbayTransactionFee,
)
from app.models.product import Product
from app.services import finance_breakdown, settings_service
from app.services.ebay import finances
from app.services.ebay.client import EbayClient
from app.services.ebay.errors import EbayApiError

logger = get_logger("finances")

#: ``app_settings`` key holding the UK VAT assumptions (seeded by migration 0014).
VAT_SETTINGS_KEY: Final = "accounting.uk_vat"
VAT_SETTINGS_DESCRIPTION: Final = (
    "UK VAT status for the Finances breakdown: scheme, standard rate, flat rate and whether "
    "eBay fees are VAT-inclusive."
)

#: The sync window defaults; the walk stays well inside ``MAX_SYNC_WINDOW_DAYS`` so a typo
#: cannot ask eBay for a decade of data.
DEFAULT_SYNC_WINDOW_DAYS: Final = 90
MAX_SYNC_WINDOW_DAYS: Final = 365

#: A completed sync younger than this is reused by ``run_sync(force=False)`` (0 calls).
MIN_SYNC_INTERVAL_SECONDS: Final = 300

#: Lowest possible cost of a sync: 1 payouts page + 1 transactions page + 1 funds summary.
MIN_SYNC_CALLS: Final = 3

SYNC_STATUS_RUNNING: Final = "RUNNING"
SYNC_STATUS_COMPLETED: Final = "COMPLETED"
SYNC_STATUS_WITH_ERRORS: Final = "COMPLETED_WITH_ERRORS"
SYNC_STATUS_FAILED: Final = "FAILED"
COMPLETED_STATUSES: Final[frozenset[str]] = frozenset(
    {SYNC_STATUS_COMPLETED, SYNC_STATUS_WITH_ERRORS}
)


# --------------------------------------------------------------------------- #
# The UK VAT document
# --------------------------------------------------------------------------- #
def default_vat_settings() -> dict[str, Any]:
    """A fresh copy of the seeded document: not VAT-registered, UK rates pre-filled."""
    return {
        "vat_scheme": "NONE",
        "vat_rate_pct": finance_breakdown.DEFAULT_VAT_RATE_PCT,
        "flat_rate_pct": finance_breakdown.DEFAULT_FLAT_RATE_PCT,
        "ebay_fees_include_vat": True,
    }


def _percentage(raw: Any, default: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    return round(min(max(value, 0.0), 100.0), 2)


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
    if isinstance(value, (int, float)):
        return bool(value)
    return default


def normalise_vat_settings(raw: Any) -> dict[str, Any]:
    """Merge a stored document over the defaults, clamping rates to 0-100."""
    stored = raw if isinstance(raw, Mapping) else {}
    scheme = str(stored.get("vat_scheme") or "NONE").strip().upper()
    if scheme not in finance_breakdown.VAT_SCHEMES:
        scheme = "NONE"
    return {
        "vat_scheme": scheme,
        "vat_rate_pct": _percentage(
            stored.get("vat_rate_pct"), finance_breakdown.DEFAULT_VAT_RATE_PCT
        ),
        "flat_rate_pct": _percentage(
            stored.get("flat_rate_pct"), finance_breakdown.DEFAULT_FLAT_RATE_PCT
        ),
        "ebay_fees_include_vat": _as_bool(stored.get("ebay_fees_include_vat"), True),
    }


def vat_settings(db: Session) -> dict[str, Any]:
    """The effective VAT assumptions (one row read, 0 eBay calls)."""
    return normalise_vat_settings(
        settings_service.get_value(db, VAT_SETTINGS_KEY, default_vat_settings())
    )


# --------------------------------------------------------------------------- #
# Parsing eBay payloads
# --------------------------------------------------------------------------- #
def parse_amount_cents(amount: Any) -> int | None:
    """Magnitude in pence from eBay's ``{"value": "12.34", "currency": "GBP"}`` (or ``None``)."""
    if not isinstance(amount, Mapping):
        return None
    raw = amount.get("value")
    if raw is None:
        return None
    try:
        parsed = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError):
        return None
    return int((abs(parsed) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def amount_currency(amount: Any, default: str) -> str:
    """The currency on an amount object, else ``default`` (normalised, never blank)."""
    if isinstance(amount, Mapping):
        currency = str(amount.get("currency") or "").strip().upper()
        if currency:
            return currency
    return (default or "").strip().upper() or "GBP"


def signed_amount_cents(amount: Any, booking_entry: Any) -> int:
    """Apply eBay's ``bookingEntry`` to the magnitude: ``CREDIT`` -> +, ``DEBIT`` -> -.

    eBay reports ``amount.value`` as a positive magnitude and puts the direction in
    ``bookingEntry``. Storing the canonical signed value is what makes
    ``SUM(amount_cents) == payout.amount_cents`` reconcile on real UK payloads. When eBay
    omits the entry, the sign already on ``value`` is honoured instead.
    """
    magnitude = parse_amount_cents(amount) or 0
    entry = str(booking_entry or "").strip().upper()
    if entry == "DEBIT":
        return -magnitude
    if entry == "CREDIT":
        return magnitude
    if isinstance(amount, Mapping):
        try:
            if Decimal(str(amount.get("value")).strip()) < 0:
                return -magnitude
        except (InvalidOperation, ValueError):
            pass
    return magnitude


def _naive_utc(moment: datetime) -> datetime:
    if moment.tzinfo is not None:
        moment = moment.astimezone(UTC).replace(tzinfo=None)
    return moment


def parse_ebay_datetime(value: Any) -> datetime | None:
    """eBay's ISO-8601 timestamp -> naive UTC datetime (``None`` when absent/unparseable)."""
    if not value:
        return None
    if isinstance(value, datetime):
        return _naive_utc(value)
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return _naive_utc(parsed)


def _text(value: Any, limit: int | None = None) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:limit] if limit is not None else text


# --------------------------------------------------------------------------- #
# Sync window
# --------------------------------------------------------------------------- #
def resolve_window(
    days: int | None = None, *, now: datetime | None = None
) -> tuple[datetime, datetime, int]:
    """``(start, end, days)`` for a sync/read window, validated against the bounds."""
    resolved_days = DEFAULT_SYNC_WINDOW_DAYS if days is None else int(days)
    if resolved_days < 1 or resolved_days > MAX_SYNC_WINDOW_DAYS:
        raise ValidationAppError(
            f"days must be between 1 and {MAX_SYNC_WINDOW_DAYS}.",
            code="INVALID_SYNC_WINDOW",
            details={"days": days},
        )
    end = now or utcnow()
    return end - timedelta(days=resolved_days), end, resolved_days


# --------------------------------------------------------------------------- #
# Payload -> row values
# --------------------------------------------------------------------------- #
def _payout_values(
    payload: Mapping[str, Any],
    marketplace_id: str,
    now: datetime,
    default_currency: str = "GBP",
) -> dict[str, Any] | None:
    payout_id = _text(payload.get("payoutId"))
    if not payout_id:
        return None
    amount = payload.get("amount")
    instrument_raw = payload.get("payoutInstrument")
    instrument: Mapping[str, Any] = instrument_raw if isinstance(instrument_raw, Mapping) else {}
    raw_count = payload.get("transactionCount")
    try:
        transaction_count = int(raw_count) if raw_count is not None else None
    except (TypeError, ValueError):
        transaction_count = None
    return {
        "payout_id": payout_id,
        "marketplace_id": marketplace_id,
        "payout_status": (_text(payload.get("payoutStatus")) or "INITIATED").upper(),
        "payout_date": parse_ebay_datetime(payload.get("payoutDate")),
        "amount_cents": parse_amount_cents(amount) or 0,
        "currency": amount_currency(amount, default_currency),
        "bank_reference": _text(payload.get("bankReference"), 128),
        "instrument_type": _text(
            payload.get("instrumentType") or instrument.get("instrumentType"), 32
        ),
        "instrument_last4": _text(
            payload.get("instrumentLast4") or instrument.get("instrumentLast4"), 8
        ),
        "transaction_count": transaction_count,
        "raw": dict(payload),
        "synced_at": now,
    }


def _first_line_item_id(payload: Mapping[str, Any]) -> str | None:
    items = payload.get("orderLineItems")
    if isinstance(items, list):
        for item in items:
            if isinstance(item, Mapping):
                line_id = _text(item.get("lineItemId"))
                if line_id:
                    return line_id
    return _text(payload.get("lineItemId")) or _text(payload.get("orderLineItemId"))


def _reference_id(payload: Mapping[str, Any], reference_type: str) -> str | None:
    """The first ``references[].referenceId`` whose ``referenceType`` matches (eBay's link)."""
    wanted = reference_type.strip().upper()
    references = payload.get("references")
    if not isinstance(references, list):
        return None
    for reference in references:
        if not isinstance(reference, Mapping):
            continue
        kind = (_text(reference.get("referenceType")) or "").upper()
        if kind != wanted:
            continue
        reference_id = _text(reference.get("referenceId"), 64)
        if reference_id:
            return reference_id
    return None


def _transaction_values(
    payload: Mapping[str, Any],
    marketplace_id: str,
    now: datetime,
    default_currency: str = "GBP",
) -> dict[str, Any] | None:
    transaction_id = _text(payload.get("transactionId"))
    if not transaction_id:
        return None
    amount = payload.get("amount")
    booking = _text(payload.get("bookingEntry"))
    # Promoted Listings NON_SALE_CHARGE rows carry no top-level orderId: the order is a
    # ``references[]`` entry with ``referenceType: "ORDER_ID"``.
    order_id = _text(payload.get("orderId"), 64) or _reference_id(payload, "ORDER_ID")
    return {
        "transaction_id": transaction_id,
        "payout_id": _text(payload.get("payoutId"), 64),
        "marketplace_id": marketplace_id,
        "transaction_type": (_text(payload.get("transactionType")) or "OTHER").upper()[:32],
        "transaction_status": _text(payload.get("transactionStatus"), 32),
        "booking_entry": booking.upper() if booking else None,
        "transaction_date": parse_ebay_datetime(payload.get("transactionDate")),
        "amount_cents": signed_amount_cents(amount, booking),
        "currency": amount_currency(amount, default_currency),
        "total_fee_amount_cents": parse_amount_cents(payload.get("totalFeeAmount")),
        "total_fee_basis_amount_cents": parse_amount_cents(payload.get("totalFeeBasisAmount")),
        "ebay_collected_tax_cents": parse_amount_cents(payload.get("ebayCollectedTax")),
        "order_id": order_id,
        "order_line_item_id": _first_line_item_id(payload),
        "sales_record_reference": _text(payload.get("salesRecordReference"), 64),
        "transaction_memo": _text(payload.get("transactionMemo"), 255),
        "raw": dict(payload),
        "synced_at": now,
    }


def _fee_rows_from_list(
    fees_raw: Any,
    parent_line_item_id: str | None,
    default_currency: str,
) -> list[dict[str, Any]]:
    """Parse one eBay fee list (``marketplaceFees`` / legacy ``fees``) into fee-row dicts."""
    if not isinstance(fees_raw, list):
        return []
    rows: list[dict[str, Any]] = []
    for fee in fees_raw:
        if not isinstance(fee, Mapping):
            continue
        amount = fee.get("amount")
        booking = _text(fee.get("bookingEntry"))
        rows.append(
            {
                "fee_type": (_text(fee.get("feeType")) or "OTHER_FEE").upper()[:48],
                "amount_cents": parse_amount_cents(amount) or 0,
                "currency": amount_currency(amount, default_currency),
                "booking_entry": booking.upper() if booking else None,
                "line_item_id": _text(fee.get("lineItemId")) or parent_line_item_id,
                "fee_memo": _text(fee.get("feeMemo"), 255),
            }
        )
    return rows


def _order_line_item_fees(
    payload: Mapping[str, Any], default_currency: str
) -> list[dict[str, Any]]:
    """Fee lines from ``orderLineItems[].marketplaceFees[]`` — where eBay UK really puts them."""
    items = payload.get("orderLineItems")
    if not isinstance(items, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, Mapping):
            continue
        parent = _text(item.get("lineItemId")) or _text(item.get("orderLineItemId"))
        rows.extend(_fee_rows_from_list(item.get("marketplaceFees"), parent, default_currency))
    return rows


def _derived_fee_rows(payload: Mapping[str, Any], default_currency: str) -> list[dict[str, Any]]:
    """Fee rows for payloads that carry no fee list, so the money still reconciles.

    * A ``NON_SALE_CHARGE`` with a top-level ``feeType`` (Promoted Listings ``AD_FEE``,
      insertion, subscription, …) *is* its fee in **either** direction: the movement amount
      becomes one fee line and the payload's ``bookingEntry`` is kept, so a ``CREDIT`` is an
      ad-fee refund (signed negative in the breakdown, 0 in ``other_charges``) rather than a
      standalone other charge.
    * Any other transaction with a ``totalFeeAmount`` gets one ``TOTAL_FEES`` line (bucketed
      as a selling fee). Its direction is left for the parent: a ``REFUND``'s aggregate is a
      fee credit (:func:`_fee_values` marks it ``CREDIT``), while a ``SALE``'s is a charge —
      the parent's ``CREDIT`` booking entry must never leak into the fee's sign.
    """
    transaction_type = (_text(payload.get("transactionType")) or "").upper()
    booking = (_text(payload.get("bookingEntry")) or "").upper()
    fee_type = (_text(payload.get("feeType")) or "").upper()
    amount = payload.get("amount")
    line_item_id = _first_line_item_id(payload)
    if transaction_type == "NON_SALE_CHARGE" and fee_type and booking in {"DEBIT", "CREDIT"}:
        cents = abs(parse_amount_cents(amount) or 0)
        if cents == 0:
            return []
        return [
            {
                "fee_type": fee_type[:48],
                "amount_cents": cents,
                "currency": amount_currency(amount, default_currency),
                "booking_entry": booking,
                "line_item_id": line_item_id,
                "fee_memo": _text(payload.get("transactionMemo"), 255),
            }
        ]
    total_fee_cents = parse_amount_cents(payload.get("totalFeeAmount"))
    if total_fee_cents is None or total_fee_cents == 0:
        return []
    return [
        {
            "fee_type": finance_breakdown.AGGREGATE_FEE_TYPE,
            "amount_cents": abs(total_fee_cents),
            "currency": amount_currency(amount, default_currency),
            "booking_entry": None,
            "line_item_id": line_item_id,
            "fee_memo": _text(payload.get("transactionMemo"), 255),
        }
    ]


def _fee_values(
    payload: Mapping[str, Any],
    parent_line_item_id: str | None,
    default_currency: str,
) -> list[dict[str, Any]]:
    """Every fee line of one transaction, from the first source the payload actually has.

    A ``REFUND``'s fee lines are fee **credits**: eBay sends the positive magnitudes in
    ``marketplaceFees[]`` (or an aggregate ``totalFeeAmount``) while the refund movement is a
    debit, so any line without a ``bookingEntry`` is marked ``CREDIT`` here. Both the sync path
    and the local re-parse call this helper, so stored ``raw`` payloads pick up the same rule.
    """
    rows = _order_line_item_fees(payload, default_currency)
    if not rows:
        rows = _fee_rows_from_list(
            payload.get("marketplaceFees"), parent_line_item_id, default_currency
        )
    if not rows:
        rows = _fee_rows_from_list(payload.get("fees"), parent_line_item_id, default_currency)
    if not rows:
        rows = _derived_fee_rows(payload, default_currency)
    if (_text(payload.get("transactionType")) or "").upper() == "REFUND":
        for row in rows:
            if not row.get("booking_entry"):
                row["booking_entry"] = "CREDIT"
    return rows


# --------------------------------------------------------------------------- #
# Sync
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class SyncEstimate:
    """What ``POST /finances/sync/estimate`` answers — priced with 0 eBay calls."""

    marketplace_id: str
    window_start: datetime
    window_end: datetime
    window_days: int
    estimated_calls: int
    local_payouts: int
    local_transactions: int
    last_synced_at: datetime | None
    status: str | None
    funds_summary_fetched_at: datetime | None
    finances_scope: bool | None


@dataclass(slots=True)
class SyncResult:
    """What one ``run_sync`` did — and how many calls it honestly spent."""

    marketplace_id: str
    window_start: datetime
    window_end: datetime
    status: str
    skipped: bool = False
    run_id: int | None = None
    payouts_fetched: int = 0
    payouts_upserted: int = 0
    transactions_fetched: int = 0
    transactions_upserted: int = 0
    fees_recorded: int = 0
    reconciled_payouts: int = 0
    unreconciled_payouts: int = 0
    unmatched_transactions: int = 0
    ebay_calls: int = 0
    funds_summary_fetched: bool = False
    errors: list[str] = field(default_factory=list)
    started_at: datetime | None = None
    finished_at: datetime | None = None


def _latest_run(db: Session, *, completed_only: bool = False) -> EbayFinanceSyncRun | None:
    statement = select(EbayFinanceSyncRun)
    if completed_only:
        statement = statement.where(EbayFinanceSyncRun.status.in_(COMPLETED_STATUSES))
    statement = statement.order_by(
        EbayFinanceSyncRun.started_at.desc(), EbayFinanceSyncRun.id.desc()
    ).limit(1)
    return db.scalars(statement).first()


def estimate_sync(
    db: Session,
    *,
    days: int | None = None,
    settings: Settings | None = None,
    client: EbayClient | None = None,
    now: datetime | None = None,
) -> SyncEstimate:
    """Price a sync before spending it — **0 eBay calls** (local rows only)."""
    resolved = settings or get_settings()
    window_start, window_end, resolved_days = resolve_window(days, now=now)
    last = _latest_run(db)
    last_completed = (
        last
        if last is not None and last.status in COMPLETED_STATUSES
        else _latest_run(db, completed_only=True)
    )
    local_payouts = db.scalar(select(func.count()).select_from(EbayPayout)) or 0
    local_transactions = db.scalar(select(func.count()).select_from(EbayFinanceTransaction)) or 0
    return SyncEstimate(
        marketplace_id=(resolved.ebay_marketplace_id or "").strip().upper(),
        window_start=window_start,
        window_end=window_end,
        window_days=resolved_days,
        estimated_calls=MIN_SYNC_CALLS,
        local_payouts=int(local_payouts),
        local_transactions=int(local_transactions),
        last_synced_at=last_completed.finished_at if last_completed is not None else None,
        status=last.status if last is not None else None,
        funds_summary_fetched_at=last.funds_summary_fetched_at if last is not None else None,
        finances_scope=client.auth.has_finances_scope if client is not None else None,
    )


def _upsert_payouts(
    db: Session,
    payloads: Sequence[Mapping[str, Any]],
    marketplace_id: str,
    default_currency: str,
    now: datetime,
) -> tuple[int, dict[str, EbayPayout]]:
    parsed: dict[str, dict[str, Any]] = {}
    for payload in payloads:
        values = _payout_values(payload, marketplace_id, now, default_currency)
        if values is not None:
            parsed[values["payout_id"]] = values
    if not parsed:
        return 0, {}
    existing = {
        row.payout_id: row
        for row in db.scalars(select(EbayPayout).where(EbayPayout.payout_id.in_(list(parsed))))
    }
    written: dict[str, EbayPayout] = {}
    for payout_id, values in parsed.items():
        row = existing.get(payout_id)
        if row is None:
            row = EbayPayout(**values)
            db.add(row)
        else:
            for key, value in values.items():
                setattr(row, key, value)
        written[payout_id] = row
    db.flush()
    return len(written), written


def _tx_natural_key(
    transaction_id: str | None,
    transaction_type: str | None,
    booking_entry: str | None,
) -> tuple[str, str, str]:
    """Natural key of one money movement: ``(transactionId, transactionType, bookingEntry)``.

    eBay UK is **not** unique on ``transactionId``: a shipping-label purchase emits a
    ``SHIPPING_LABEL`` ``DEBIT`` row and a same-amount ``TRANSFER`` ``CREDIT``
    (``TRANSFER_FROM``) row sharing one id, so keying on the id alone overwrote the credit and
    left the payout short by the label cost. ``booking_entry`` is nullable; the ``or ""``
    matches the unique index's ``COALESCE(booking_entry, '')`` (SQLite treats NULLs as distinct
    in a unique index, so an empty string is what makes a NULL entry collide with itself).
    """
    return (
        (transaction_id or "").strip(),
        (transaction_type or "").strip().upper(),
        (booking_entry or "").strip().upper(),
    )


def _upsert_transactions(
    db: Session,
    payloads: Sequence[Mapping[str, Any]],
    marketplace_id: str,
    default_currency: str,
    now: datetime,
) -> tuple[int, int]:
    parsed: dict[tuple[str, str, str], tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for payload in payloads:
        values = _transaction_values(payload, marketplace_id, now, default_currency)
        if values is None:
            continue
        natural_key = _tx_natural_key(
            values["transaction_id"], values["transaction_type"], values["booking_entry"]
        )
        parsed[natural_key] = (
            values,
            _fee_values(payload, values["order_line_item_id"], values["currency"]),
        )
    if not parsed:
        return 0, 0
    # Load every row sharing a transaction_id in the batch: the id alone is not unique, so a
    # SHIPPING_LABEL/DEBIT and its TRANSFER/CREDIT partner must both be found (and kept apart).
    existing = {
        _tx_natural_key(row.transaction_id, row.transaction_type, row.booking_entry): row
        for row in db.scalars(
            select(EbayFinanceTransaction)
            .options(selectinload(EbayFinanceTransaction.fees))
            .where(
                EbayFinanceTransaction.transaction_id.in_(
                    sorted({natural_key[0] for natural_key in parsed})
                )
            )
        )
    }
    fees_written = 0
    for natural_key, (values, fee_rows) in parsed.items():
        row = existing.get(natural_key)
        if row is None:
            row = EbayFinanceTransaction(**values)
            db.add(row)
        else:
            for key, value in values.items():
                setattr(row, key, value)
        # Replace the fee lines wholesale: delete-orphan removes the old ones on flush.
        row.fees.clear()
        for fee_values in fee_rows:
            row.fees.append(EbayTransactionFee(**fee_values))
        fees_written += len(fee_rows)
    db.flush()
    return len(parsed), fees_written


def _reparse_payout_transactions(
    db: Session,
    payout_id: str,
    marketplace_id: str,
    default_currency: str,
    now: datetime,
) -> int:
    """Re-parse a payout's stored raw payloads in place — **0 eBay calls**.

    Used by ``payout_detail(refresh=True)`` so a parsing fix (``orderLineItems[].marketplaceFees``,
    ``references`` order links, derived fee rows) lands on already-synced rows without a sync.
    The raw eBay payload is kept verbatim on every transaction, so :func:`_upsert_transactions`
    can rewrite the parsed columns and fee lines from it. Returns the rows touched.
    """
    rows = db.scalars(
        select(EbayFinanceTransaction)
        .options(selectinload(EbayFinanceTransaction.fees))
        .where(EbayFinanceTransaction.payout_id == payout_id)
    )
    payloads = [dict(row.raw) for row in rows if isinstance(row.raw, Mapping) and row.raw]
    if not payloads:
        return 0
    upserted, _fees = _upsert_transactions(db, payloads, marketplace_id, default_currency, now)
    return upserted


def _reconcile(db: Session, payouts: Mapping[str, EbayPayout]) -> tuple[int, int]:
    """Count payouts whose transactions sum exactly to the banked amount: ``(ok, not_ok)``."""
    if not payouts:
        return 0, 0
    totals = {
        payout_id: int(total or 0)
        for payout_id, total in db.execute(
            select(
                EbayFinanceTransaction.payout_id,
                func.coalesce(func.sum(EbayFinanceTransaction.amount_cents), 0),
            )
            .where(EbayFinanceTransaction.payout_id.in_(list(payouts)))
            .group_by(EbayFinanceTransaction.payout_id)
        )
    }
    reconciled = 0
    unreconciled = 0
    for payout_id, payout in payouts.items():
        if totals.get(payout_id, 0) == int(payout.amount_cents or 0):
            reconciled += 1
        else:
            unreconciled += 1
    return reconciled, unreconciled


def _unmatched_transaction_count(db: Session) -> int:
    """Transactions that reference no payout we hold (yet) — informational, not an error."""
    payout_ids = select(EbayPayout.payout_id)
    count = db.scalar(
        select(func.count())
        .select_from(EbayFinanceTransaction)
        .where(
            (EbayFinanceTransaction.payout_id.is_(None))
            | (EbayFinanceTransaction.payout_id.not_in(payout_ids))
        )
    )
    return int(count or 0)


def run_sync(
    db: Session,
    client: EbayClient,
    *,
    settings: Settings | None = None,
    days: int | None = None,
    force: bool = False,
    now: datetime | None = None,
) -> SyncResult:
    """Fetch payouts, transactions and the funds summary into the mirror (3+ calls).

    The caller commits: a failure raised here leaves the session untouched apart from the
    audit row, exactly like :func:`app.services.inventory_sync.sync_inventory`.
    """
    finances.scope_guard(client)
    resolved = settings or get_settings()
    marketplace_id = finances.supported_marketplace(resolved)
    default_currency = (
        resolved.ebay_marketplace_currency or resolved.ebay_default_currency or "GBP"
    ).upper()
    window_start, window_end, _days = resolve_window(days, now=now)
    started = now or utcnow()

    if not force:
        last = _latest_run(db)
        if (
            last is not None
            and last.status in COMPLETED_STATUSES
            and last.finished_at is not None
            and (started - last.finished_at).total_seconds() < MIN_SYNC_INTERVAL_SECONDS
        ):
            return SyncResult(
                marketplace_id=last.marketplace_id,
                window_start=last.window_start or window_start,
                window_end=last.window_end or window_end,
                status=last.status,
                skipped=True,
                run_id=last.id,
                payouts_fetched=last.payouts_fetched,
                payouts_upserted=last.payouts_upserted,
                transactions_fetched=last.transactions_fetched,
                transactions_upserted=last.transactions_upserted,
                fees_recorded=last.fees_recorded,
                reconciled_payouts=last.reconciled_payouts,
                unreconciled_payouts=last.unreconciled_payouts,
                unmatched_transactions=last.unmatched_transactions,
                ebay_calls=0,
                funds_summary_fetched=last.funds_summary is not None,
                errors=list(last.errors or []),
                started_at=last.started_at,
                finished_at=last.finished_at,
            )

    run = EbayFinanceSyncRun(
        marketplace_id=marketplace_id,
        status=SYNC_STATUS_RUNNING,
        window_start=window_start,
        window_end=window_end,
        started_at=started,
    )
    db.add(run)
    db.flush()
    calls_before = client.tracker.api_calls
    errors: list[str] = []

    try:
        page_size = max(
            1,
            min(
                int(resolved.ebay_sync_page_size or finances.DEFAULT_PAGE_SIZE),
                finances.MAX_PAGE_SIZE,
            ),
        )
        max_pages = max(1, int(resolved.ebay_sync_max_pages or 20))
        payout_page = finances.list_payouts(
            client,
            window_start=window_start,
            window_end=window_end,
            page_size=page_size,
            max_pages=max_pages,
        )
        transaction_page = finances.list_transactions(
            client,
            window_start=window_start,
            window_end=window_end,
            page_size=page_size,
            max_pages=max_pages,
        )
        funds: dict[str, Any] | None = None
        try:
            funds = finances.seller_funds_summary(client)
        except EbayApiError as exc:
            # The funds summary is a nice-to-have: payouts and fees still sync without it.
            errors.append(f"Seller funds summary unavailable: {exc.message}")

        payouts_written, payout_rows = _upsert_payouts(
            db, payout_page.items, marketplace_id, default_currency, started
        )
        transactions_written, fees_written = _upsert_transactions(
            db, transaction_page.items, marketplace_id, default_currency, started
        )
        reconciled, unreconciled = _reconcile(db, payout_rows)
        unmatched = _unmatched_transaction_count(db)
        finished = utcnow()

        run.status = SYNC_STATUS_WITH_ERRORS if errors else SYNC_STATUS_COMPLETED
        run.payouts_fetched = len(payout_page.items)
        run.payouts_upserted = payouts_written
        run.transactions_fetched = len(transaction_page.items)
        run.transactions_upserted = transactions_written
        run.fees_recorded = fees_written
        run.reconciled_payouts = reconciled
        run.unreconciled_payouts = unreconciled
        run.unmatched_transactions = unmatched
        if funds is not None:
            run.funds_summary = funds
            run.funds_summary_fetched_at = finished
        run.ebay_calls = client.tracker.api_calls - calls_before
        run.errors = errors or None
        run.finished_at = finished
        db.flush()

        result = SyncResult(
            marketplace_id=marketplace_id,
            window_start=window_start,
            window_end=window_end,
            status=run.status,
            run_id=int(run.id),
            payouts_fetched=run.payouts_fetched,
            payouts_upserted=run.payouts_upserted,
            transactions_fetched=run.transactions_fetched,
            transactions_upserted=run.transactions_upserted,
            fees_recorded=run.fees_recorded,
            reconciled_payouts=reconciled,
            unreconciled_payouts=unreconciled,
            unmatched_transactions=unmatched,
            ebay_calls=run.ebay_calls,
            funds_summary_fetched=funds is not None,
            errors=list(errors),
            started_at=started,
            finished_at=finished,
        )
    except Exception:
        run.status = SYNC_STATUS_FAILED
        run.finished_at = utcnow()
        run.ebay_calls = client.tracker.api_calls - calls_before
        run.errors = errors or ["The finances sync failed."]
        db.flush()
        raise

    logger.info(
        "Finances sync (%s): %d payout(s), %d transaction(s), %d fee line(s), %d call(s)%s",
        marketplace_id,
        result.payouts_fetched,
        result.transactions_fetched,
        result.fees_recorded,
        result.ebay_calls,
        " with errors" if errors else "",
    )
    return result


# --------------------------------------------------------------------------- #
# Read side — all 0 eBay calls
# --------------------------------------------------------------------------- #
def _amount_node(node: Any) -> tuple[int, str] | None:
    """Tolerant funds-amount parser: ``{value,currency}``, ``{amount:{...}}`` or a list."""
    if isinstance(node, list):
        for item in node:
            found = _amount_node(item)
            if found is not None:
                return found
        return None
    if not isinstance(node, Mapping):
        return None
    nested = node.get("amount")
    inner: Mapping[str, Any] = nested if isinstance(nested, Mapping) else node
    cents = parse_amount_cents(inner)
    if cents is None:
        return None
    currency = str(inner.get("currency") or node.get("currency") or "").strip().upper()
    return cents, currency


@dataclass(frozen=True, slots=True)
class FundsSummary:
    """Available / Processing / On Hold, parsed from the cached payload (0 calls)."""

    available_cents: int | None = None
    processing_cents: int | None = None
    on_hold_cents: int | None = None
    currency: str | None = None
    fetched_at: datetime | None = None
    raw_present: bool = False


def parse_funds_summary(raw: Any, *, fetched_at: datetime | None) -> FundsSummary:
    stored = raw if isinstance(raw, Mapping) else {}
    available = _amount_node(stored.get("availableFunds"))
    processing = _amount_node(stored.get("processingFunds"))
    on_hold = _amount_node(stored.get("onHoldFunds"))
    currency = next(
        (item[1] for item in (available, processing, on_hold) if item and item[1]), ""
    )
    return FundsSummary(
        available_cents=available[0] if available is not None else None,
        processing_cents=processing[0] if processing is not None else None,
        on_hold_cents=on_hold[0] if on_hold is not None else None,
        currency=currency or None,
        fetched_at=fetched_at,
        raw_present=bool(stored),
    )


def funds_summary(db: Session) -> FundsSummary:
    """The funds summary cached on the latest sync run — strictly 0 eBay calls."""
    last = _latest_run(db)
    if last is None:
        return parse_funds_summary({}, fetched_at=None)
    return parse_funds_summary(last.funds_summary, fetched_at=last.funds_summary_fetched_at)


def cogs_by_order(db: Session, order_ids: Iterable[str]) -> dict[str, int | None]:
    """``order_id -> cost_cents`` from the dispatch units' products, ``None`` when unknown.

    One query for every order in the payout; an order that is not on the pick list, or whose
    product has no ``cost_cents``, maps to ``None`` so the profit refuses to guess. Only
    ``EBAY`` dispatch rows count (migration 0020): a Vinted order id can never collide with an
    eBay one, but the channel scope keeps the join honest either way.
    """
    wanted = {str(order).strip() for order in order_ids if str(order or "").strip()}
    if not wanted:
        return {}
    rows = db.execute(
        select(DispatchUnit.ebay_order_id, DispatchUnit.quantity, Product.cost_cents)
        .join(Product, Product.id == DispatchUnit.product_id)
        .where(
            DispatchUnit.channel == "EBAY",
            DispatchUnit.ebay_order_id.in_(wanted),
        )
    ).all()
    totals: dict[str, int | None] = {}
    for order_id, quantity, cost_cents in rows:
        current = totals.get(order_id, 0)
        if current is None or cost_cents is None:
            totals[order_id] = None
            continue
        totals[order_id] = int(current) + int(cost_cents) * int(quantity or 0)
    return totals


@dataclass(frozen=True, slots=True)
class PayoutRowView:
    """A payout row plus its computed breakdown."""

    payout: EbayPayout
    breakdown: finance_breakdown.PayoutBreakdown


@dataclass(frozen=True, slots=True)
class PayoutPage:
    items: list[PayoutRowView]
    total: int
    limit: int
    offset: int


def _transactions_by_payout(
    db: Session, payout_ids: Sequence[str]
) -> dict[str, list[EbayFinanceTransaction]]:
    grouped: dict[str, list[EbayFinanceTransaction]] = defaultdict(list)
    if not payout_ids:
        return grouped
    rows = db.scalars(
        select(EbayFinanceTransaction)
        .options(selectinload(EbayFinanceTransaction.fees))
        .where(EbayFinanceTransaction.payout_id.in_(list(payout_ids)))
        .order_by(
            EbayFinanceTransaction.transaction_date.asc(), EbayFinanceTransaction.id.asc()
        )
    )
    for row in rows:
        if row.payout_id:
            grouped[row.payout_id].append(row)
    return grouped


def _views(
    db: Session, payouts: Sequence[EbayPayout], vat: Mapping[str, Any]
) -> list[PayoutRowView]:
    grouped = _transactions_by_payout(db, [payout.payout_id for payout in payouts])
    order_ids = {
        tx.order_id
        for rows in grouped.values()
        for tx in rows
        if tx.transaction_type == "SALE" and tx.amount_cents > 0 and tx.order_id
    }
    cogs = cogs_by_order(db, order_ids)
    return [
        PayoutRowView(
            payout=payout,
            breakdown=finance_breakdown.build_breakdown(
                payout, grouped.get(payout.payout_id, []), vat=vat, cogs_by_order=cogs
            ),
        )
        for payout in payouts
    ]


@dataclass(frozen=True, slots=True)
class Summary:
    """What ``GET /finances/summary`` answers — portfolio totals over the window, 0 calls."""

    marketplace_id: str
    window_start: datetime
    window_end: datetime
    window_days: int
    currency: str
    payouts_count: int
    payout_total_cents: int
    gross_sales_cents: int
    refunds_cents: int
    shipping_labels_cents: int
    other_charges_cents: int
    selling_fees_cents: int
    ad_fees_cents: int
    other_fees_cents: int
    total_fees_cents: int
    ebay_collected_tax_cents: int
    reconciled_payouts: int
    unreconciled_payouts: int
    matched_cogs_cents: int
    missing_cogs_orders: int
    profit_cogs_complete: bool
    vat_scheme: str
    seller_output_vat_cents: int
    fee_input_vat_cents: int
    net_payout_after_shipping_cents: int
    realized_net_profit_cents: int | None
    mixed_currencies: tuple[str, ...]
    funds: FundsSummary
    last_synced_at: datetime | None
    warnings: tuple[str, ...]


def _window_payouts(db: Session, start: datetime, end: datetime) -> list[EbayPayout]:
    return list(
        db.scalars(
            select(EbayPayout)
            .where(
                EbayPayout.payout_date.is_not(None),
                EbayPayout.payout_date >= start,
                EbayPayout.payout_date <= end,
            )
            .order_by(EbayPayout.payout_date.desc(), EbayPayout.id.desc())
        )
    )


def list_payouts(
    db: Session,
    *,
    days: int | None = None,
    limit: int = 50,
    offset: int = 0,
    now: datetime | None = None,
) -> PayoutPage:
    """Payouts in the window with their breakdown — 0 eBay calls."""
    bounded_limit = max(1, min(int(limit), 200))
    bounded_offset = max(0, int(offset))
    window_start, window_end, _ = resolve_window(days, now=now)
    payouts = _window_payouts(db, window_start, window_end)
    page = payouts[bounded_offset : bounded_offset + bounded_limit]
    return PayoutPage(
        items=_views(db, page, vat_settings(db)),
        total=len(payouts),
        limit=bounded_limit,
        offset=bounded_offset,
    )


def summary(
    db: Session,
    *,
    days: int | None = None,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> Summary:
    """Portfolio totals for the window (gross, fees, net, VAT, COGS, funds) — 0 calls."""
    resolved = settings or get_settings()
    window_start, window_end, resolved_days = resolve_window(days, now=now)
    currency = (
        resolved.ebay_marketplace_currency or resolved.ebay_default_currency or "GBP"
    ).upper()
    vat = vat_settings(db)
    views = _views(db, _window_payouts(db, window_start, window_end), vat)

    payouts_count = 0
    payout_total = gross = refunds = labels = other = 0
    selling = ad = other_fees = total_fees = collected_tax = 0
    reconciled = unreconciled = 0
    matched_cogs = output_vat = fee_vat = net_after_shipping = 0
    missing_cogs: set[str] = set()
    profit_complete = True
    mixed: set[str] = set()
    for view in views:
        b = view.breakdown
        if b.currency != currency:
            mixed.add(b.currency)
            continue
        payouts_count += 1
        payout_total += b.payout_amount_cents
        gross += b.gross_sales_cents
        refunds += b.refunds_cents
        labels += b.shipping_labels_cents
        other += b.other_charges_cents
        selling += b.selling_fees_cents
        ad += b.ad_fees_cents
        other_fees += b.other_fees_cents
        total_fees += b.total_fees_cents
        collected_tax += b.ebay_collected_tax_cents
        reconciled += 1 if b.reconciled else 0
        unreconciled += 0 if b.reconciled else 1
        matched_cogs += b.matched_cogs_cents
        missing_cogs.update(b.missing_cogs_orders)
        if not b.profit_cogs_complete:
            profit_complete = False
        output_vat += b.seller_output_vat_cents
        fee_vat += b.fee_input_vat_cents
        net_after_shipping += b.net_payout_after_shipping_cents

    warnings: list[str] = []
    if mixed:
        warnings.append(
            f"Payouts in {', '.join(sorted(mixed))} were left out; totals are in {currency}."
        )
    if unreconciled:
        warnings.append(f"{unreconciled} payout(s) do not reconcile against their transactions.")
    if missing_cogs:
        warnings.append(
            f"COGS missing for {len(missing_cogs)} order(s); realized profit stays unset until "
            "each order has a cost."
        )
    last = _latest_run(db, completed_only=True)
    return Summary(
        marketplace_id=(resolved.ebay_marketplace_id or "").strip().upper(),
        window_start=window_start,
        window_end=window_end,
        window_days=resolved_days,
        currency=currency,
        payouts_count=payouts_count,
        payout_total_cents=payout_total,
        gross_sales_cents=gross,
        refunds_cents=refunds,
        shipping_labels_cents=labels,
        other_charges_cents=other,
        selling_fees_cents=selling,
        ad_fees_cents=ad,
        other_fees_cents=other_fees,
        total_fees_cents=total_fees,
        ebay_collected_tax_cents=collected_tax,
        reconciled_payouts=reconciled,
        unreconciled_payouts=unreconciled,
        matched_cogs_cents=matched_cogs,
        missing_cogs_orders=len(missing_cogs),
        profit_cogs_complete=profit_complete,
        vat_scheme=finance_breakdown.vat_scheme(vat),
        seller_output_vat_cents=output_vat,
        fee_input_vat_cents=fee_vat,
        net_payout_after_shipping_cents=net_after_shipping,
        realized_net_profit_cents=(
            None if not profit_complete else net_after_shipping - output_vat - matched_cogs
        ),
        mixed_currencies=tuple(sorted(mixed)),
        funds=funds_summary(db),
        last_synced_at=last.finished_at if last is not None else None,
        warnings=tuple(warnings),
    )


@dataclass(frozen=True, slots=True)
class PayoutDetail:
    """One payout, its breakdown and its transactions (with fees)."""

    view: PayoutRowView
    transactions: tuple[EbayFinanceTransaction, ...]
    ebay_calls: int = 0
    refreshed: bool = False


def payout_detail(
    db: Session,
    payout_id: str,
    *,
    refresh: bool = False,
    client: EbayClient | None = None,
    settings: Settings | None = None,
) -> PayoutDetail:
    """One payout's breakdown. 0 calls normally; ``refresh=True`` spends exactly 1.

    ``refresh=True`` spends that single call on ``getPayout`` (bank metadata) and then
    re-parses the payout's already-stored raw transaction payloads locally, so existing
    ``ebay_finance_transactions`` rows pick up the current fee/``references`` parsing in place.
    """
    token = str(payout_id or "").strip()
    payout = db.scalars(select(EbayPayout).where(EbayPayout.payout_id == token)).first()
    if payout is None:
        raise NotFoundError(
            f"No synced eBay payout {token!r}. Run a finances sync first.",
            details={"payout_id": token},
        )

    calls_before = client.tracker.api_calls if client is not None else 0
    refreshed = False
    if refresh:
        if client is None:
            raise ValidationAppError(
                "Refreshing a payout needs an eBay client.", code="EBAY_CLIENT_REQUIRED"
            )
        finances.scope_guard(client)
        payload = finances.get_payout(client, token)
        now = utcnow()
        values = _payout_values(
            payload,
            payout.marketplace_id,
            now,
            payout.currency or (settings or get_settings()).ebay_default_currency or "GBP",
        )
        if values is not None:
            for key, value in values.items():
                setattr(payout, key, value)
            db.flush()
            # 0 extra calls: rewrite the parsed columns + fee lines from the stored raw payloads.
            _reparse_payout_transactions(
                db,
                payout.payout_id,
                payout.marketplace_id,
                payout.currency or "GBP",
                now,
            )
            refreshed = True

    transactions = tuple(
        db.scalars(
            select(EbayFinanceTransaction)
            .options(selectinload(EbayFinanceTransaction.fees))
            .where(EbayFinanceTransaction.payout_id == payout.payout_id)
            .order_by(
                EbayFinanceTransaction.transaction_date.asc(), EbayFinanceTransaction.id.asc()
            )
        )
    )
    order_ids = {
        tx.order_id
        for tx in transactions
        if tx.transaction_type == "SALE" and tx.amount_cents > 0 and tx.order_id
    }
    breakdown = finance_breakdown.build_breakdown(
        payout,
        transactions,
        vat=vat_settings(db),
        cogs_by_order=cogs_by_order(db, order_ids),
    )
    calls = (client.tracker.api_calls - calls_before) if client is not None and refresh else 0
    return PayoutDetail(
        view=PayoutRowView(payout=payout, breakdown=breakdown),
        transactions=transactions,
        ebay_calls=calls,
        refreshed=refreshed,
    )


def _iso(moment: datetime | None) -> str:
    return moment.isoformat(sep=" ") if moment is not None else ""


def _cents_text(cents: int) -> str:
    """``12498`` → ``"124.98"`` — the plain decimal an accountant's spreadsheet expects."""
    return f"{Decimal(cents) / Decimal(100):.2f}"


def export_csv(db: Session, payout_id: str) -> str:
    """One payout's transactions as CSV for an accountant — 0 eBay calls.

    After the five-column-per-movement block, a blank line and a ``RECONCILIATION`` trailer
    spell out the proof: ``gross_sales + refunds − ebay_fees (selling + promoted listings +
    other) − shipping_labels − other_charges == transactions_total == payout_amount``.
    ``fee_total`` and every entry of ``fees`` are **signed**: a fee credit (a ``REFUND``'s
    fees, an ad-fee refund) is negative, matching the breakdown and the UI tooltip.
    """
    detail = payout_detail(db, payout_id)
    breakdown = detail.view.breakdown
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "payout_id",
            "payout_date",
            "currency",
            "transaction_id",
            "transaction_date",
            "transaction_type",
            "booking_entry",
            "amount",
            "amount_cents",
            "order_id",
            "order_line_item_id",
            "fee_total",
            "fee_total_cents",
            "fees",
            "reconciled_payout",
        ]
    )
    ordered = sorted(
        detail.transactions,
        key=lambda tx: (
            tx.transaction_date is None,
            tx.transaction_date or datetime.min,
            tx.id or 0,
        ),
    )
    for tx in ordered:
        # Signed per fee line: charges positive, fee credits negative (same rule as the UI).
        signed_fees = [
            (fee.fee_type, finance_breakdown.signed_fee_cents(fee, tx.transaction_type))
            for fee in tx.fees
        ]
        fee_total = sum(cents for _fee_type, cents in signed_fees)
        fee_text = ";".join(f"{fee_type}={cents}" for fee_type, cents in signed_fees)
        writer.writerow(
            [
                breakdown.payout_id,
                _iso(breakdown.payout_date),
                breakdown.currency,
                tx.transaction_id,
                _iso(tx.transaction_date),
                tx.transaction_type,
                tx.booking_entry or "",
                _cents_text(int(tx.amount_cents or 0)),
                int(tx.amount_cents or 0),
                tx.order_id or "",
                tx.order_line_item_id or "",
                _cents_text(fee_total),
                fee_total,
                fee_text,
                "yes" if breakdown.reconciled else "no",
            ]
        )
    writer.writerow([])
    reconciliation: list[tuple[str, int]] = [
        ("gross_sales", breakdown.gross_sales_cents),
        ("refunds", breakdown.refunds_cents),
        ("selling_fees", breakdown.selling_fees_cents),
        ("promoted_listings_fees", breakdown.ad_fees_cents),
        ("other_fees", breakdown.other_fees_cents),
        ("ebay_fees", -breakdown.total_fees_cents),
        ("shipping_labels", breakdown.shipping_labels_cents),
        ("other_charges", breakdown.other_charges_cents),
        ("transactions_total", breakdown.transaction_total_cents),
        ("payout_amount", breakdown.payout_amount_cents),
        ("difference", breakdown.difference_cents),
    ]
    for label, cents in reconciliation:
        writer.writerow(["RECONCILIATION", label, _cents_text(cents), cents])
    writer.writerow(["RECONCILIATION", "reconciled", "yes" if breakdown.reconciled else "no"])
    return buffer.getvalue()


__all__ = [
    "COMPLETED_STATUSES",
    "DEFAULT_SYNC_WINDOW_DAYS",
    "MAX_SYNC_WINDOW_DAYS",
    "MIN_SYNC_CALLS",
    "MIN_SYNC_INTERVAL_SECONDS",
    "SYNC_STATUS_COMPLETED",
    "SYNC_STATUS_FAILED",
    "SYNC_STATUS_RUNNING",
    "SYNC_STATUS_WITH_ERRORS",
    "VAT_SETTINGS_DESCRIPTION",
    "VAT_SETTINGS_KEY",
    "FundsSummary",
    "PayoutDetail",
    "PayoutPage",
    "PayoutRowView",
    "Summary",
    "SyncEstimate",
    "SyncResult",
    "amount_currency",
    "cogs_by_order",
    "default_vat_settings",
    "estimate_sync",
    "export_csv",
    "funds_summary",
    "list_payouts",
    "normalise_vat_settings",
    "parse_amount_cents",
    "parse_ebay_datetime",
    "parse_funds_summary",
    "payout_detail",
    "resolve_window",
    "run_sync",
    "signed_amount_cents",
    "summary",
    "vat_settings",
]
