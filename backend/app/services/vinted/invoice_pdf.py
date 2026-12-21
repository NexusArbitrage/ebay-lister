"""PDF documents for Vinted invoices and credit notes (reportlab platypus).

Rendered from the immutable snapshot on the ``vinted_invoices`` row — never from live
settings or live product data, footer note included — so a reprint months later produces
the same document. A credit note is its invoice's lines and totals negated and labelled
with the invoice it cancels.

The HMRC document carries **only** the seller, the buyer, the order reference, the goods
lines (with their VAT rate) and the net / VAT / gross totals plus the per-rate VAT
breakdown. Shipping and Buyer Protection fees are deliberately absent: they are Vinted's
charges, visible in the ``/vinted`` order drawer, not part of this invoice.

The document is issued under **UK VAT Cash Accounting**, so the tax point is the date the
payment (or refund) settled, not the day the document was printed. While
``tax_point_date`` is still ``NULL`` the meta block prints the cash-accounting wording
("On receipt of payment …" / "On refund / adjustment …"); once Phase 2 fills the column
the date is printed instead.

Streams are written uncompressed (``pageCompression=0``) so the bytes are greppable — the
tests assert the printed number, rate and totals appear verbatim — and ``invariant=1``
pins reportlab's document id and creation date so two renders of the same snapshot are
byte-identical.
"""

from __future__ import annotations

import io
from typing import TYPE_CHECKING, Any
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

if TYPE_CHECKING:
    from app.models.vinted import VintedInvoice

#: Page margins (mm) — a plain A4 business document.
PAGE_MARGIN_MM = 15.0

#: The tax-point wording printed while ``tax_point_date`` is ``NULL`` (UK VAT Cash Accounting).
TAX_POINT_INVOICE_TEXT = "On receipt of payment (UK VAT Cash Accounting)"
TAX_POINT_CREDIT_NOTE_TEXT = "On refund / adjustment (UK VAT Cash Accounting)"

INK = colors.HexColor("#0f172a")
MUTED = colors.HexColor("#64748b")
RULE = colors.HexColor("#cbd5e1")
BAND = colors.HexColor("#f1f5f9")

_TITLE = ParagraphStyle("title", fontName="Helvetica-Bold", fontSize=20, leading=24, textColor=INK)
_HEADING = ParagraphStyle(
    "heading", fontName="Helvetica-Bold", fontSize=9, leading=12, textColor=MUTED
)
_BODY = ParagraphStyle("body", fontName="Helvetica", fontSize=9, leading=12, textColor=INK)
_BODY_SMALL = ParagraphStyle(
    "bodySmall", fontName="Helvetica", fontSize=8, leading=10.5, textColor=MUTED
)
_BODY_BOLD = ParagraphStyle("bodyBold", parent=_BODY, fontName="Helvetica-Bold")
_BLOCK_NAME = ParagraphStyle("blockName", parent=_BODY, fontName="Helvetica-Bold")
_CELL = ParagraphStyle("cell", fontName="Helvetica", fontSize=8.5, leading=11, textColor=INK)
_MONEY = ParagraphStyle(
    "money", fontName="Helvetica", fontSize=8.5, leading=11, textColor=INK, alignment=2
)
_MONEY_BOLD = ParagraphStyle(
    "moneyBold", fontName="Helvetica-Bold", fontSize=9, leading=12, textColor=INK, alignment=2
)


def format_money(cents: int | None, currency: str) -> str:
    """``2253`` → ``"GBP 22.53"``; negative amounts keep their leading minus."""
    amount = int(cents or 0)
    sign = "-" if amount < 0 else ""
    return f"{sign}{currency} {abs(amount) / 100:,.2f}"


def _paragraph(text: object, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(str(text)), style)


def _address_lines(block: dict[str, Any], *, name_keys: tuple[str, ...]) -> list[str]:
    """The non-blank address lines of a snapshot block, in print order."""
    lines: list[str] = []
    for key in name_keys:
        value = str(block.get(key) or "").strip()
        if value and value not in lines:
            lines.append(value)
    for key in ("address_line1", "address_line2"):
        value = str(block.get(key) or "").strip()
        if value:
            lines.append(value)
    city = " ".join(
        part
        for part in (
            str(block.get("city") or "").strip(),
            str(block.get("postal_code") or "").strip(),
        )
        if part
    )
    if city:
        lines.append(city)
    country = str(block.get("country_code") or "").strip()
    if country:
        lines.append(country)
    return lines


def _seller_block(snapshot: dict[str, Any]) -> list[Paragraph]:
    lines = _address_lines(snapshot, name_keys=("legal_name", "trading_name"))
    if not lines:
        lines = ["Seller details not configured"]
    extras = [
        f"VAT no. {snapshot['vat_number']}" if snapshot.get("vat_number") else "",
        f"VAT place of registration: {snapshot['place_of_registration']}"
        if snapshot.get("place_of_registration")
        else "",
        f"Company no. {snapshot['company_number']}" if snapshot.get("company_number") else "",
        str(snapshot.get("email") or "").strip(),
        str(snapshot.get("phone") or "").strip(),
    ]
    paragraphs = [_paragraph(lines[0], _BLOCK_NAME)]
    paragraphs.extend(_paragraph(line, _BODY_SMALL) for line in lines[1:])
    paragraphs.extend(_paragraph(line, _BODY_SMALL) for line in extras if line)
    return paragraphs


