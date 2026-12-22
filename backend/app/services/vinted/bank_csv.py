"""A tolerant bank-statement CSV reader for the Vinted cash-basis payout ledger (Phase 2A).

Banks export a different shape every time, so the reader is deliberately forgiving and never
guesses a label: it finds the header row (the first row that names both a date and an
amount/credit column), maps the columns it recognises, and falls back to positional guesses
when there is no header at all. Every money value becomes **integer cents** (no float ever
touches an amount) and every row is tagged :attr:`BankCsvRow.is_vinted_candidate` when its
description or reference names Vinted, Mangopay or Dotb — that is only a *hint* for the
preview (the owner still confirms), never an automatic write.

Supported shapes:

* a single signed ``amount`` column (negative rows — debits — are skipped: payouts are
  credits); or split ``credit`` / ``debit`` columns where only the credit column is read;
* dates as ISO (``2026-12-21``, with or without a time part), ``21/12/2026``, ``21-12-2026``,
  ``21.12.2026``, ``12/21/2026`` and ``21 Dec 2026``;
* amounts as ``1234.56``, ``1,234.56``, ``1.234,56``, ``£1,234.56``, ``(12.34)``, ``12.34-``
  and ``12.34 DR``;
* ``,`` ``;``, tab and ``|`` delimiters, a UTF-8 BOM, blank lines and trailing junk rows.

0 Dotb calls: this module never touches the network.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from app.services.vinted.errors import VintedBankCsvInvalidError

#: The currency assumed when the statement carries no currency column or symbol.
DEFAULT_CURRENCY = "GBP"

#: A hard ceiling so a pathological paste cannot exhaust memory (2 MB of CSV is plenty).
MAX_CSV_CHARS = 2_000_000

#: How far into the file the header row is looked for (bank preamble lines come first).
HEADER_SCAN_ROWS = 15

#: Delimiters tried when sniffing the file, in preference order.
DELIMITERS: tuple[str, ...] = (",", ";", "\t", "|")

#: Lower-case header spellings (after collapsing whitespace) → the role they play.
DATE_HEADERS = (
    "date",
    "transaction date",
    "completed date",
    "completion date",
    "posted",
    "posted date",
    "posting date",
    "value date",
    "booking date",
    "buchungstag",
    "datum",
)
AMOUNT_HEADERS = (
    "amount",
    "amount (gbp)",
    "transaction amount",
    "net amount",
    "net",
    "value",
    "betrag",
)
CREDIT_HEADERS = ("credit", "paid in", "money in", "paid in amount", "credit amount", "in")
DESCRIPTION_HEADERS = (
    "description",
    "transaction description",
    "details",
    "narrative",
    "particulars",
    "buchungstext",
    "verwendungszweck",
    "payee",
    "name",
    "memo",
    "type",
    "transaction type",
)
REFERENCE_HEADERS = ("reference", "transaction reference", "bank reference", "id", "memo")
CURRENCY_HEADERS = ("currency", "ccy", "currency code")

#: A description or reference naming any of these is a probable Vinted withdrawal.
VINTED_MARKERS: tuple[str, ...] = ("vinted", "mangopay", "dotb")

#: Currency symbols the reader can infer a currency from.
CURRENCY_SYMBOLS: dict[str, str] = {"£": "GBP", "€": "EUR", "$": "USD"}

#: Date formats tried in order (``datetime.fromisoformat`` handles the ISO long tail first).
DATE_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d/%m/%y",
    "%d-%m-%Y",
    "%d.%m.%Y",
    "%Y/%m/%d",
    "%m/%d/%Y",
    "%d %b %Y",
    "%d %B %Y",
    "%d %b %y",
    "%b %d, %Y",
)

_WHITESPACE = re.compile(r"\s+")
_DEBIT_SUFFIX = re.compile(r"(cr|dr)\s*$", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class BankCsvRow:
    """One credit line of a bank statement, normalised to integer cents."""

    #: 1-based physical line number of the row in the CSV — the key the import confirms by.
    row_index: int
    payout_date: date
    amount_cents: int
    currency: str
    reference: str
    description: str
    #: Hint only: the description/reference names Vinted, Mangopay or Dotb.
    is_vinted_candidate: bool


@dataclass(frozen=True, slots=True)
class _Layout:
    """Which column does what (``None`` when the file has no such column)."""

    date: int
    amount: int | None
    credit: int | None
    description: int | None
    reference: int | None
    currency: int | None
    has_header: bool


def _collapse(value: str) -> str:
    """Lower-case, stripped and whitespace-collapsed (for header matching only)."""
    return _WHITESPACE.sub(" ", value or "").strip().lower()


def _detect_delimiter(text: str) -> str:
    """Pick the delimiter that splits the first few lines into the most fields."""
    sample = [line for line in text.splitlines()[:HEADER_SCAN_ROWS] if line.strip()]
    if not sample:
        return ","
    best = ","
    best_score = -1
    for delimiter in DELIMITERS:
        score = 0
        for line in sample:
            fields = line.count(delimiter) + 1
            if fields > 1:
                score += fields
        if score > best_score:
            best, best_score = delimiter, score
    return best


def _column_index(headers: list[str], names: tuple[str, ...]) -> int | None:
    """The first column whose header matches one of ``names`` (exact, then contains)."""
    for name in names:
        if name in headers:
            return headers.index(name)
    for index, header in enumerate(headers):
        if header and any(name in header for name in names):
            return index
    return None


def _find_header(records: list[tuple[int, list[str]]]) -> int | None:
    """Index of the header row: the first row naming a date column and an amount column."""
    for position, (_line, cells) in enumerate(records[:HEADER_SCAN_ROWS]):
        headers = [_collapse(cell) for cell in cells]
        has_date = _column_index(headers, DATE_HEADERS) is not None
        has_money = (
            _column_index(headers, AMOUNT_HEADERS) is not None
            or _column_index(headers, CREDIT_HEADERS) is not None
        )
        if has_date and has_money:
            return position
    return None


def _layout_for(headers: list[str]) -> _Layout:
    """Map the normalised header cells onto the layout the parser reads."""
    amount = _column_index(headers, AMOUNT_HEADERS)
    credit = _column_index(headers, CREDIT_HEADERS)
    return _Layout(
        date=_column_index(headers, DATE_HEADERS) or 0,
        amount=amount,
        credit=credit if amount is None else None,
        description=_column_index(headers, DESCRIPTION_HEADERS),
        reference=_column_index(headers, REFERENCE_HEADERS),
        currency=_column_index(headers, CURRENCY_HEADERS),
        has_header=True,
    )


def _parse_date(value: str) -> date | None:
    """Parse one date cell; ``None`` when it is not a date in any supported spelling."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass
    for candidate in (text[:10], text):
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def _parse_money(value: str) -> int | None:
    """Parse one money cell into integer cents; ``None`` when it is not an amount."""
    text = (value or "").strip()
    if not text or not any(char.isdigit() for char in text):
        return None
    negative = False
    if text.startswith("(") and text.endswith(")"):
        negative, text = True, text[1:-1].strip()
    suffix = _DEBIT_SUFFIX.search(text)
    if suffix is not None:
        negative = suffix.group(1).lower() == "dr"
        text = text[: suffix.start()].strip()
    if text.startswith("-"):
        negative, text = True, text[1:].strip()
    if text.endswith("-"):
        negative, text = True, text[:-1].strip()
    for symbol in CURRENCY_SYMBOLS:
        text = text.replace(symbol, "")
    text = re.sub(r"[A-Za-z£€$]", "", text).replace(" ", "").replace("\u00a0", "")
    if not text:
        return None
    if "," in text and "." in text:
        # Whichever separator comes last is the decimal point (1,234.56 vs 1.234,56).
        if text.rfind(",") > text.rfind("."):
            text = text.replace(".", "").replace(",", ".")
        else:
            text = text.replace(",", "")
    elif text.count(",") == 1 and len(text.split(",")[-1]) == 2:
        text = text.replace(",", ".")
    else:
        text = text.replace(",", "")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    if negative:
        amount = -amount
    return int((amount * 100).to_integral_value(rounding=ROUND_HALF_UP))


