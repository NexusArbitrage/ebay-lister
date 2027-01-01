"""Printable QR label sheets built with reportlab.

A "layout preset" describes where the label cells sit on a page. Physical label stock is
positioned to the millimetre, so each preset carries the real page, grid, cell size and
margins. Cell sizes are *clamped to the page*: if a nominal cell would overflow (or a
printer cannot reach the page edge), the rendered cell shrinks instead of drawing outside
the page.

Two families are supported:

* **sheet** presets (Avery 5160/5163, A4 grids) — many cells per page, QR + printed code
  centred in each cell;
* **thermal** presets — one label per page for a roll printer (50 × 25 mm).

Batch PDFs are cached on disk and referenced by ``sku_batches.pdf_path``; regenerating is
explicit (``force=True``) because the file is what gets printed.
"""

from __future__ import annotations

import io
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas

from app.core.exceptions import ValidationAppError
from app.core.paths import DataPaths, get_data_paths
from app.db.base import utcnow
from app.services.qr_service import PRINT_BORDER, encode_qr_png

if TYPE_CHECKING:
    from app.models.sku import Sku, SkuBatch

#: Text rendering for the human-readable code under each QR.
TEXT_FONT = "Helvetica-Bold"
TEXT_SIZE_POINTS = 9.0
MIN_TEXT_POINTS = 5.0
#: Vertical space reserved for the code (mm) and the gap between QR and text (mm).
TEXT_BLOCK_MM = 4.0
TEXT_GAP_MM = 0.6
#: Inner padding of a cell (mm), shrunk for very small thermal labels.
CELL_PADDING_MM = 1.0
MIN_CELL_PADDING_MM = 0.4
#: Never render a QR smaller than this (mm) — below it a phone camera struggles.
MIN_QR_MM = 6.0
#: Hard ceiling on labels in one PDF, so an on-demand print can never tie up the renderer
#: (mirrors ``sku_service.MAX_LABELS_PER_REQUEST``, which rejects the request before this).
MAX_LABELS_PER_PDF = 500


@dataclass(frozen=True, slots=True)
class LayoutPreset:
    """One printable label layout."""

    key: str
    name: str
    description: str
    page: str
    page_width_mm: float
    page_height_mm: float
    columns: int
    rows: int
    cell_width_mm: float
    cell_height_mm: float
    margin_left_mm: float
    margin_top_mm: float
    gap_x_mm: float = 0.0
    gap_y_mm: float = 0.0
    single_label: bool = False

    @property
    def per_page(self) -> int:
        """Labels per page (thermal rolls hold exactly one)."""
        return 1 if self.single_label else self.columns * self.rows

    @property
    def page_size_points(self) -> tuple[float, float]:
        return (self.page_width_mm * mm, self.page_height_mm * mm)

    @property
    def effective_cell_mm(self) -> tuple[float, float]:
        """Rendered cell size: the nominal size, clamped so it always fits the page."""
        available_width = (
            self.page_width_mm - 2 * self.margin_left_mm - (self.columns - 1) * self.gap_x_mm
        )
        available_height = (
            self.page_height_mm - 2 * self.margin_top_mm - (self.rows - 1) * self.gap_y_mm
        )
        return (
            min(self.cell_width_mm, available_width / self.columns),
            min(self.cell_height_mm, available_height / self.rows),
        )

    def cell_origins(self) -> list[tuple[float, float]]:
        """Bottom-left corner of every cell in reading order (reportlab units: mm)."""
        cell_width, cell_height = self.effective_cell_mm
        origins: list[tuple[float, float]] = []
        for row in range(self.rows):
            for column in range(self.columns):
                x = self.margin_left_mm + column * (cell_width + self.gap_x_mm)
                y = (
                    self.page_height_mm
                    - self.margin_top_mm
                    - (row + 1) * cell_height
                    - row * self.gap_y_mm
                )
                origins.append((x, y))
        return origins


