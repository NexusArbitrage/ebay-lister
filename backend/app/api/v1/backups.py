"""Database backup endpoints (roadmap P2-11).

Two routes, both about the *private* R2 bucket that holds gzipped SQLite snapshots:

* ``GET /api/v1/backups/status`` — configuration, schedule and the last attempts. It is a
  0-call local read: the card's facts come from ``backup_runs`` and the environment, never
  from listing the bucket.
* ``POST /api/v1/backups/run`` — the **Back up now** button. Synchronous (the request waits
  for the upload), gated on ``r2_backup_configured`` **only**: setting
  ``R2_BACKUP_ENABLED=false`` pauses the automatic daily timer, not this button. A second
  concurrent call gets ``409 BACKUP_IN_PROGRESS``.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter

from app.api.deps import BackupStoreDep, DbSession, SettingsDep
from app.core.exceptions import ValidationAppError
from app.db.enums import BackupTrigger
from app.models.backup import BackupRun
from app.schemas.backups import BackupRunRead, BackupRunResponse, BackupStatusResponse
from app.services import backup_service

router = APIRouter(prefix="/backups", tags=["backups"])


@router.get(
    "/status",
    response_model=BackupStatusResponse,
    summary="Backup configuration, schedule and recent attempts",
)
def backup_status(db: DbSession, settings: SettingsDep) -> BackupStatusResponse:
    """Everything the Settings → Database Backups card shows (0 network calls)."""
    view = backup_service.overview(db, settings)
    return BackupStatusResponse(
        configured=view.configured,
        enabled=view.enabled,
        bucket=view.bucket,
        prefix=view.prefix,
        interval_hours=view.interval_hours,
        retention_days=view.retention_days,
        running=view.running,
        due_now=view.due_now,
        next_due_at=view.next_due_at,
        latest=BackupRunRead.model_validate(view.latest) if view.latest else None,
        last_success=BackupRunRead.model_validate(view.last_success) if view.last_success else None,
        recent=[BackupRunRead.model_validate(run) for run in view.recent],
    )


@router.post(
    "/run",
    response_model=BackupRunResponse,
    summary="Snapshot SQLite, upload it to the private R2 backup bucket and record the run",
    responses={
        409: {"description": "A backup is already running"},
        422: {"description": "R2 backups are not configured"},
        502: {"description": "The R2 upload failed"},
    },
)
async def run_backup_now(
    db: DbSession,
    settings: SettingsDep,
    store: BackupStoreDep,
) -> BackupRunResponse:
    """Run a manual backup now (works even when the automatic schedule is paused)."""
    if not settings.r2_backup_configured or store is None:
        raise ValidationAppError(
            "R2 backups are not configured: set R2_ACCOUNT_ID, R2_BACKUP_BUCKET, "
            "R2_ACCESS_KEY_ID and R2_SECRET_ACCESS_KEY.",
            code="BACKUP_NOT_CONFIGURED",
        )
    # The snapshot, gzip and upload are blocking I/O: run them on a worker thread so the
    # event loop keeps serving other requests (the status route, at least) meanwhile.
    result = await asyncio.to_thread(
        backup_service.run_backup,
        db,
        store=store,
        settings=settings,
        trigger=BackupTrigger.MANUAL,
    )
    db.expire_all()
    run = db.get(BackupRun, result.run_id)
    if run is None:  # pragma: no cover - the row was committed moments ago
        raise ValidationAppError(
            f"Backup run {result.run_id} was recorded but could not be read back.",
            code="BACKUP_RUN_MISSING",
        )
    return BackupRunResponse(
        run=BackupRunRead.model_validate(run),
        pruned=list(result.pruned),
    )


__all__ = ["router"]
