"""Ingestion schemas — scan requests, run history and watcher status (§4.3)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.db.enums import IngestionStatus, IngestionTrigger
from app.models.ingestion import IngestionRun
from app.schemas.common import UtcDatetime
from app.schemas.photo import PhotoRead
from app.services.ingest_service import AllowOrphanResult, RunFileResolution, ScanResult

if TYPE_CHECKING:  # pragma: no cover - typing only
    from app.workers.watcher import WatcherStatus


class IngestionCounts(BaseModel):
    """The counters shown on every run row."""

    files_seen: int = 0
    files_processed: int = 0
    photos_linked: int = 0
    photos_orphaned: int = 0
    products_created: int = 0
    duplicates_skipped: int = 0
    error_count: int = 0

    @classmethod
    def from_run(cls, run: IngestionRun) -> IngestionCounts:
        return cls(
            files_seen=run.files_seen,
            files_processed=run.files_processed,
            photos_linked=run.photos_linked,
            photos_orphaned=run.photos_orphaned,
            products_created=run.products_created,
            duplicates_skipped=run.duplicates_skipped,
            error_count=run.error_count,
        )

    @classmethod
    def from_result(cls, result: ScanResult) -> IngestionCounts:
        counts = result.counts
        return cls(
            files_seen=counts.files_seen,
            files_processed=counts.files_processed,
            photos_linked=counts.photos_linked,
            photos_orphaned=counts.photos_orphaned,
            products_created=counts.products_created,
            duplicates_skipped=counts.duplicates_skipped,
            error_count=counts.error_count,
        )


class IngestionDetailItem(BaseModel):
    """One line of the per-file audit trail stored in ``IngestionRun.details``."""

    model_config = ConfigDict(extra="allow")

    file: str
    action: str
    captured_at: str | None = None
    captured_at_source: str | None = None
    qr_code: str | None = None
    message: str | None = None
    photo_id: int | None = None
    product_id: int | None = None
    sort_index: int | None = None
    status: str | None = None
    is_primary: bool | None = None


class IngestionDetails(BaseModel):
    """Wrapper so the JSON column always has a stable ``items`` key."""

    items: list[IngestionDetailItem] = Field(default_factory=list)


class IngestionRunRead(BaseModel):
    """One persisted ingestion run."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    trigger: IngestionTrigger
    status: IngestionStatus
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None
    files_seen: int
    files_processed: int
    photos_linked: int
    photos_orphaned: int
    products_created: int
    duplicates_skipped: int
    error_count: int
    last_error: str | None = None
    details: IngestionDetails | None = None


class IngestionRunPage(BaseModel):
    items: list[IngestionRunRead]
    total: int
    page: int
    page_size: int


def _as_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


class IngestionRunFileRead(BaseModel):
    """One audit entry of a run, with a ``duplicate`` line matched against ``photos`` live.

    The stored trail never named the row a duplicate collided with (older runs only carry the
    inbox filename), so every ``matched_*`` field here is resolved at read time. The action
    fields (``can_allow_orphan``, ``requires_archive_confirmation``, ``reason``) are what the
    Files view uses to render — and disable — the "Allow to orphans" button.
    """

    index: int
    file: str
    action: str
    message: str | None = None
    captured_at: str | None = None
    captured_at_source: str | None = None
    qr_code: str | None = None
    photo_id: int | None = None
    product_id: int | None = None
    sort_index: int | None = None
    status: str | None = None

    sha256: str | None = None
    matched_photo_id: int | None = None
    matched_thumbnail_url: str | None = None
    matched_image_url: str | None = None
    matched_product_id: int | None = None
    matched_sku_code: str | None = None
    matched_photo_status: str | None = None
    matched_product_status: str | None = None
    #: ``SKU-0075 · EXCLUDED · DRAFT`` — what the duplicate collides with, at a glance.
    matched_label: str | None = None
    #: ``photo 3 of 4`` while it is still one of the product's listing photos.
    matched_slot: str | None = None
    #: ``archive`` | ``inbox`` | ``missing`` — where a move would take the bytes from.
    source: str | None = None
    already_orphaned: bool = False
    can_allow_orphan: bool = False
    requires_archive_confirmation: bool = False
    reason: str | None = None

    @classmethod
    def from_resolution(cls, resolution: RunFileResolution) -> IngestionRunFileRead:
        entry = resolution.entry
        match = resolution.match
        photo = match.photo if match is not None else None
        preview = PhotoRead.from_photo(photo) if photo is not None else None
        return cls(
            index=resolution.index,
            file=_as_str(entry.get("file")) or "",
            action=_as_str(entry.get("action")) or "",
            message=_as_str(entry.get("message")),
            captured_at=_as_str(entry.get("captured_at")),
            captured_at_source=_as_str(entry.get("captured_at_source")),
            qr_code=_as_str(entry.get("qr_code")),
            photo_id=_as_int(entry.get("photo_id")),
            product_id=_as_int(entry.get("product_id")),
            sort_index=_as_int(entry.get("sort_index")),
            status=_as_str(entry.get("status")),
            sha256=_as_str(entry.get("sha256")) or (photo.sha256 if photo is not None else None),
            matched_photo_id=photo.id if photo is not None else None,
            matched_thumbnail_url=preview.thumbnail_url if preview is not None else None,
            matched_image_url=preview.image_url if preview is not None else None,
            matched_product_id=match.product.id if match and match.product else None,
            matched_sku_code=match.sku_code if match is not None else None,
            matched_photo_status=photo.status.value if photo is not None else None,
            matched_product_status=(
                match.product.status.value if match and match.product else None
            ),
            matched_label=resolution.label,
            matched_slot=resolution.slot,
            source=match.source if match is not None else None,
            already_orphaned=bool(match.already_orphaned) if match is not None else False,
            can_allow_orphan=bool(match.can_allow_orphan) if match is not None else False,
            requires_archive_confirmation=(
                bool(match.requires_archive_confirmation) if match is not None else False
            ),
            reason=match.reason if match is not None else None,
        )


