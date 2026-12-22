"""Vinted Phase 2A — the cash-basis VAT summary (0 Dotb calls, local ledger only).

The summary is what an accountant asks for after a quarter: **how much output VAT was due on
the cash that actually moved**, split by rate. It groups the issued documents by their
cash-basis ``tax_point_date`` (never by ``issued_at``), takes the per-rate rows from each
document's frozen ``vat_breakdown`` snapshot (so a mixed-rate bundle lands in both its 20% and
its 0% row), and reports credit notes as **negative** amounts in the same rows — a refund
reverses the invoice in the period it was refunded, not the period it was sold.

Three honesty flags travel with the totals, because a cash-basis report that silently drops
documents is worse than no report:

* ``pending_tax_point`` — documents with no ``tax_point_date`` yet (their order has not been
  batched into a recorded withdrawal). They are **not** in the rows.
* ``estimated_tax_points`` — credit notes dated by their issue moment (``ISSUED``) because the
  mirror carried no refund date, rather than by a real refund date (``REFUND``).
* ``uninvoiced_cleared`` — cleared orders that have no invoice at all, so no row could count
  them even once they are withdrawn.

The summary **refuses to add currencies together**: a window holding documents in more than one
currency is a typed 409 until the owner picks one (``?currency=EUR``).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.db.enums import VintedInvoiceDocType, VintedOrderLifecycle
from app.models.vinted import VintedInvoice, VintedOrder
from app.services.vinted.errors import VintedVatSummaryCurrencyError
from app.services.vinted.payouts import TAX_POINT_SOURCE_ISSUED, clean_currency

#: The currency a summary falls back to when the window holds no document at all.
DEFAULT_CURRENCY = "GBP"

#: The rate label a pre-0019 document without a breakdown row is counted under.
UNKNOWN_RATE_LABEL = "-"


@dataclass(frozen=True, slots=True)
class VatRateRow:
    """One printed rate's totals across every document in the window."""

    vat_rate: str
    vat_rate_pct: float
    vat_treatment: str
    document_count: int
    net_cents: int
    vat_cents: int
    gross_cents: int


@dataclass(frozen=True, slots=True)
class VatSummary:
    """The cash-basis VAT position for one currency and one date window."""

    from_date: date | None
    to_date: date | None
    currency: str
    rows: tuple[VatRateRow, ...]
    document_count: int
    invoice_count: int
    credit_note_count: int
    net_cents: int
    vat_cents: int
    gross_cents: int
    pending_tax_point: int
    estimated_tax_points: int
    uninvoiced_cleared: int
    currencies_available: tuple[str, ...]


def _window_start(day: date | None) -> datetime | None:
    """Inclusive start: midnight of ``day`` (``tax_point_date`` is stored at 00:00)."""
    return datetime.combine(day, time.min) if day is not None else None


def _window_end(day: date | None) -> datetime | None:
    """Exclusive end: the midnight *after* ``day``, so the whole day is inside the window."""
    return datetime.combine(day + timedelta(days=1), time.min) if day is not None else None


def _in_window(moment: datetime | None, start: datetime | None, end: datetime | None) -> bool:
    """Is ``moment`` inside ``[start, end)`` (a ``None`` bound is open)?"""
    if moment is None:
        return False
    if start is not None and moment < start:
        return False
    if end is not None and moment >= end:
        return False
    return True


@dataclass(frozen=True, slots=True)
class _RateLine:
    """One rate line read out of a document's frozen ``vat_breakdown`` snapshot."""

    vat_rate: str
    vat_rate_pct: float
    vat_treatment: str
    net_cents: int
    vat_cents: int
    gross_cents: int


def _as_float(value: object) -> float:
    if isinstance(value, (int, float, str)):
        try:
            return float(value)
        except ValueError:
            return 0.0
    return 0.0


def _as_int(value: object) -> int:
    """Coerce a JSON snapshot value to integer cents; anything unusable counts as zero."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except ValueError:
            return 0
    return 0


def _breakdown_rows(invoice: VintedInvoice) -> list[_RateLine]:
    """The document's per-rate snapshot, or a one-row fallback from its header amounts."""
    snapshot = invoice.vat_breakdown or []
    if snapshot:
        return [
            _RateLine(
                vat_rate=str(row.get("vat_rate") or UNKNOWN_RATE_LABEL),
                vat_rate_pct=_as_float(row.get("vat_rate_pct")),
                vat_treatment=str(row.get("vat_treatment") or "STANDARD"),
                net_cents=_as_int(row.get("net_cents")),
                vat_cents=_as_int(row.get("vat_cents")),
                gross_cents=_as_int(row.get("gross_cents")),
            )
            for row in snapshot
        ]
    return [
        _RateLine(
            vat_rate=invoice.vat_rate or UNKNOWN_RATE_LABEL,
            vat_rate_pct=0.0,
            vat_treatment="STANDARD",
            net_cents=int(invoice.net_cents or 0),
            vat_cents=int(invoice.vat_cents or 0),
            gross_cents=int(invoice.gross_cents or 0),
        )
    ]


