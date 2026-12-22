"""Vinted Phase 2A — cash-basis payout reconciliation (0 Dotb calls, local ledger only).

Under **UK VAT Cash Accounting** an invoice's tax point is the day the money is withdrawn, not
the day the invoice was issued. Dotb's mirror carries no withdrawal record, so the only
zero-call source is an **owner-confirmed** withdrawal: a bank-statement CSV row, or the
one-click "Record withdrawal" dialog. This module is that ledger's whole brain:

* **Eligible orders** — ``CLEARED_AVAILABLE``, priced (``payout_cents`` present), not yet
  batched (``vinted_payout_id IS NULL``) and in the payout's currency, oldest-cleared first.
* **The match proposal** (three deterministic strategies, no guessing):
  ``EXACT`` when every eligible order sums to the target, ``FIFO`` when the oldest prefix of
  them does, and — when at most :data:`MAX_SUBSET_ORDERS` orders are eligible — a bounded
  exact ``SUBSET_SUM`` so one delayed order does not break automatic matching. Anything else
  is ``UNMATCHED`` with an empty selection and the full difference showing.
* **The arithmetic** — ``difference_cents = amount_cents − (allocated_orders_cents +
  adjustments_cents)``; a payout is *reconciled* exactly when that is zero. A manual
  withdrawal is refused (409) while it does not add up; a CSV import records the row with the
  difference visible rather than silently dropping money.
* **The tax point** — recording a payout stamps each batched order's ``withdrawn_at`` at
  00:00 UTC of the payout date (never overwritten), attaches the order to the payout, and
  gives its invoice ``tax_point_date = payout_date`` with ``tax_point_source = "PAYOUT"`` if
  the invoice has no tax point yet. A later re-match is refused: an order joins at most one
  withdrawal.
* **Idempotence** — every payout carries a deterministic ``row_hash`` (UNIQUE): a re-imported
  statement changes nothing, and a double-clicked manual withdrawal is a typed 409 naming the
  existing payout.

0 Dotb calls: nothing here touches the network.
"""

from __future__ import annotations

import csv
import hashlib
import io
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.exceptions import NotFoundError, ValidationAppError
from app.db.base import utcnow
from app.db.enums import VintedInvoiceDocType, VintedOrderLifecycle
from app.models.vinted import (
    VintedAccount,
    VintedInvoice,
    VintedOrder,
    VintedPayout,
    VintedPayoutAdjustment,
)
from app.services.vinted import bank_csv
from app.services.vinted.errors import (
    VintedPayoutDuplicateError,
    VintedPayoutOrderConflictError,
    VintedPayoutUnreconciledError,
)

#: The two ways a withdrawal reaches the ledger.
PAYOUT_SOURCE_CSV = "CSV"
PAYOUT_SOURCE_MANUAL = "MANUAL"
PAYOUT_SOURCES: tuple[str, ...] = (PAYOUT_SOURCE_CSV, PAYOUT_SOURCE_MANUAL)

#: The adjustment types the UI offers (plain text in the DB — unknown types become OTHER).
ADJUSTMENT_TYPES: tuple[str, ...] = (
    "PROMO_FEE",
    "BUMP",
    "WARDROBE_SPOTLIGHT",
    "BALANCE_SPEND",
    "OTHER",
)
ADJUSTMENT_TYPE_OTHER = "OTHER"

#: Where an invoice's ``tax_point_date`` came from.
TAX_POINT_SOURCE_PAYOUT = "PAYOUT"
TAX_POINT_SOURCE_REFUND = "REFUND"
TAX_POINT_SOURCE_ISSUED = "ISSUED"
TAX_POINT_SOURCES: tuple[str, ...] = (
    TAX_POINT_SOURCE_PAYOUT,
    TAX_POINT_SOURCE_REFUND,
    TAX_POINT_SOURCE_ISSUED,
)

#: How a proposal picked its orders.
STRATEGY_EXACT = "EXACT"
STRATEGY_FIFO = "FIFO"
STRATEGY_SUBSET_SUM = "SUBSET_SUM"
STRATEGY_UNMATCHED = "UNMATCHED"

#: The subset-sum fallback is bounded: above this many eligible orders it is not attempted.
MAX_SUBSET_ORDERS = 25

#: Longest free-text fields the ledger stores (the service truncates, never raises).
MAX_REFERENCE_CHARS = 255
MAX_DESCRIPTION_CHARS = 512


def _day_start(day: date) -> datetime:
    """``2026-12-21`` → ``2026-12-21 00:00:00`` (naive UTC, how every date is stored)."""
    return datetime.combine(day, time.min)


def clean_currency(value: str | None) -> str:
    """Normalise a currency code; blank becomes ``GBP``."""
    text = (value or "").strip().upper()[:8]
    return text or "GBP"