#: Registry keyed by the value stored in ``sku_batches.layout`` (plan §10.5).
LAYOUT_PRESETS: dict[str, LayoutPreset] = {
    "avery_5160": LayoutPreset(
        key="avery_5160",
        name="Avery 5160 — US Letter, 3 × 10",
        description="30 address labels per Letter sheet (2.625 × 1 in). The default preset.",
        page="letter",
        page_width_mm=215.9,
        page_height_mm=279.4,
        columns=3,
        rows=10,
        cell_width_mm=66.675,
        cell_height_mm=25.4,
        margin_left_mm=4.7625,
        margin_top_mm=12.7,
        gap_x_mm=3.175,
    ),
    "avery_5163": LayoutPreset(
        key="avery_5163",
        name="Avery 5163 — US Letter, 2 × 5",
        description="10 large, scan-friendly labels per Letter sheet (4 × 2 in).",
        page="letter",
        page_width_mm=215.9,
        page_height_mm=279.4,
        columns=2,
        rows=5,
        cell_width_mm=101.6,
        cell_height_mm=50.8,
        margin_left_mm=4.7625,
        margin_top_mm=12.7,
        gap_x_mm=3.175,
    ),
    "a4_3x8": LayoutPreset(
        key="a4_3x8",
        name="A4 sheet — 3 × 8",
        description="24 labels per A4 sheet (63.5 mm wide cells) for European label stock.",
        page="a4",
        page_width_mm=210.0,
        page_height_mm=297.0,
        columns=3,
        rows=8,
        cell_width_mm=63.5,
        cell_height_mm=37.1,
        margin_left_mm=9.75,
        margin_top_mm=4.0,
    ),
    "thermal_50x25": LayoutPreset(
        key="thermal_50x25",
        name="Thermal roll — 50 × 25 mm",
        description="One label per page for a 50 × 25 mm direct-thermal label printer.",
        page="thermal",
        page_width_mm=50.0,
        page_height_mm=25.0,
        columns=1,
        rows=1,
        cell_width_mm=50.0,
        cell_height_mm=25.0,
        margin_left_mm=0.0,
        margin_top_mm=0.0,
        single_label=True,
    ),
}

#: Preset used when a batch does not specify one.
DEFAULT_LAYOUT = "avery_5160"


def get_preset(layout: str) -> LayoutPreset:
    """Look up a layout preset, raising a validation error for unknown keys."""
    try:
        return LAYOUT_PRESETS[layout]
    except KeyError:
        raise ValidationAppError(
            f"Unknown label layout {layout!r}.",
            details={"layout": f"must be one of: {', '.join(sorted(LAYOUT_PRESETS))}"},
        ) from None


def page_count(layout: str, label_count: int) -> int:
    """Number of PDF pages needed for ``label_count`` labels on ``layout``."""
    preset = get_preset(layout)
    return max(1, math.ceil(max(label_count, 1) / preset.per_page))


# ----------------------------------------------------------------------------- rendering


def _draw_label(
    c: canvas.Canvas,
    *,
    x_mm: float,
    y_mm: float,
    cell_width_mm: float,
    cell_height_mm: float,
    code: str,
    qr_size_mm: float,
    include_text: bool,
) -> None:
    """Draw one label: a QR centred in the cell with the code printed underneath."""
    padding = CELL_PADDING_MM if min(cell_width_mm, cell_height_mm) > 12 else MIN_CELL_PADDING_MM
    text_block = TEXT_BLOCK_MM if include_text else 0.0
    gap = TEXT_GAP_MM if include_text else 0.0

    available_width = max(cell_width_mm - 2 * padding, 1.0)
    available_height = max(cell_height_mm - 2 * padding - text_block - gap, 1.0)

    # Honour the requested QR size but never overflow the cell; keep a usable floor.
    qr_mm = min(float(qr_size_mm), available_width, available_height)
    qr_mm = max(qr_mm, min(MIN_QR_MM, available_width, available_height))

    content_height = qr_mm + gap + text_block
    bottom_mm = y_mm + max((cell_height_mm - content_height) / 2, 0.0)
    qr_bottom_mm = bottom_mm + text_block + gap

    c.drawImage(
        ImageReader(io.BytesIO(encode_qr_png(code, border=PRINT_BORDER))),
        (x_mm + (cell_width_mm - qr_mm) / 2) * mm,
        qr_bottom_mm * mm,
        width=qr_mm * mm,
        height=qr_mm * mm,
        preserveAspectRatio=False,
    )

    if not include_text:
        return

    size = min(TEXT_SIZE_POINTS, max(MIN_TEXT_POINTS, qr_mm * 0.45))
    max_width_points = available_width * mm
    while size > MIN_TEXT_POINTS and c.stringWidth(code, TEXT_FONT, size) > max_width_points:
        size -= 0.5

    c.setFont(TEXT_FONT, size)
    c.drawCentredString(
        (x_mm + cell_width_mm / 2) * mm,
        (bottom_mm + MIN_CELL_PADDING_MM / 2) * mm,
        code,
    )


def pdf_filename(batch: SkuBatch) -> str:
    """Stable, human-identifiable file name for a batch's sheet."""
    stamp = batch.created_at or utcnow()
    return f"batch-{stamp:%Y-%m-%d}-{batch.id:03d}.pdf"