def _currency_for(value: str, description: str) -> str:
    """The explicit currency cell, else a symbol in the description, else ``GBP``."""
    explicit = (value or "").strip().upper()[:8]
    if explicit and explicit.isalpha():
        return explicit
    for symbol, code in CURRENCY_SYMBOLS.items():
        if symbol in description:
            return code
    return DEFAULT_CURRENCY


def _is_vinted_candidate(description: str, reference: str) -> bool:
    """Hint only: does the text name Vinted, Mangopay or Dotb?"""
    haystack = f"{description} {reference}".lower()
    return any(marker in haystack for marker in VINTED_MARKERS)


def _cell(cells: list[str], index: int | None) -> str:
    """One cell by column index (``""`` when the row is shorter or the column is absent)."""
    if index is None or index >= len(cells):
        return ""
    return (cells[index] or "").strip()


def parse_bank_csv(text: str) -> list[BankCsvRow]:
    """Parse a bank-statement CSV into its credit rows (raises 422 when unusable)."""
    cleaned = (text or "").lstrip("\ufeff")
    if not cleaned.strip():
        raise VintedBankCsvInvalidError("The bank CSV is empty.")
    if len(cleaned) > MAX_CSV_CHARS:
        raise VintedBankCsvInvalidError(
            "The bank CSV is too large to read (2 MB limit). Split the statement first."
        )
    reader = csv.reader(io.StringIO(cleaned), delimiter=_detect_delimiter(cleaned))
    records: list[tuple[int, list[str]]] = [
        (reader.line_num, list(cells)) for cells in reader if any(cell.strip() for cell in cells)
    ]
    if not records:
        raise VintedBankCsvInvalidError("The bank CSV holds no rows.")
    header_position = _find_header(records)
    if header_position is not None:
        headers = [_collapse(cell) for cell in records[header_position][1]]
        layout = _layout_for(headers)
        body = records[header_position + 1 :]
    else:
        layout = _Layout(
            date=0,
            amount=None,
            credit=None,
            description=None,
            reference=None,
            currency=None,
            has_header=False,
        )
        body = records

    rows: list[BankCsvRow] = []
    for line_number, cells in body:
        row = _parse_row(cells, layout, line_number)
        if row is not None:
            rows.append(row)
    if not rows and header_position is None:
        raise VintedBankCsvInvalidError(
            "The bank CSV could not be read: no usable date/amount columns were found."
        )
    return rows