def _buyer_block(snapshot: dict[str, Any]) -> list[Paragraph]:
    lines = _address_lines(snapshot, name_keys=("buyer_name", "buyer_login"))
    if not lines:
        lines = ["Buyer details not recorded"]
    paragraphs = [_paragraph(lines[0], _BLOCK_NAME)]
    paragraphs.extend(_paragraph(line, _BODY_SMALL) for line in lines[1:])
    order_ref = str(snapshot.get("dotb_order_id") or "").strip()
    if order_ref:
        paragraphs.append(_paragraph(f"Vinted order {order_ref}", _BODY_SMALL))
    order_date = str(snapshot.get("order_date") or "").strip()
    if order_date:
        paragraphs.append(_paragraph(f"Ordered {order_date[:10]}", _BODY_SMALL))
    return paragraphs


def _when(value: Any) -> str:
    """A snapshot timestamp as an ISO date (``2026-12-21``); anything else verbatim."""
    if value is None:
        return "—"
    if hasattr(value, "strftime"):
        return str(value.strftime("%Y-%m-%d"))
    return str(value)[:10]


def _is_credit_note(invoice: VintedInvoice) -> bool:
    """``True`` for a ``CREDIT_NOTE`` row (tolerates plain string values too)."""
    return str(invoice.doc_type).upper().endswith("CREDIT_NOTE")


def _meta_rows(
    invoice: VintedInvoice, related_invoice_number: str | None
) -> list[tuple[str, str]]:
    """The document-meta block printed beside the seller address."""
    credit_note = _is_credit_note(invoice)
    if invoice.tax_point_date is not None:
        tax_point = _when(invoice.tax_point_date)
    else:
        tax_point = TAX_POINT_CREDIT_NOTE_TEXT if credit_note else TAX_POINT_INVOICE_TEXT
    rows: list[tuple[str, str]] = [
        ("Document", invoice.doc_type.replace("_", " ").title()),
        ("Number", invoice.invoice_number),
        ("Credit note date" if credit_note else "Invoice date", _when(invoice.issued_at)),
        ("Tax point", tax_point),
        ("Currency", invoice.currency),
    ]
    if related_invoice_number:
        rows.append(("Credits invoice", related_invoice_number))
    return rows


def _meta_table(rows: list[tuple[str, str]]) -> Table:
    # The value column is wide enough for the Cash Accounting tax-point wording on one line.
    data = [[_paragraph(label, _HEADING), _paragraph(value, _BODY)] for label, value in rows]
    table = Table(data, colWidths=[32 * mm, 90 * mm], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 1.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
            ]
        )
    )
    return table


def _lines_table(lines: list[dict[str, Any]], currency: str) -> Table:
    """The goods table: description, quantity, VAT rate and the three money columns."""
    header = [
        _paragraph("Description", _HEADING),
        _paragraph("Qty", _HEADING),
        _paragraph("VAT rate", _HEADING),
        _paragraph("Net", _HEADING),
        _paragraph("VAT", _HEADING),
        _paragraph("Gross", _HEADING),
    ]
    data: list[list[Any]] = [header]
    for line in lines:
        description = str(line.get("title") or "Item")
        sku = str(line.get("sku") or "").strip()
        text = f"<b>{escape(description)}</b>"
        if sku:
            text += f"<br/>SKU {escape(sku)}"
        data.append(
            [
                Paragraph(text, _CELL),
                _paragraph(int(line.get("quantity") or 1), _CELL),
                _paragraph(f"{line.get('vat_rate', '0')}%", _CELL),
                _paragraph(format_money(line.get("net_cents"), currency), _MONEY),
                _paragraph(format_money(line.get("vat_cents"), currency), _MONEY),
                _paragraph(format_money(line.get("gross_cents"), currency), _MONEY),
            ]
        )
    table = Table(
        data,
        colWidths=[76 * mm, 12 * mm, 20 * mm, 24 * mm, 24 * mm, 24 * mm],
        repeatRows=1,
    )
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), BAND),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, RULE),
                ("LINEBELOW", (0, 1), (-1, -1), 0.25, RULE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (3, 1), (-1, -1), "RIGHT"),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return table


def _totals_table(invoice: VintedInvoice) -> Table:
    currency = invoice.currency
    data = [
        [
            _paragraph("Net total", _BODY),
            _paragraph(format_money(invoice.net_cents, currency), _MONEY),
        ],
        [
            _paragraph("VAT total", _BODY),
            _paragraph(format_money(invoice.vat_cents, currency), _MONEY),
        ],
        [
            _paragraph("Gross total", _BODY_BOLD),
            _paragraph(format_money(invoice.gross_cents, currency), _MONEY_BOLD),
        ],
    ]
    table = Table(data, colWidths=[45 * mm, 35 * mm], hAlign="RIGHT")
    table.setStyle(
        TableStyle(
            [
                ("LINEABOVE", (0, 0), (-1, 0), 0.5, RULE),
                ("LINEABOVE", (0, 2), (-1, 2), 0.5, RULE),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ]
        )
    )
    return table


