"""Ingestion endpoints — Module 2 (PLAN.md §3.3 / §4.3).

Everything here is local: the inbox folder, the processed archive and SQLite. No
Gemini, R2 or eBay call is made, so the photo pipeline works fully offline.

Errors keep the project envelope: a scan that collides with a running one is a ``409``,
an unknown photo or run is a ``404``.
"""

from __future__ import annotations

from fastapi import APIRouter, Query

from app.api.deps import DbSession, SettingsDep
from app.core.paths import get_data_paths
from app.db.enums import IngestionTrigger
from app.schemas.ingest import (
    AllowOrphanResponse,
    IngestionRunFileRead,
    IngestionRunFilesResponse,
    IngestionRunPage,
    IngestionRunRead,
    IngestStatusResponse,
    OrphanAssignRequest,
    OrphanAssignResponse,
    OrphanBulkDeleteRequest,
    OrphanDeleteResponse,
    OrphanListResponse,
    ScanRequest,
    ScanResponse,
    WatcherStatusRead,
)
from app.schemas.photo import PhotoRead
from app.services import ingest_service
from app.workers.watcher import get_watcher

router = APIRouter(prefix="/ingest", tags=["ingest"])


@router.post(
    "/scan",
    response_model=ScanResponse,
    summary="Scan the inbox now",
    responses={409: {"description": "Another ingestion scan is already running"}},
)
def scan(settings: SettingsDep, payload: ScanRequest | None = None) -> ScanResponse:
    """Ingest (or, with ``dry_run``, only plan) everything in ``data/inbox``."""
    result = ingest_service.scan_inbox(
        IngestionTrigger.MANUAL,
        dry_run=bool(payload and payload.dry_run),
        settings=settings,
    )
    return ScanResponse.from_result(result)


@router.get("/status", response_model=IngestStatusResponse, summary="Ingestion snapshot")
def status(db: DbSession, settings: SettingsDep) -> IngestStatusResponse:
    """Inbox depth, orphan backlog and the last run — everything the page needs."""
    paths = get_data_paths()
    latest = ingest_service.latest_run(db)
    return IngestStatusResponse(
        inbox_dir=str(paths.inbox),
        inbox_files=ingest_service.inbox_file_count(paths, settings),
        scanning=ingest_service.scan_is_running(),
        orphan_count=ingest_service.orphan_count(db),
        watcher=WatcherStatusRead.from_status(get_watcher(settings=settings).status()),
        latest_run=IngestionRunRead.model_validate(latest) if latest is not None else None,
    )


@router.post("/watcher/start", response_model=WatcherStatusRead, summary="Start the inbox watcher")
def start_watcher(settings: SettingsDep) -> WatcherStatusRead:
    """Begin watching ``data/inbox`` (idempotent)."""
    watcher = get_watcher(paths=get_data_paths(), settings=settings)
    watcher.start()
    return WatcherStatusRead.from_status(watcher.status())


@router.post("/watcher/stop", response_model=WatcherStatusRead, summary="Stop the inbox watcher")
def stop_watcher(settings: SettingsDep) -> WatcherStatusRead:
    """Stop watching; a pending debounce is discarded."""
    watcher = get_watcher(settings=settings)
    watcher.stop()
    return WatcherStatusRead.from_status(watcher.status())