def _clean_text(value: str | None, limit: int) -> str | None:
    text = (value or "").strip()[:limit]
    return text or None


def _adjustment_type(value: str | None) -> str:
    """Upper-case the type; an unknown one becomes ``OTHER`` (never a failed import)."""
    text = (value or "").strip().upper()[:32]
    return text if text in ADJUSTMENT_TYPES else ADJUSTMENT_TYPE_OTHER


@dataclass(frozen=True, slots=True)
class AdjustmentSpec:
    """One signed non-order line the owner is attaching to a withdrawal."""

    adjustment_type: str
    description: str
    amount_cents: int


@dataclass(frozen=True, slots=True)
class EligibleOrder:
    """A cleared, unbatched order in the payout's currency — the matching input."""

    dotb_order_id: str
    order_date: datetime | None
    cleared_at: datetime | None
    payout_cents: int
    currency: str
    lifecycle_state: str

    @classmethod
    def from_order(cls, order: VintedOrder) -> EligibleOrder:
        """Snapshot one ORM order into the value object the matcher reads."""
        state = order.lifecycle_state
        return cls(
            dotb_order_id=order.dotb_order_id,
            order_date=order.order_date,
            cleared_at=order.cleared_at,
            payout_cents=int(order.payout_cents or 0),
            currency=(order.currency or "").strip().upper(),
            lifecycle_state=str(getattr(state, "value", state)),
        )


@dataclass(frozen=True, slots=True)
class Proposal:
    """The match a withdrawal would make — CSV preview and manual preview share this shape."""

    strategy: str
    matched: tuple[EligibleOrder, ...]
    amount_cents: int
    currency: str
    allocated_orders_cents: int
    adjustments_cents: int
    difference_cents: int
    reconciled: bool
    eligible_count: int
    eligible_total_cents: int


@dataclass(frozen=True, slots=True)
class MatchPreview:
    """``POST /vinted/payouts/match-preview`` — the proposal plus every eligible order."""

    payout_date: date
    currency: str
    proposal: Proposal
    eligible: tuple[EligibleOrder, ...]


@dataclass(frozen=True, slots=True)
class PayoutPageView:
    """One page of recorded withdrawals plus the total."""

    items: tuple[VintedPayout, ...]
    total: int
    limit: int
    offset: int


@dataclass(frozen=True, slots=True)
class PayoutOrderView:
    """One batched order with the invoice the withdrawal dated (``None`` when uninvoiced)."""

    order: VintedOrder
    invoice: VintedInvoice | None


@dataclass(frozen=True, slots=True)
class PayoutDetailView:
    """``GET /vinted/payouts/{id}`` — the withdrawal, its adjustments and its orders."""

    payout: VintedPayout
    adjustments: tuple[VintedPayoutAdjustment, ...]
    orders: tuple[PayoutOrderView, ...]


@dataclass(frozen=True, slots=True)
class BankCsvPreviewRow:
    """One statement line with the match it would make."""

    row: bank_csv.BankCsvRow
    already_recorded: bool
    selected_by_default: bool
    proposal: Proposal


@dataclass(frozen=True, slots=True)
class BankCsvPreview:
    """``POST /vinted/payouts/import/preview`` — every credit line, nothing written."""

    rows: tuple[BankCsvPreviewRow, ...]
    total_rows: int
    vinted_candidates: int
    selected_count: int


@dataclass(frozen=True, slots=True)
class CsvImportSelection:
    """The owner's confirmation of one statement line (``None`` order ids = keep the proposal)."""

    row_index: int
    dotb_order_ids: tuple[str, ...] | None = None
    adjustments: tuple[AdjustmentSpec, ...] = ()


@dataclass(frozen=True, slots=True)
class CsvImportOutcome:
    """What an import wrote, and what it deliberately left alone."""

    imported: tuple[VintedPayout, ...]
    skipped_existing: int
    skipped_unmatched: tuple[int, ...]
    skipped_rows: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class BalanceRow:
    """One currency's cash-basis balance snapshot (the ``VintedKpiBar`` sanity check)."""

    currency: str
    pending_in_transit_cents: int
    pending_delivered_hold_cents: int
    unbatched_cleared_cents: int
    withdrawn_cents: int
    in_transit_orders: int
    delivered_hold_orders: int
    unbatched_cleared_orders: int