def _currencies_in_window(
    db: Session, start: datetime | None, end: datetime | None
) -> list[str]:
    """The distinct currencies of the documents that have a tax point inside the window."""
    statement = select(
        func.distinct(func.upper(func.coalesce(VintedInvoice.currency, "")))
    ).where(VintedInvoice.tax_point_date.is_not(None))
    if start is not None:
        statement = statement.where(VintedInvoice.tax_point_date >= start)
    if end is not None:
        statement = statement.where(VintedInvoice.tax_point_date < end)
    return sorted({str(code) for code in db.scalars(statement) if code})


def summarise_vat(
    db: Session,
    *,
    from_date: date | None = None,
    to_date: date | None = None,
    currency: str | None = None,
) -> VatSummary:
    """Group the cash-basis documents by rate; refuse to mix currencies (0 Dotb calls)."""
    start = _window_start(from_date)
    end = _window_end(to_date)
    in_window = _currencies_in_window(db, start, end)
    if currency is not None and currency.strip():
        code = clean_currency(currency)
    elif len(in_window) > 1:
        raise VintedVatSummaryCurrencyError(details={"currencies": in_window})
    elif in_window:
        code = in_window[0]
    else:
        code = DEFAULT_CURRENCY

    available = sorted(
        {
            str(value)
            for value in db.scalars(
                select(func.distinct(func.upper(func.coalesce(VintedInvoice.currency, ""))))
            )
            if value
        }
    )
    documents = [
        document
        for document in db.scalars(
            select(VintedInvoice)
            .where(
                VintedInvoice.tax_point_date.is_not(None),
                func.upper(func.coalesce(VintedInvoice.currency, "")) == code,
            )
            .order_by(VintedInvoice.tax_point_date.asc(), VintedInvoice.id.asc())
        )
        if _in_window(document.tax_point_date, start, end)
    ]

    totals: dict[tuple[str, float, str], dict[str, int]] = defaultdict(
        lambda: {"net_cents": 0, "vat_cents": 0, "gross_cents": 0}
    )
    documents_per_rate: dict[tuple[str, float, str], set[int]] = defaultdict(set)
    for document in documents:
        for line in _breakdown_rows(document):
            key = (line.vat_rate, line.vat_rate_pct, line.vat_treatment)
            totals[key]["net_cents"] += line.net_cents
            totals[key]["vat_cents"] += line.vat_cents
            totals[key]["gross_cents"] += line.gross_cents
            documents_per_rate[key].add(int(document.id))
    rows = tuple(
        VatRateRow(
            vat_rate=vat_rate,
            vat_rate_pct=vat_rate_pct,
            vat_treatment=vat_treatment,
            document_count=len(documents_per_rate[(vat_rate, vat_rate_pct, vat_treatment)]),
            net_cents=totals[(vat_rate, vat_rate_pct, vat_treatment)]["net_cents"],
            vat_cents=totals[(vat_rate, vat_rate_pct, vat_treatment)]["vat_cents"],
            gross_cents=totals[(vat_rate, vat_rate_pct, vat_treatment)]["gross_cents"],
        )
        for (vat_rate, vat_rate_pct, vat_treatment) in sorted(
            totals, key=lambda key: (-key[1], key[2], key[0])
        )
    )
    pending = int(
        db.scalar(
            select(func.count())
            .select_from(VintedInvoice)
            .where(
                VintedInvoice.tax_point_date.is_(None),
                func.upper(func.coalesce(VintedInvoice.currency, "")) == code,
            )
        )
        or 0
    )
    estimated = sum(
        1 for document in documents if document.tax_point_source == TAX_POINT_SOURCE_ISSUED
    )
    invoice_exists = (
        select(VintedInvoice.id)
        .where(
            VintedInvoice.order_id == VintedOrder.id,
            VintedInvoice.doc_type == VintedInvoiceDocType.INVOICE,
        )
        .exists()
    )
    uninvoiced = int(
        db.scalar(
            select(func.count())
            .select_from(VintedOrder)
            .where(
                VintedOrder.lifecycle_state == VintedOrderLifecycle.CLEARED_AVAILABLE,
                func.upper(func.coalesce(VintedOrder.currency, "")) == code,
                ~invoice_exists,
            )
        )
        or 0
    )
    return VatSummary(
        from_date=from_date,
        to_date=to_date,
        currency=code,
        rows=rows,
        document_count=len(documents),
        invoice_count=sum(
            1 for document in documents if document.doc_type is VintedInvoiceDocType.INVOICE
        ),
        credit_note_count=sum(
            1 for document in documents if document.doc_type is VintedInvoiceDocType.CREDIT_NOTE
        ),
        net_cents=sum(row.net_cents for row in rows),
        vat_cents=sum(row.vat_cents for row in rows),
        gross_cents=sum(row.gross_cents for row in rows),
        pending_tax_point=pending,
        estimated_tax_points=estimated,
        uninvoiced_cleared=uninvoiced,
        currencies_available=tuple(available),
    )


__all__ = [
    "DEFAULT_CURRENCY",
    "UNKNOWN_RATE_LABEL",
    "VatRateRow",
    "VatSummary",
    "summarise_vat",
]