@router.get("/runs", response_model=IngestionRunPage, summary="Ingestion run history")
def list_runs(
    db: DbSession,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
) -> IngestionRunPage:
    """Newest-first page of runs with their counters."""
    runs, total = ingest_service.list_runs(db, page=page, page_size=page_size)
    return IngestionRunPage(
        items=[IngestionRunRead.model_validate(run) for run in runs],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get("/runs/{run_id}", response_model=IngestionRunRead, summary="One ingestion run")
def get_run(run_id: int, db: DbSession) -> IngestionRunRead:
    """A single run, including its per-file audit trail."""
    return IngestionRunRead.model_validate(ingest_service.get_run(db, run_id))


@router.get(
    "/runs/{run_id}/files",
    response_model=IngestionRunFilesResponse,
    summary="A run's files with duplicate matches resolved",
    responses={404: {"description": "No such ingestion run"}},
)
def list_run_files(run_id: int, db: DbSession) -> IngestionRunFilesResponse:
    """Every audit entry of one run, with ``duplicate`` lines matched against ``photos`` live.

    Runs written before duplicates recorded their match store only the inbox filename, so this
    is what makes an old run actionable: each duplicate line comes back with the photo it
    collided with (id, thumbnail, SKU, photo/product status, slot) and either
    ``can_allow_orphan`` or the ``reason`` the action is unavailable.
    """
    resolutions = ingest_service.list_run_files(db, run_id)
    return IngestionRunFilesResponse(
        run_id=run_id,
        items=[IngestionRunFileRead.from_resolution(item) for item in resolutions],
    )


@router.post(
    "/runs/{run_id}/files/{file_index}/allow-orphan",
    response_model=AllowOrphanResponse,
    summary="Park a duplicate in the orphan tray",
    responses={
        404: {"description": "No such run or no such file entry"},
        409: {"description": "Not a duplicate, or its photo may not leave its product"},
    },
)
def allow_orphan(
    run_id: int,
    file_index: int,
    db: DbSession,
    confirm_archived: bool = Query(
        False, description="Required to detach a photo from an ARCHIVED product"
    ),
) -> AllowOrphanResponse:
    """Re-home the photo a skipped duplicate collided with into the orphan tray.

    The existing ``photos`` row is detached from its product, flipped to ``ORPHAN`` and its
    archive copy moved to ``processed/_unassigned`` (the SHA-256 stays, so re-drops still
    dedupe). Refused for a label shot, for a photo on a live listing (``409``) and — unless
    ``confirm_archived`` is set — for an ``ARCHIVED`` product. An orphan is a ``200`` no-op.
    """
    result = ingest_service.allow_duplicate_to_orphans(
        db, run_id, file_index, confirm_archived=confirm_archived
    )
    db.commit()
    return AllowOrphanResponse.from_result(result)

@router.get("/orphans", response_model=OrphanListResponse, summary="Photos awaiting a product")
def list_orphans(db: DbSession, limit: int = Query(100, ge=1, le=500)) -> OrphanListResponse:
    """Photos parked in ``processed/_unassigned`` (newest capture first)."""
    photos = ingest_service.list_orphans(db, limit=limit)
    return OrphanListResponse(
        items=[PhotoRead.from_photo(photo) for photo in photos],
        total=len(photos),
    )


@router.post(
    "/orphans/{photo_id}/assign",
    response_model=OrphanAssignResponse,
    summary="Attach an orphan photo to a product",
)
def assign_orphan(
    photo_id: int, payload: OrphanAssignRequest, db: DbSession
) -> OrphanAssignResponse:
    """Move the photo into ``processed/<SKU>/`` and give it a ``sort_index``.

    A ``GENERATED`` SKU is bound to a new ``DRAFT`` product on the fly; an unknown,
    ``VOID`` or already-assigned target is rejected.
    """
    result = ingest_service.assign_orphan_photo(
        db, photo_id, sku_code=payload.sku_code, product_id=payload.product_id
    )
    db.commit()
    return OrphanAssignResponse(
        photo=PhotoRead.from_photo(result.photo),
        product_id=result.product.id,
        sku_code=result.sku_code,
        is_primary=result.is_primary,
        product_created=result.product_created,
    )


def _delete_response(deletion: ingest_service.OrphanDeletion) -> OrphanDeleteResponse:
    deleted_ids = [entry.photo_id for entry in deletion.files]
    return OrphanDeleteResponse(
        deleted_ids=deleted_ids,
        deleted_count=len(deleted_ids),
        remaining_count=deletion.remaining_count,
    )


@router.delete(
    "/orphans/{photo_id}",
    response_model=OrphanDeleteResponse,
    summary="Delete one parked orphan",
    responses={
        404: {"description": "No such photo"},
        409: {"description": "The photo is not a parked orphan"},
    },
)
def delete_orphan(photo_id: int, db: DbSession) -> OrphanDeleteResponse:
    """Delete an orphan's row, then its archive copy, thumbnail and vision copy.

    Files are unlinked only after the commit succeeds. An attached photo, label shot or any
    row not in ``ORPHAN`` status is rejected with ``409`` and left untouched.
    """
    deletion = ingest_service.delete_orphan_photo(db, photo_id)
    db.commit()
    ingest_service.remove_deleted_orphan_files(deletion.files)
    return _delete_response(deletion)


@router.post(
    "/orphans/bulk-delete",
    response_model=OrphanDeleteResponse,
    summary="Delete selected orphans",
    responses={
        404: {"description": "One or more photo ids do not exist"},
        409: {"description": "One or more photos are not parked orphans; nothing was deleted"},
    },
)
def bulk_delete_orphans(payload: OrphanBulkDeleteRequest, db: DbSession) -> OrphanDeleteResponse:
    """Delete the selected orphans all-or-nothing, then tidy their files.

    One unknown id (``404``) or one non-orphan id (``409``) rejects the whole batch, so nothing
    is deleted and nothing is unlinked. Files go only after the commit succeeds.
    """
    deletion = ingest_service.delete_orphan_photos(db, payload.photo_ids)
    db.commit()
    ingest_service.remove_deleted_orphan_files(deletion.files)
    return _delete_response(deletion)


@router.delete(
    "/orphans",
    response_model=OrphanDeleteResponse,
    summary="Delete every parked orphan",
)
def clear_orphans(db: DbSession) -> OrphanDeleteResponse:
    """Delete every orphan in the tray (not just the visible page), then tidy their files.

    Uses the same strict orphan filter as the single-row guard, so attached photos and label
    shots are never touched. Files go only after the commit succeeds.
    """
    deletion = ingest_service.delete_all_orphans(db)
    db.commit()
    ingest_service.remove_deleted_orphan_files(deletion.files)
    return _delete_response(deletion)
