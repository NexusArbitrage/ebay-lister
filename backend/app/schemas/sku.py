"""Request/response models for the SKU label module (API surface §4.2)."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.config import Settings, get_settings
from app.core.paths import get_data_paths
from app.db.enums import ProductStatus, SkuStatus
from app.models.sku import Sku, SkuBatch
from app.schemas.common import UtcDatetime
from app.services import label_service, sku_service


class LayoutPresetInfo(BaseModel):
    """One printable layout, as offered in the UI dropdown."""

    key: str
    name: str
    description: str
    page: str
    page_width_mm: float
    page_height_mm: float
    columns: int
    rows: int
    per_page: int
    cell_width_mm: float
    cell_height_mm: float
    is_default: bool


class LayoutsResponse(BaseModel):
    default: str
    items: list[LayoutPresetInfo]


class SkuBatchCreate(BaseModel):
    """Payload for ``POST /api/v1/skus/batches``."""

    count: int = Field(
        30, ge=sku_service.MIN_COUNT, le=sku_service.MAX_COUNT, description="Labels to issue"
    )
    prefix: str | None = Field(None, min_length=1, max_length=sku_service.MAX_PREFIX_LENGTH)
    separator: str | None = Field(None, max_length=sku_service.MAX_SEPARATOR_LENGTH)
    padding: int | None = Field(None, ge=sku_service.MIN_PADDING, le=sku_service.MAX_PADDING)
    layout: str | None = Field(None, max_length=32)
    qr_size_mm: int | None = Field(
        None, ge=sku_service.MIN_QR_SIZE_MM, le=sku_service.MAX_QR_SIZE_MM
    )
    include_text: bool = True
    label: str | None = Field(None, max_length=120)


class SkuLabelItem(BaseModel):
    """One code to print on demand, and how many copies of it."""

    model_config = ConfigDict(extra="forbid")

    sku_code: str = Field(min_length=1, max_length=sku_service.MAX_CODE_LENGTH)
    copies: int = Field(1, ge=1, le=sku_service.MAX_LABEL_COPIES)

    @field_validator("sku_code")
    @classmethod
    def _normalise_code(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if not cleaned:
            raise ValueError("Send a SKU code to print.")
        return cleaned


class SkuLabelPrintRequest(BaseModel):
    """Payload for ``POST /api/v1/skus/labels.pdf`` — existing codes, on demand.

    Codes are never minted here: each entry must already exist, and copies use ``copies``
    (a repeated code is a ``422`` so a sheet cannot silently double).
    """

    model_config = ConfigDict(extra="forbid")

    items: list[SkuLabelItem] = Field(
        min_length=1, max_length=sku_service.MAX_LABEL_ITEMS, description="Codes in sheet order"
    )
    layout: str | None = Field(None, max_length=32)
    qr_size_mm: int | None = Field(
        None, ge=sku_service.MIN_QR_SIZE_MM, le=sku_service.MAX_QR_SIZE_MM
    )
    include_text: bool = True

    @model_validator(mode="after")
    def _check_items(self) -> SkuLabelPrintRequest:
        seen: set[str] = set()
        duplicates: set[str] = set()
        for item in self.items:
            if item.sku_code in seen:
                duplicates.add(item.sku_code)
            seen.add(item.sku_code)
        if duplicates:
            raise ValueError(
                "Each SKU code may appear once — use `copies` instead of repeating it. "
                f"Repeated: {', '.join(sorted(duplicates))}"
            )
        total = sum(item.copies for item in self.items)
        if total > sku_service.MAX_LABELS_PER_REQUEST:
            raise ValueError(
                f"One PDF may carry at most {sku_service.MAX_LABELS_PER_REQUEST} labels "
                f"(asked for {total})."
            )
        return self


class SkuRead(BaseModel):
    """A single SKU code."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    code: str
    prefix: str
    sequence_number: int
    status: SkuStatus
    batch_id: int | None
    created_at: UtcDatetime
    assigned_at: UtcDatetime | None = None
    voided_at: UtcDatetime | None = None