def _render_sheet(
    codes: Sequence[str],
    preset: LayoutPreset,
    *,
    qr_size_mm: float,
    include_text: bool,
    title: str,
    subject: str,
) -> bytes:
    """Draw ``codes`` onto ``preset``'s grid and return the PDF bytes.

    The order is the caller's (a code may repeat, so its copies sit next to each other) —
    nothing is sorted here. An empty list still renders one page carrying a note, so a
    download can never hand back a file with no pages at all.
    """
    if len(codes) > MAX_LABELS_PER_PDF:
        raise ValidationAppError(
            f"One PDF may carry at most {MAX_LABELS_PER_PDF} labels.",
            details={"labels": f"must be at most {MAX_LABELS_PER_PDF}"},
        )

    origins = preset.cell_origins()
    cell_width_mm, cell_height_mm = preset.effective_cell_mm

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=preset.page_size_points, pageCompression=0)
    pdf.setTitle(title)
    pdf.setAuthor("ebay-lister")
    pdf.setSubject(subject)

    for index, code in enumerate(codes):
        slot = index % preset.per_page
        if slot == 0 and index > 0:
            pdf.showPage()
        x_mm, y_mm = origins[slot]
        _draw_label(
            pdf,
            x_mm=x_mm,
            y_mm=y_mm,
            cell_width_mm=cell_width_mm,
            cell_height_mm=cell_height_mm,
            code=code,
            qr_size_mm=qr_size_mm,
            include_text=include_text,
        )

    if not codes:
        pdf.setFont(TEXT_FONT, 10)
        pdf.drawString(10 * mm, 10 * mm, "No SKUs in this batch.")

    pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def generate_batch_pdf(
    batch: SkuBatch,
    skus: Sequence[Sku],
    *,
    force: bool = False,
    paths: DataPaths | None = None,
) -> Path:
    """Render (or reuse) the label sheet for ``batch`` and return its path.

    The returned path is cached by writing ``batch.pdf_path``; the caller commits the
    session so the download endpoint can stream it without rebuilding the PDF.
    """
    resolved_paths = paths or get_data_paths()
    resolved_paths.labels.mkdir(parents=True, exist_ok=True)

    filename = batch.pdf_path or pdf_filename(batch)
    target = resolved_paths.labels / filename
    if not force and batch.pdf_path and target.exists():
        return target

    preset = get_preset(batch.layout)
    ordered = sorted(skus, key=lambda sku: sku.sequence_number)
    target.write_bytes(
        _render_sheet(
            [sku.code for sku in ordered],
            preset,
            qr_size_mm=batch.qr_size_mm,
            include_text=batch.include_text,
            title=(
                f"{batch.prefix} labels {batch.start_number}"
                f"-{batch.start_number + batch.count - 1} ({preset.key})"
            ),
            subject=f"QR SKU label sheet - {preset.name}",
        )
    )

    batch.pdf_path = filename
    return target


def render_labels_pdf(
    codes: Sequence[str],
    *,
    layout: str = DEFAULT_LAYOUT,
    qr_size_mm: float = 25.0,
    include_text: bool = True,
    title: str | None = None,
) -> bytes:
    """Render an on-demand sheet for an explicit list of codes and return the PDF bytes.

    ``codes`` is what gets printed, verbatim: copies are already expanded by the caller and
    the order is the order on the sheet. Nothing is cached (no batch row is touched) and no
    SKU is minted — this is a reprint of codes that already exist.
    """
    preset = get_preset(layout)
    label_count = len(codes)
    return _render_sheet(
        codes,
        preset,
        qr_size_mm=qr_size_mm,
        include_text=include_text,
        title=title or f"{label_count} label{'s' if label_count != 1 else ''} ({preset.key})",
        subject=f"QR SKU labels - {preset.name}",
    )


def generate_single_label_pdf(
    sku: Sku, qr_size_mm: float = 20.0, *, include_text: bool = True, copies: int = 1
) -> bytes:
    """Render one label on its own tiny page, ``copies`` times, and return the PDF bytes.

    A roll printer feeds one label per page, so ``copies`` repeats the same sized page —
    three copies really are three labels, not three cells on a sheet.
    """
    if copies < 1 or copies > MAX_LABELS_PER_PDF:
        raise ValidationAppError(
            f"Copies must be between 1 and {MAX_LABELS_PER_PDF}.",
            details={"copies": f"must be between 1 and {MAX_LABELS_PER_PDF}"},
        )

    width_mm = max(45.0, float(qr_size_mm) + 14.0)
    height_mm = float(qr_size_mm) + (12.0 if include_text else 8.0)

    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=(width_mm * mm, height_mm * mm), pageCompression=0)
    pdf.setTitle(f"{sku.code} label")
    pdf.setAuthor("ebay-lister")
    for _ in range(copies):
        _draw_label(
            pdf,
            x_mm=0.0,
            y_mm=0.0,
            cell_width_mm=width_mm,
            cell_height_mm=height_mm,
            code=sku.code,
            qr_size_mm=qr_size_mm,
            include_text=include_text,
        )
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()