# --------------------------------------------------------------------------- #
# Eligible orders and the match proposal (pure functions over the mirror)
# --------------------------------------------------------------------------- #
def eligible_orders(
    db: Session,
    *,
    currency: str,
    account_id: str | None = None,
) -> list[VintedOrder]:
    """Cleared, priced, unbatched orders in ``currency``, oldest-cleared first (0 calls)."""
    statement = select(VintedOrder).where(
        VintedOrder.lifecycle_state == VintedOrderLifecycle.CLEARED_AVAILABLE,
        VintedOrder.payout_cents.is_not(None),
        VintedOrder.vinted_payout_id.is_(None),
        func.upper(func.coalesce(VintedOrder.currency, "")) == clean_currency(currency),
    )
    account_uuid = (account_id or "").strip()
    if account_uuid:
        statement = statement.where(
            VintedOrder.account_id.in_(
                select(VintedAccount.id).where(VintedAccount.dotb_account_id == account_uuid)
            )
        )
    statement = statement.order_by(
        VintedOrder.cleared_at.asc().nullslast(),
        VintedOrder.order_date.asc().nullslast(),
        VintedOrder.id.asc(),
    )
    return list(db.scalars(statement))


def _subset_sum(
    orders: Sequence[EligibleOrder], target: int
) -> tuple[EligibleOrder, ...] | None:
    """Bounded exact subset-sum: the earliest-reaching subset that sums to ``target``.

    Only attempted when every candidate is a positive amount (that is what lets sums above the
    target be pruned) and never above :data:`MAX_SUBSET_ORDERS` candidates. The first subset
    that reaches a sum wins, so the answer is deterministic for a given eligible order list.
    """
    if target <= 0 or not orders or any(order.payout_cents <= 0 for order in orders):
        return None
    reachable: dict[int, tuple[int, ...]] = {0: ()}
    for index, order in enumerate(orders):
        additions: dict[int, tuple[int, ...]] = {}
        for total, chosen in reachable.items():
            candidate = total + order.payout_cents
            if candidate > target or candidate in reachable or candidate in additions:
                continue
            additions[candidate] = chosen + (index,)
        reachable.update(additions)
        if target in reachable:
            return tuple(orders[position] for position in reachable[target])
    return None


def _proposal(
    eligible: Sequence[EligibleOrder],
    *,
    amount_cents: int,
    currency: str,
    adjustments_cents: int,
    strategy: str,
    matched: Sequence[EligibleOrder],
) -> Proposal:
    """Assemble the proposal tuple with the shared arithmetic and reconciliation flag."""
    allocated = sum(order.payout_cents for order in matched)
    difference = amount_cents - (allocated + adjustments_cents)
    return Proposal(
        strategy=strategy,
        matched=tuple(matched),
        amount_cents=amount_cents,
        currency=currency,
        allocated_orders_cents=allocated,
        adjustments_cents=adjustments_cents,
        difference_cents=difference,
        reconciled=difference == 0,
        eligible_count=len(eligible),
        eligible_total_cents=sum(order.payout_cents for order in eligible),
    )


def propose_match(
    eligible: Sequence[EligibleOrder],
    *,
    amount_cents: int,
    currency: str,
    adjustments_cents: int = 0,
) -> Proposal:
    """Pick the orders a withdrawal of ``amount_cents`` would batch.

    ``EXACT`` (every eligible order) → ``FIFO`` (the oldest prefix) → ``SUBSET_SUM`` (bounded
    exact search when at most :data:`MAX_SUBSET_ORDERS` candidates) → ``UNMATCHED``.
    """
    target = amount_cents - adjustments_cents
    if target == 0:
        return _proposal(
            eligible,
            amount_cents=amount_cents,
            currency=currency,
            adjustments_cents=adjustments_cents,
            strategy=STRATEGY_EXACT,
            matched=(),
        )
    if target > 0 and eligible:
        total = sum(order.payout_cents for order in eligible)
        if total == target:
            return _proposal(
                eligible,
                amount_cents=amount_cents,
                currency=currency,
                adjustments_cents=adjustments_cents,
                strategy=STRATEGY_EXACT,
                matched=eligible,
            )
        running = 0
        prefix: list[EligibleOrder] = []
        for order in eligible:
            running += order.payout_cents
            prefix.append(order)
            if running == target:
                return _proposal(
                    eligible,
                    amount_cents=amount_cents,
                    currency=currency,
                    adjustments_cents=adjustments_cents,
                    strategy=STRATEGY_FIFO,
                    matched=prefix,
                )
            if running > target:
                break
        if len(eligible) <= MAX_SUBSET_ORDERS:
            subset = _subset_sum(eligible, target)
            if subset:
                return _proposal(
                    eligible,
                    amount_cents=amount_cents,
                    currency=currency,
                    adjustments_cents=adjustments_cents,
                    strategy=STRATEGY_SUBSET_SUM,
                    matched=subset,
                )
    return _proposal(
        eligible,
        amount_cents=amount_cents,
        currency=currency,
        adjustments_cents=adjustments_cents,
        strategy=STRATEGY_UNMATCHED,
        matched=(),
    )