def _parse_row(cells: list[str], layout: _Layout, line_number: int) -> BankCsvRow | None:
    """One data row → :class:`BankCsvRow`, or ``None`` when it is not a credit."""
    if not layout.has_header:
        return _parse_headerless_row(cells, line_number)
    payout_date = _parse_date(_cell(cells, layout.date))
    if payout_date is None:
        return None
    if layout.amount is not None:
        amount_cents = _parse_money(_cell(cells, layout.amount))
    else:
        amount_cents = _parse_money(_cell(cells, layout.credit))
    if amount_cents is None or amount_cents <= 0:
        return None
    description = _cell(cells, layout.description)
    reference = _cell(cells, layout.reference)
    return BankCsvRow(
        row_index=line_number,
        payout_date=payout_date,
        amount_cents=amount_cents,
        currency=_currency_for(_cell(cells, layout.currency), description),
        reference=reference[:255],
        description=description[:512],
        is_vinted_candidate=_is_vinted_candidate(description, reference),
    )


def _parse_headerless_row(cells: list[str], line_number: int) -> BankCsvRow | None:
    """Header-less fallback: first date-like cell, first positive money cell, rest = text."""
    payout_date: date | None = None
    amount_cents: int | None = None
    text_cells: list[str] = []
    for cell in cells:
        value = (cell or "").strip()
        if not value:
            continue
        if payout_date is None:
            payout_date = _parse_date(value)
            if payout_date is not None:
                continue
        if amount_cents is None:
            parsed = _parse_money(value)
            if parsed is not None:
                amount_cents = parsed
                continue
        text_cells.append(value)
    if payout_date is None or amount_cents is None or amount_cents <= 0:
        return None
    description = " ".join(text_cells)[:512]
    return BankCsvRow(
        row_index=line_number,
        payout_date=payout_date,
        amount_cents=amount_cents,
        currency=_currency_for("", description),
        reference="",
        description=description,
        is_vinted_candidate=_is_vinted_candidate(description, ""),
    )


__all__ = [
    "DEFAULT_CURRENCY",
    "MAX_CSV_CHARS",
    "VINTED_MARKERS",
    "BankCsvRow",
    "parse_bank_csv",
]