def _breakdown_table(invoice: VintedInvoice) -> Table:
    """The per-rate VAT breakdown HMRC expects beside a mixed-rate document."""
    currency = invoice.currency
    data: list[list[Any]] = [
        [
            _paragraph("Rate", _HEADING),
            _paragraph("Treatment", _HEADING),
            _paragraph("Net", _HEADING),
            _paragraph("VAT", _HEADING),
            _paragraph("Gross", _HEADING),
        ]
    ]
    for row in invoice.vat_breakdown or []:
        data.append(
            [
                _paragraph(f"{row.get('vat_rate', '0')}%", _CELL),
                _paragraph(str(row.get("vat_treatment") or "STANDARD").title(), _CELL),
                _paragraph(format_money(row.get("net_cents"), currency), _MONEY),
                _paragraph(format_money(row.get("vat_cents"), currency), _MONEY),
                _paragraph(format_money(row.get("gross_cents"), currency), _MONEY),
            ]
        )
    table = Table(data, colWidths=[20 * mm, 40 * mm, 45 * mm, 45 * mm, 45 * mm], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), BAND),
                ("LINEBELOW", (0, 0), (-1, 0), 0.5, RULE),
                ("LINEBELOW", (0, 1), (-1, -1), 0.25, RULE),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
            ]
        )
    )
    return table


def _party_table(seller: list[Paragraph], buyer: list[Paragraph]) -> Table:
    """Seller on the left, buyer on the right, each under its own heading."""
    data = [
        [_paragraph("From", _HEADING), _paragraph("To", _HEADING)],
        [seller, buyer],
    ]
    table = Table(data, colWidths=[90 * mm, 80 * mm], hAlign="LEFT")
    table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 2),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    return table


def render_invoice_pdf(
    invoice: VintedInvoice,
    *,
    related_invoice_number: str | None = None,
) -> bytes:
    """Render one invoice or credit note to PDF bytes from its stored snapshot.

    The footer note comes from ``invoice.notes`` (frozen at issue time), never from the
    current settings; ``invariant=1`` makes two renders of the same row byte-identical.
    """
    seller_snapshot = dict(invoice.seller_snapshot or {})
    buyer_snapshot = dict(invoice.buyer_snapshot or {})
    currency = invoice.currency or "GBP"
    is_credit_note = _is_credit_note(invoice)
    title = "CREDIT NOTE" if is_credit_note else "INVOICE"

    buffer = io.BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=PAGE_MARGIN_MM * mm,
        rightMargin=PAGE_MARGIN_MM * mm,
        topMargin=PAGE_MARGIN_MM * mm,
        bottomMargin=PAGE_MARGIN_MM * mm,
        title=f"{title.title()} {invoice.invoice_number}",
        author=str(seller_snapshot.get("legal_name") or seller_snapshot.get("trading_name") or ""),
        subject=f"Vinted {title.lower()} {invoice.invoice_number}",
        pageCompression=0,
        invariant=1,
    )

    story: list[Any] = [
        Paragraph(title, _TITLE),
        Spacer(1, 2 * mm),
    ]
    if is_credit_note and related_invoice_number:
        story.append(
            _paragraph(f"Credit note against invoice {related_invoice_number}", _BODY)
        )
        story.append(Spacer(1, 2 * mm))
    story.append(_meta_table(_meta_rows(invoice, related_invoice_number)))
    story.append(Spacer(1, 4 * mm))
    story.append(_party_table(_seller_block(seller_snapshot), _buyer_block(buyer_snapshot)))
    story.append(Spacer(1, 5 * mm))
    story.append(_lines_table(list(invoice.lines or []), currency))
    story.append(Spacer(1, 3 * mm))
    story.append(_totals_table(invoice))
    story.append(Spacer(1, 6 * mm))
    story.append(Paragraph("VAT breakdown", _BODY_BOLD))
    story.append(Spacer(1, 1.5 * mm))
    story.append(_breakdown_table(invoice))
    note_text = (invoice.notes or "").strip()
    if note_text:
        story.append(Spacer(1, 5 * mm))
        story.append(_paragraph(note_text, _BODY_SMALL))

    document.build(story)
    return buffer.getvalue()


def invoice_filename(invoice: VintedInvoice) -> str:
    """The download filename for one document (``VIN-0001.pdf`` / ``VCN-0001.pdf``)."""
    safe = "".join(ch for ch in invoice.invoice_number if ch.isalnum() or ch in "-_") or "document"
    return f"{safe}.pdf"


__all__ = [
    "TAX_POINT_CREDIT_NOTE_TEXT",
    "TAX_POINT_INVOICE_TEXT",
    "format_money",
    "invoice_filename",
    "render_invoice_pdf",
]


