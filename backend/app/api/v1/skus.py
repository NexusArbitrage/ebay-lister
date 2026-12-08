"""SKU label endpoints — Module 1 (PLAN.md §4.2).

Everything here is strictly local: counter allocation, QR encoding and PDF rendering.
No eBay, Gemini or R2 client is touched, so the label workflow works offline.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Response, status
from fastapi.responses import FileResponse

from app.api.deps import DbSession, SettingsDep
from app.db.enums import SkuStatus
from app.schemas.sku import (
    LayoutsResponse,
    SkuBatchCreate,
    SkuBatchDetail,
    SkuBatchPage,
    SkuBatchRead,
    SkuBatchVoidResponse,
    SkuDetail,
    SkuPage,
    SkuProductSummary,
    SkuRead,
    build_layouts_response,
)
from app.services import label_service, sku_service

router = APIRouter(prefix="/skus", tags=["skus"])

PDF_RESPONSES: dict[int | str, dict[str, object]] = {
    200: {
        "content": {"application/pdf": {}},
        "description": "A generated label PDF (sheet or single label).",
    }
}


@router.get(
    "/layouts",
    response_model=LayoutsResponse,
    summary="Available label layout presets",
)
def list_layouts(settings: SettingsDep) -> LayoutsResponse:
    """Presets for the UI dropdown, with the environment default flagged."""
    return build_layouts_response(settings)


@router.post(
    "/batches",
    response_model=SkuBatchDetail,
    status_code=status.HTTP_201_CREATED,
    summary="Create a SKU batch and issue its codes",
)
def create_batch(payload: SkuBatchCreate, db: DbSession, settings: SettingsDep) -> SkuBatchDetail:
    """Allocate ``count`` codes atomically and persist the batch.

    Reusing the default prefix continues the existing sequence; a new prefix creates its
    own counter starting at 1.
    """
    batch = sku_service.create_batch(
        db,
        count=payload.count,
        prefix=payload.prefix,
        separator=payload.separator,
        padding=payload.padding,
        layout=payload.layout,
        qr_size_mm=payload.qr_size_mm,
        include_text=payload.include_text,
        label=payload.label,
        settings=settings,
    )
    batch_id = batch.id
    db.commit()
    return SkuBatchDetail.from_batch(sku_service.get_batch(db, batch_id))


@router.get("/batches", response_model=SkuBatchPage, summary="List label batches")
def list_batches(
    db: DbSession,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=sku_service.MAX_PAGE_SIZE),
) -> SkuBatchPage:
    """Newest-first page of batches with per-status counters and PDF state."""
    batches, total = sku_service.list_batches(db, page=page, page_size=page_size)
    return SkuBatchPage(
        items=[SkuBatchRead.from_batch(batch) for batch in batches],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/batches/{batch_id}",
    response_model=SkuBatchDetail,
    summary="Batch detail with its SKUs",
)
def get_batch(batch_id: int, db: DbSession) -> SkuBatchDetail:
    return SkuBatchDetail.from_batch(sku_service.get_batch(db, batch_id))


@router.get(
    "/batches/{batch_id}/label-sheet.pdf",
    response_class=FileResponse,
    responses=PDF_RESPONSES,
    summary="Download the label sheet PDF",
)
def download_label_sheet(batch_id: int, db: DbSession) -> FileResponse:
    """Stream the batch PDF, rendering it on first download and reusing ``pdf_path``."""
    batch = sku_service.get_batch(db, batch_id)
    path = label_service.generate_batch_pdf(batch, list(batch.skus))
    db.commit()  # persists pdf_path on the first render
    return FileResponse(
        path,
        media_type="application/pdf",
        filename=path.name,
        headers={"Cache-Control": "no-cache"},
    )


@router.post(
    "/batches/{batch_id}/regenerate",
    response_model=SkuBatchDetail,
    summary="Force a PDF rebuild for a batch",
)
def regenerate_label_sheet(batch_id: int, db: DbSession) -> SkuBatchDetail:
    """Rebuild the PDF even though a cached file exists (layout/QR size changes)."""
    batch = sku_service.get_batch(db, batch_id)
    label_service.generate_batch_pdf(batch, list(batch.skus), force=True)
    db.commit()
    return SkuBatchDetail.from_batch(sku_service.get_batch(db, batch_id))


@router.post(
    "/batches/{batch_id}/void-unassigned",
    response_model=SkuBatchVoidResponse,
    summary="Void the remaining unused codes in a batch",
)
def void_unassigned(batch_id: int, db: DbSession) -> SkuBatchVoidResponse:
    """Void every ``GENERATED`` code of the batch. Numbers are never recycled."""
    voided = sku_service.void_unassigned_in_batch(db, batch_id)
    codes = [sku.code for sku in voided]
    db.commit()
    return SkuBatchVoidResponse(batch_id=batch_id, count=len(codes), voided=codes)


@router.get("", response_model=SkuPage, summary="List / filter SKU codes")
def list_skus(
    db: DbSession,
    status_filter: Annotated[SkuStatus | None, Query(alias="status")] = None,
    q: str | None = Query(None, max_length=64, description="Code or prefix substring"),
    batch_id: int | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=sku_service.MAX_PAGE_SIZE),
) -> SkuPage:
    """Newest-first page of SKUs, filterable by status, text query or batch."""
    skus, total = sku_service.list_skus(
        db,
        status=status_filter,
        q=q,
        batch_id=batch_id,
        page=page,
        page_size=page_size,
    )
    return SkuPage(
        items=[SkuRead.model_validate(sku) for sku in skus],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/{code}", response_model=SkuDetail, summary="Single SKU with its product")
def get_sku(code: str, db: DbSession) -> SkuDetail:
    sku = sku_service.get_sku(db, code)
    base = SkuRead.model_validate(sku)
    return SkuDetail(
        **base.model_dump(),
        product=(
            SkuProductSummary.model_validate(sku.product) if sku.product is not None else None
        ),
    )


@router.get(
    "/{code}/label.pdf",
    response_class=Response,
    responses=PDF_RESPONSES,
    summary="Download a single-label PDF",
)
def download_single_label(
    code: str,
    db: DbSession,
    qr_size_mm: int = Query(20, ge=10, le=sku_service.MAX_QR_SIZE_MM),
    include_text: bool = Query(True),
) -> Response:
    """A one-label page, sized to the label (handy for reprints from the shelf)."""
    sku = sku_service.get_sku(db, code)
    pdf_bytes = label_service.generate_single_label_pdf(
        sku, qr_size_mm=qr_size_mm, include_text=include_text
    )
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'inline; filename="{sku.code}-label.pdf"',
            "Cache-Control": "no-cache",
        },
    )


@router.post("/{code}/void", response_model=SkuRead, summary="Void an unused SKU")
def void_sku(code: str, db: DbSession) -> SkuRead:
    """Void a ``GENERATED`` code. A code already assigned to a product is a ``409``."""
    sku = sku_service.void_sku(db, code)
    db.commit()
    return SkuRead.model_validate(sku)