class SkuProductSummary(BaseModel):
    """The product a SKU has been bound to (Step 3 creates these)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    status: ProductStatus
    title: str | None = None
    storage_bin: str | None = None


class SkuDetail(SkuRead):
    product: SkuProductSummary | None = None


class SkuBatchRead(BaseModel):
    """A label batch with its derived range, counters and PDF state."""

    id: int
    label: str | None
    prefix: str
    separator: str
    start_number: int
    count: int
    padding: int
    layout: str
    layout_name: str
    qr_size_mm: int
    include_text: bool
    created_at: UtcDatetime
    first_code: str
    last_code: str
    generated: int
    assigned: int
    voided: int
    page_count: int
    pdf_path: str | None
    pdf_available: bool

    @classmethod
    def from_batch(cls, batch: SkuBatch, skus: Sequence[Sku] | None = None) -> SkuBatchRead:
        rows = list(batch.skus if skus is None else skus)
        counts = sku_service.status_counts(rows)
        preset = label_service.get_preset(batch.layout)

        pdf_available = False
        if batch.pdf_path:
            pdf_available = (get_data_paths().labels / batch.pdf_path).exists()

        return cls(
            id=batch.id,
            label=batch.label,
            prefix=batch.prefix,
            separator=batch.separator,
            start_number=batch.start_number,
            count=batch.count,
            padding=batch.padding,
            layout=batch.layout,
            layout_name=preset.name,
            qr_size_mm=batch.qr_size_mm,
            include_text=batch.include_text,
            created_at=batch.created_at,
            first_code=sku_service.format_code(
                batch.prefix, batch.separator, batch.start_number, batch.padding
            ),
            last_code=sku_service.format_code(
                batch.prefix,
                batch.separator,
                batch.start_number + batch.count - 1,
                batch.padding,
            ),
            generated=counts[SkuStatus.GENERATED],
            assigned=counts[SkuStatus.ASSIGNED],
            voided=counts[SkuStatus.VOID],
            page_count=sku_service.batch_page_count(batch.count, batch.layout),
            pdf_path=batch.pdf_path,
            pdf_available=pdf_available,
        )


class SkuBatchDetail(SkuBatchRead):
    skus: list[SkuRead] = Field(default_factory=list)

    @classmethod
    def from_batch(cls, batch: SkuBatch, skus: Sequence[Sku] | None = None) -> SkuBatchDetail:
        rows = sorted(batch.skus if skus is None else skus, key=lambda sku: sku.sequence_number)
        base = SkuBatchRead.from_batch(batch, rows)
        return cls(**base.model_dump(), skus=[SkuRead.model_validate(row) for row in rows])


class SkuBatchPage(BaseModel):
    items: list[SkuBatchRead]
    total: int
    page: int
    page_size: int


class SkuPage(BaseModel):
    items: list[SkuRead]
    total: int
    page: int
    page_size: int


class SkuBatchVoidResponse(BaseModel):
    batch_id: int
    count: int
    voided: list[str]


def build_layouts_response(settings: Settings | None = None) -> LayoutsResponse:
    """Preset list plus which key the environment defaults to."""
    resolved = settings or get_settings()
    items: list[LayoutPresetInfo] = []
    for preset in label_service.LAYOUT_PRESETS.values():
        cell_width_mm, cell_height_mm = preset.effective_cell_mm
        items.append(
            LayoutPresetInfo(
                key=preset.key,
                name=preset.name,
                description=preset.description,
                page=preset.page,
                page_width_mm=round(preset.page_width_mm, 1),
                page_height_mm=round(preset.page_height_mm, 1),
                columns=preset.columns,
                rows=preset.rows,
                per_page=preset.per_page,
                cell_width_mm=round(cell_width_mm, 2),
                cell_height_mm=round(cell_height_mm, 2),
                is_default=preset.key == resolved.label_layout,
            )
        )
    return LayoutsResponse(default=resolved.label_layout, items=items)