def match_preview(
    db: Session,
    *,
    payout_date: date,
    amount_cents: int,
    currency: str,
    account_id: str | None = None,
) -> MatchPreview:
    """``POST /vinted/payouts/match-preview`` — 0 writes, 0 Dotb calls."""
    code = clean_currency(currency)
    orders = eligible_orders(db, currency=code, account_id=account_id)
    eligible = [EligibleOrder.from_order(order) for order in orders]
    return MatchPreview(
        payout_date=payout_date,
        currency=code,
        proposal=propose_match(eligible, amount_cents=amount_cents, currency=code),
        eligible=tuple(eligible),
    )


# --------------------------------------------------------------------------- #
# Hashing, order resolution and recording a withdrawal
# --------------------------------------------------------------------------- #
def payout_row_hash(
    *,
    source: str,
    payout_date: date,
    amount_cents: int,
    currency: str,
    bank_reference: str | None,
    description: str | None,
    dotb_order_ids: Sequence[str] = (),
    adjustments: Sequence[AdjustmentSpec] = (),
) -> str:
    """Deterministic fingerprint of one withdrawal (UNIQUE in ``vinted_payouts``).

    A CSV line's fingerprint is the statement line itself (date, amount, currency, reference,
    description — never the matched orders), so re-importing the same statement is a no-op even
    if the owner picked different orders. A manual withdrawal folds in its sorted order ids and
    its adjustments, so it is the *same* withdrawal only when everything matches.
    """
    adjustment_text = ";".join(
        f"{_adjustment_type(spec.adjustment_type)}:{spec.description.strip()}:"
        f"{int(spec.amount_cents)}"
        for spec in adjustments
    )
    payload = "|".join(
        [
            source,
            payout_date.isoformat(),
            str(int(amount_cents)),
            clean_currency(currency),
            (bank_reference or "").strip(),
            (description or "").strip(),
            ",".join(sorted({str(item).strip() for item in dotb_order_ids if str(item).strip()})),
            adjustment_text,
        ]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def csv_row_hash(row: bank_csv.BankCsvRow) -> str:
    """The fingerprint of one bank-statement credit line."""
    return payout_row_hash(
        source=PAYOUT_SOURCE_CSV,
        payout_date=row.payout_date,
        amount_cents=row.amount_cents,
        currency=row.currency,
        bank_reference=row.reference,
        description=row.description,
    )


def _clean_adjustments(adjustments: Sequence[AdjustmentSpec]) -> tuple[AdjustmentSpec, ...]:
    """Normalise every adjustment; zero-amount lines are dropped (they change nothing)."""
    cleaned: list[AdjustmentSpec] = []
    for spec in adjustments:
        amount = int(spec.amount_cents)
        if amount == 0:
            continue
        cleaned.append(
            AdjustmentSpec(
                adjustment_type=_adjustment_type(spec.adjustment_type),
                description=(spec.description or "").strip()[:255],
                amount_cents=amount,
            )
        )
    return tuple(cleaned)


def _resolve_orders(
    db: Session, dotb_order_ids: Sequence[str], *, currency: str
) -> list[VintedOrder]:
    """Load the orders a withdrawal names and refuse any that cannot join it (typed errors)."""
    ids: list[str] = []
    for raw in dotb_order_ids:
        text = str(raw).strip()
        if text and text not in ids:
            ids.append(text)
    if not ids:
        return []
    by_id = {
        order.dotb_order_id: order
        for order in db.scalars(select(VintedOrder).where(VintedOrder.dotb_order_id.in_(ids)))
    }
    missing = [order_id for order_id in ids if order_id not in by_id]
    if missing:
        raise NotFoundError(
            f"Vinted order(s) {', '.join(missing)} are not in the mirror. Run a sync first.",
            details={"dotb_order_ids": missing},
        )
    resolved: list[VintedOrder] = []
    for order_id in ids:
        order = by_id[order_id]
        if order.vinted_payout_id is not None:
            raise VintedPayoutOrderConflictError(
                "already_withdrawn",
                message=(
                    f"Vinted order {order_id} is already batched in another withdrawal — an "
                    "order joins at most one payout."
                ),
            )
        if order.lifecycle_state is not VintedOrderLifecycle.CLEARED_AVAILABLE:
            raise VintedPayoutOrderConflictError(
                "not_cleared",
                message=(
                    f"Vinted order {order_id} is not cleared yet "
                    f"({getattr(order.lifecycle_state, 'value', order.lifecycle_state)}) — only "
                    "cleared money can be withdrawn."
                ),
            )
        if order.payout_cents is None:
            raise VintedPayoutOrderConflictError(
                "payout_missing",
                message=f"Vinted order {order_id} has no payout amount in the mirror.",
            )
        if (order.currency or "").strip().upper() != currency:
            raise VintedPayoutOrderConflictError(
                "currency_mismatch",
                message=(
                    f"Vinted order {order_id} is in {order.currency or 'no currency'}, not "
                    f"{currency}."
                ),
            )
        resolved.append(order)
    resolved.sort(
        key=lambda order: (
            order.cleared_at is None,
            order.cleared_at or _day_start(date.min),
            int(order.id or 0),
        )
    )
    return resolved


def record_payout(
    db: Session,
    *,
    payout_date: date,
    amount_cents: int,
    currency: str,
    dotb_order_ids: Sequence[str] = (),
    adjustments: Sequence[AdjustmentSpec] = (),
    source: str = PAYOUT_SOURCE_MANUAL,
    bank_reference: str | None = None,
    description: str | None = None,
    dotb_account_id: str | None = None,
    row_hash: str | None = None,
    require_reconciled: bool = True,
    now: datetime | None = None,
) -> VintedPayout:
    """Record one withdrawal, batch its orders and stamp the cash-basis tax point (0 calls).

    The caller commits. A duplicate ``row_hash`` is a typed 409; a manual withdrawal that does
    not reconcile is refused (``require_reconciled``) while a CSV import keeps the difference
    visible instead.
    """
    code = clean_currency(currency)
    cleaned_adjustments = _clean_adjustments(adjustments)
    orders = _resolve_orders(db, dotb_order_ids, currency=code)
    allocated = sum(int(order.payout_cents or 0) for order in orders)
    adjustments_cents = sum(spec.amount_cents for spec in cleaned_adjustments)
    difference = int(amount_cents) - (allocated + adjustments_cents)
    if require_reconciled and difference != 0:
        raise VintedPayoutUnreconciledError(
            details={
                "amount_cents": int(amount_cents),
                "allocated_orders_cents": allocated,
                "adjustments_cents": adjustments_cents,
                "difference_cents": difference,
            }
        )
    fingerprint = row_hash or payout_row_hash(
        source=source,
        payout_date=payout_date,
        amount_cents=amount_cents,
        currency=code,
        bank_reference=bank_reference,
        description=description,
        dotb_order_ids=[order.dotb_order_id for order in orders],
        adjustments=cleaned_adjustments,
    )
    existing = db.scalar(select(VintedPayout).where(VintedPayout.row_hash == fingerprint))
    if existing is not None:
        raise VintedPayoutDuplicateError(
            details={"payout_id": int(existing.id), "row_hash": fingerprint}
        )
    moment = now or utcnow()
    payout = VintedPayout(
        payout_date=_day_start(payout_date),
        amount_cents=int(amount_cents),
        currency=code,
        source=source if source in PAYOUT_SOURCES else PAYOUT_SOURCE_MANUAL,
        bank_reference=_clean_text(bank_reference, MAX_REFERENCE_CHARS),
        description=_clean_text(description, MAX_DESCRIPTION_CHARS),
        dotb_account_id=(dotb_account_id or "").strip()[:64] or None,
        row_hash=fingerprint,
        allocated_orders_cents=allocated,
        adjustments_cents=adjustments_cents,
        difference_cents=difference,
        created_at=moment,
    )
    db.add(payout)
    db.flush()
    for spec in cleaned_adjustments:
        payout.adjustments.append(
            VintedPayoutAdjustment(
                vinted_payout_id=int(payout.id),
                adjustment_type=spec.adjustment_type,
                description=spec.description,
                amount_cents=spec.amount_cents,
                created_at=moment,
            )
        )
    for order in orders:
        order.vinted_payout_id = int(payout.id)
        if order.withdrawn_at is None:
            order.withdrawn_at = _day_start(payout_date)
        invoice = _invoice_for_order(db, int(order.id))
        if invoice is not None and invoice.tax_point_date is None:
            invoice.tax_point_date = _day_start(payout_date)
            invoice.tax_point_source = TAX_POINT_SOURCE_PAYOUT
    db.flush()
    return payout


def _invoice_for_order(db: Session, order_id: int) -> VintedInvoice | None:
    """The order's invoice row (local ledger lookup, no import of the invoicing service)."""
    return db.scalar(
        select(VintedInvoice).where(
            VintedInvoice.order_id == order_id,
            VintedInvoice.doc_type == VintedInvoiceDocType.INVOICE,
        )
    )


# --------------------------------------------------------------------------- #
# Reading the ledger back (list, detail, CSV export)
# --------------------------------------------------------------------------- #
def list_payouts(db: Session, *, limit: int = 50, offset: int = 0) -> PayoutPageView:
    """One page of recorded withdrawals, newest first (0 Dotb calls)."""
    total = int(db.scalar(select(func.count()).select_from(VintedPayout)) or 0)
    statement = (
        select(VintedPayout)
        .order_by(VintedPayout.payout_date.desc(), VintedPayout.id.desc())
        .limit(limit)
        .offset(offset)
    )
    return PayoutPageView(
        items=tuple(db.scalars(statement)), total=total, limit=limit, offset=offset
    )


def get_payout(db: Session, payout_id: int) -> PayoutDetailView:
    """One withdrawal with its adjustments and its batched orders (``404`` when missing)."""
    payout = db.get(VintedPayout, int(payout_id))
    if payout is None:
        raise NotFoundError(
            f"Vinted payout {payout_id} does not exist.", details={"payout_id": int(payout_id)}
        )
    adjustments = tuple(
        db.scalars(
            select(VintedPayoutAdjustment)
            .where(VintedPayoutAdjustment.vinted_payout_id == int(payout.id))
            .order_by(VintedPayoutAdjustment.id)
        )
    )
    orders = tuple(
        db.scalars(
            select(VintedOrder)
            .where(VintedOrder.vinted_payout_id == int(payout.id))
            .order_by(VintedOrder.cleared_at.asc().nullslast(), VintedOrder.id.asc())
        )
    )
    invoice_ids = [int(order.id) for order in orders]
    invoices = (
        {
            int(invoice.order_id): invoice
            for invoice in db.scalars(
                select(VintedInvoice).where(
                    VintedInvoice.order_id.in_(invoice_ids),
                    VintedInvoice.doc_type == VintedInvoiceDocType.INVOICE,
                )
            )
            if invoice.order_id is not None
        }
        if invoice_ids
        else {}
    )
    return PayoutDetailView(
        payout=payout,
        adjustments=adjustments,
        orders=tuple(
            PayoutOrderView(order=order, invoice=invoices.get(int(order.id))) for order in orders
        ),
    )


def _cents_text(cents: int) -> str:
    """``12498`` → ``"124.98"`` — the plain decimal an accountant's spreadsheet expects."""
    return f"{Decimal(int(cents)) / Decimal(100):.2f}"


def export_payout_csv(db: Session, payout_id: int) -> str:
    """One withdrawal as CSV for an accountant — 0 Dotb calls.

    The order lines come first, then the adjustment lines (signed), then a blank line and the
    ``RECONCILIATION`` trailer: ``allocated_orders + adjustments == payout_amount`` with the
    difference and the reconciled flag spelled out.
    """
    detail = get_payout(db, payout_id)
    payout = detail.payout
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "payout_id",
            "payout_date",
            "currency",
            "line_type",
            "reference",
            "description",
            "withdrawn_at",
            "amount",
            "amount_cents",
            "invoice_number",
            "tax_point_date",
            "reconciled_payout",
        ]
    )
    reconciled_text = "yes" if payout.reconciled else "no"
    for view in detail.orders:
        order = view.order
        invoice = view.invoice
        writer.writerow(
            [
                int(payout.id),
                payout.payout_date.date().isoformat(),
                payout.currency,
                "ORDER",
                order.dotb_order_id,
                (order.title or "")[:512],
                order.withdrawn_at.date().isoformat() if order.withdrawn_at else "",
                _cents_text(int(order.payout_cents or 0)),
                int(order.payout_cents or 0),
                invoice.invoice_number if invoice is not None else "",
                invoice.tax_point_date.date().isoformat()
                if invoice is not None and invoice.tax_point_date
                else "",
                reconciled_text,
            ]
        )
    for adjustment in detail.adjustments:
        writer.writerow(
            [
                int(payout.id),
                payout.payout_date.date().isoformat(),
                payout.currency,
                "ADJUSTMENT",
                adjustment.adjustment_type,
                adjustment.description or "",
                adjustment.created_at.date().isoformat(),
                _cents_text(int(adjustment.amount_cents or 0)),
                int(adjustment.amount_cents or 0),
                "",
                "",
                reconciled_text,
            ]
        )
    writer.writerow([])
    reconciliation: list[tuple[str, int]] = [
        ("allocated_orders", int(payout.allocated_orders_cents)),
        ("adjustments", int(payout.adjustments_cents)),
        ("payout_amount", int(payout.amount_cents)),
        ("difference", int(payout.difference_cents)),
    ]
    for label, cents in reconciliation:
        writer.writerow(["RECONCILIATION", label, _cents_text(cents), cents])
    writer.writerow(["RECONCILIATION", "reconciled", reconciled_text])
    return buffer.getvalue()