class IngestionRunFilesResponse(BaseModel):
    """One run's audit trail, duplicates resolved (``GET /api/v1/ingest/runs/{id}/files``)."""

    run_id: int
    items: list[IngestionRunFileRead] = Field(default_factory=list)


class AllowOrphanResponse(BaseModel):
    """Result of parking a duplicate in the orphan tray (``POST .../allow-orphan``)."""

    run_id: int
    file_index: int
    file: str
    photo: PhotoRead
    previous_photo_status: str
    previous_product_id: int | None = None
    previous_sku_code: str | None = None
    previous_product_status: str | None = None
    detached: bool
    already_orphaned: bool
    sourced_from: str
    product_photo_count: int
    product_unapproved: bool
    orphan_count: int

    @classmethod
    def from_result(cls, result: AllowOrphanResult) -> AllowOrphanResponse:
        return cls(
            run_id=result.run_id,
            file_index=result.file_index,
            file=result.file,
            photo=PhotoRead.from_photo(result.photo),
            previous_photo_status=result.previous_photo_status,
            previous_product_id=result.previous_product_id,
            previous_sku_code=result.previous_sku_code,
            previous_product_status=result.previous_product_status,
            detached=result.detached,
            already_orphaned=result.already_orphaned,
            sourced_from=result.sourced_from,
            product_photo_count=result.product_photo_count,
            product_unapproved=result.product_unapproved,
            orphan_count=result.orphan_count,
        )


class ScanRequest(BaseModel):
    """Payload for ``POST /api/v1/ingest/scan``."""

    dry_run: bool = Field(
        False, description="Plan the scan and report counters without writing anything"
    )


class ScanResponse(BaseModel):
    """Outcome of a manual scan (a dry run has ``run_id = null``)."""

    run_id: int | None = None
    trigger: IngestionTrigger
    status: IngestionStatus
    dry_run: bool
    started_at: UtcDatetime
    finished_at: UtcDatetime
    counts: IngestionCounts
    details: list[IngestionDetailItem] = Field(default_factory=list)

    @classmethod
    def from_result(cls, result: ScanResult) -> ScanResponse:
        return cls(
            run_id=result.run_id,
            trigger=result.trigger,
            status=result.status,
            dry_run=result.dry_run,
            started_at=result.started_at,
            finished_at=result.finished_at,
            counts=IngestionCounts.from_result(result),
            details=[IngestionDetailItem.model_validate(item) for item in result.details],
        )


class WatcherStatusRead(BaseModel):
    """Live state of the inbox watcher."""

    model_config = ConfigDict(from_attributes=True)

    running: bool
    inbox_dir: str
    debounce_seconds: float
    pending_events: int
    scanning: bool
    scans_completed: int
    started_at: UtcDatetime | None = None
    last_event_at: UtcDatetime | None = None
    last_scan_at: UtcDatetime | None = None
    last_error: str | None = None

    @classmethod
    def from_status(cls, status: WatcherStatus) -> WatcherStatusRead:
        return cls.model_validate(status)


class IngestStatusResponse(BaseModel):
    """Everything the ``/ingest`` page needs on first paint."""

    inbox_dir: str
    inbox_files: int
    scanning: bool
    orphan_count: int
    watcher: WatcherStatusRead
    latest_run: IngestionRunRead | None = None


class OrphanListResponse(BaseModel):
    """The orphan tray."""

    items: list[PhotoRead]
    total: int


class OrphanAssignRequest(BaseModel):
    """Attach one orphan photo to a product, by SKU code or by product id."""

    sku_code: str | None = Field(None, min_length=1, max_length=64)
    product_id: int | None = Field(None, ge=1)

    @model_validator(mode="after")
    def _require_target(self) -> OrphanAssignRequest:
        if not self.sku_code and self.product_id is None:
            raise ValueError("Provide either sku_code or product_id.")
        return self


class OrphanAssignResponse(BaseModel):
    """Result of a reassignment: the moved photo plus where it landed."""

    photo: PhotoRead
    product_id: int
    sku_code: str
    is_primary: bool
    product_created: bool


class OrphanBulkDeleteRequest(BaseModel):
    """Payload for ``POST /api/v1/ingest/orphans/bulk-delete``."""

    photo_ids: list[int] = Field(..., min_length=1, max_length=500)


class OrphanDeleteResponse(BaseModel):
    """Result of deleting one, some or all parked orphans."""

    deleted_ids: list[int]
    deleted_count: int
    remaining_count: int