# --------------------------------------------------------------------------- #
# Bank CSV: preview (0 writes) and the confirmed import
# --------------------------------------------------------------------------- #
def _recorded_hashes(db: Session, hashes: Sequence[str]) -> set[str]:
    """Which of ``hashes`` a payout row already carries (one query, no writes)."""
    wanted = [value for value in hashes if value]
    if not wanted:
        return set()
    return {
        str(value)
        for value in db.scalars(
            select(VintedPayout.row_hash).where(VintedPayout.row_hash.in_(wanted))
        )
    }


def _proposal_for_row(db: Session, row: bank_csv.BankCsvRow) -> Proposal:
    """The FIFO/subset proposal for one statement line, from the eligible orders right now."""
    code = clean_currency(row.currency)
    eligible = [EligibleOrder.from_order(order) for order in eligible_orders(db, currency=code)]
    return propose_match(eligible, amount_cents=row.amount_cents, currency=code)


def preview_bank_csv(db: Session, csv_text: str) -> BankCsvPreview:
    """``POST /vinted/payouts/import/preview`` — every credit line with its proposal (0 writes).

    ``selected_by_default`` is true for a line that names Vinted/Mangopay/Dotb and was not
    recorded before; the UI defaults to those and lets the owner widen the selection to every
    credit. Neither path writes anything: only ``import_bank_csv`` does.
    """
    parsed = bank_csv.parse_bank_csv(csv_text)
    hashes = [csv_row_hash(row) for row in parsed]
    recorded = _recorded_hashes(db, hashes)
    previews: list[BankCsvPreviewRow] = []
    for row, fingerprint in zip(parsed, hashes, strict=True):
        already = fingerprint in recorded
        previews.append(
            BankCsvPreviewRow(
                row=row,
                already_recorded=already,
                selected_by_default=bool(row.is_vinted_candidate) and not already,
                proposal=_proposal_for_row(db, row),
            )
        )
    return BankCsvPreview(
        rows=tuple(previews),
        total_rows=len(previews),
        vinted_candidates=sum(1 for item in previews if item.row.is_vinted_candidate),
        selected_count=sum(1 for item in previews if item.selected_by_default),
    )


def import_bank_csv(
    db: Session,
    csv_text: str,
    selections: Sequence[CsvImportSelection] | None = None,
    *,
    now: datetime | None = None,
) -> CsvImportOutcome:
    """``POST /vinted/payouts/import`` — record the confirmed statement lines (0 Dotb calls).

    With ``selections`` omitted every default selection (Vinted candidate, not yet recorded) is
    imported using its proposal. With ``selections`` given, exactly those lines are imported:
    each may override the proposed orders and attach its own adjustments. A row whose match is
    ``UNMATCHED`` and that carries no explicit orders or adjustments is skipped and reported by
    line number rather than recorded as an empty withdrawal. The caller commits.
    """
    parsed = bank_csv.parse_bank_csv(csv_text)
    by_line = {row.row_index: row for row in parsed}
    chosen = {selection.row_index: selection for selection in selections or ()}
    if selections is not None:
        unknown = sorted(line for line in chosen if line not in by_line)
        if unknown:
            raise ValidationAppError(
                "The CSV holds no credit line with row_index "
                f"{', '.join(str(line) for line in unknown)}.",
                code="VINTED_BANK_CSV_ROW_UNKNOWN",
                details={"row_indexes": unknown},
            )
    imported: list[VintedPayout] = []
    skipped_existing = 0
    skipped_unmatched: list[int] = []
    skipped_rows: list[int] = []
    for row in parsed:
        selection = chosen.get(row.row_index)
        if selections is None and not row.is_vinted_candidate:
            skipped_rows.append(row.row_index)
            continue
        if selections is not None and selection is None:
            skipped_rows.append(row.row_index)
            continue
        fingerprint = csv_row_hash(row)
        already = db.scalar(select(VintedPayout.id).where(VintedPayout.row_hash == fingerprint))
        if already is not None:
            skipped_existing += 1
            continue
        proposal = _proposal_for_row(db, row)
        if selection is not None and selection.dotb_order_ids is not None:
            order_ids = list(selection.dotb_order_ids)
        else:
            order_ids = [order.dotb_order_id for order in proposal.matched]
        adjustments = tuple(selection.adjustments) if selection is not None else ()
        if not order_ids and not adjustments:
            skipped_unmatched.append(row.row_index)
            continue
        payout = record_payout(
            db,
            payout_date=row.payout_date,
            amount_cents=row.amount_cents,
            currency=row.currency,
            dotb_order_ids=order_ids,
            adjustments=adjustments,
            source=PAYOUT_SOURCE_CSV,
            bank_reference=row.reference,
            description=row.description,
            row_hash=fingerprint,
            require_reconciled=False,
            now=now,
        )
        imported.append(payout)
    return CsvImportOutcome(
        imported=tuple(imported),
        skipped_existing=skipped_existing,
        skipped_unmatched=tuple(skipped_unmatched),
        skipped_rows=tuple(skipped_rows),
    )


# --------------------------------------------------------------------------- #
# The balance snapshot behind the Vinted KPI bar
# --------------------------------------------------------------------------- #
def _empty_bucket() -> dict[str, int]:
    """The six counters one currency's balance row is built from."""
    return {
        "transit_cents": 0,
        "hold_cents": 0,
        "cleared_cents": 0,
        "transit_orders": 0,
        "hold_orders": 0,
        "cleared_orders": 0,
    }


def balance_rows(db: Session) -> tuple[BalanceRow, ...]:
    """Per-currency cash-basis buckets from the mirror (0 Dotb calls).

    ``unbatched_cleared_cents`` is the number to compare against the Vinted app's *Available
    Balance*: it is every cleared order that no withdrawal has batched yet. The withdrawn
    total is the sum of the recorded payouts per currency.
    """
    currency_column = func.upper(func.coalesce(VintedOrder.currency, "")).label("currency")
    lifecycle = VintedOrder.lifecycle_state
    order_rows = db.execute(
        select(
            currency_column,
            lifecycle,
            VintedOrder.vinted_payout_id.is_(None),
            func.coalesce(func.sum(func.coalesce(VintedOrder.payout_cents, 0)), 0),
            func.count(),
        ).group_by(currency_column, lifecycle, VintedOrder.vinted_payout_id.is_(None))
    ).all()
    payout_currency = func.upper(func.coalesce(VintedPayout.currency, "")).label("currency")
    withdrawn: dict[str, int] = {
        str(code or "") or "GBP": int(total or 0)
        for code, total in db.execute(
            select(payout_currency, func.coalesce(func.sum(VintedPayout.amount_cents), 0)).group_by(
                payout_currency
            )
        ).all()
    }
    buckets: dict[str, dict[str, int]] = {}
    in_transit = VintedOrderLifecycle.IN_TRANSIT.value
    delivered_hold = VintedOrderLifecycle.DELIVERED_HOLD.value
    cleared = VintedOrderLifecycle.CLEARED_AVAILABLE.value
    for currency, state, unbatched, total, count in order_rows:
        code = str(currency or "") or "GBP"
        bucket = buckets.setdefault(code, _empty_bucket())
        state_value = getattr(state, "value", state)
        if state_value == in_transit:
            bucket["transit_cents"] += int(total or 0)
            bucket["transit_orders"] += int(count or 0)
        elif state_value == delivered_hold:
            bucket["hold_cents"] += int(total or 0)
            bucket["hold_orders"] += int(count or 0)
        elif state_value == cleared and bool(unbatched):
            bucket["cleared_cents"] += int(total or 0)
            bucket["cleared_orders"] += int(count or 0)
    for code in withdrawn:
        buckets.setdefault(code, _empty_bucket())
    return tuple(
        BalanceRow(
            currency=code,
            pending_in_transit_cents=bucket["transit_cents"],
            pending_delivered_hold_cents=bucket["hold_cents"],
            unbatched_cleared_cents=bucket["cleared_cents"],
            withdrawn_cents=withdrawn.get(code, 0),
            in_transit_orders=bucket["transit_orders"],
            delivered_hold_orders=bucket["hold_orders"],
            unbatched_cleared_orders=bucket["cleared_orders"],
        )
        for code, bucket in sorted(buckets.items())
    )


__all__ = [
    "ADJUSTMENT_TYPES",
    "ADJUSTMENT_TYPE_OTHER",
    "MAX_DESCRIPTION_CHARS",
    "MAX_REFERENCE_CHARS",
    "MAX_SUBSET_ORDERS",
    "PAYOUT_SOURCES",
    "PAYOUT_SOURCE_CSV",
    "PAYOUT_SOURCE_MANUAL",
    "STRATEGY_EXACT",
    "STRATEGY_FIFO",
    "STRATEGY_SUBSET_SUM",
    "STRATEGY_UNMATCHED",
    "TAX_POINT_SOURCES",
    "TAX_POINT_SOURCE_ISSUED",
    "TAX_POINT_SOURCE_PAYOUT",
    "TAX_POINT_SOURCE_REFUND",
    "AdjustmentSpec",
    "BalanceRow",
    "BankCsvPreview",
    "BankCsvPreviewRow",
    "CsvImportOutcome",
    "CsvImportSelection",
    "EligibleOrder",
    "MatchPreview",
    "PayoutDetailView",
    "PayoutOrderView",
    "PayoutPageView",
    "Proposal",
    "balance_rows",
    "clean_currency",
    "csv_row_hash",
    "eligible_orders",
    "export_payout_csv",
    "get_payout",
    "import_bank_csv",
    "list_payouts",
    "match_preview",
    "payout_row_hash",
    "preview_bank_csv",
    "propose_match",
    "record_payout",
]
