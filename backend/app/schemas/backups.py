"""Backup schemas (roadmap P2-11): the Settings card's status and run results."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

from app.db.enums import BackupStatus, BackupTrigger
from app.schemas.common import UtcDatetime


class BackupRunRead(BaseModel):
    """One ``backup_runs`` row as the Database Backups card renders it."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    trigger: BackupTrigger
    status: BackupStatus
    bucket: str
    object_key: str | None = None
    size_bytes: int | None = None
    compressed_bytes: int | None = None
    sha256: str | None = None
    table_count: int | None = None
    duration_ms: int | None = None
    error: str | None = None
    started_at: UtcDatetime
    finished_at: UtcDatetime | None = None


class BackupStatusResponse(BaseModel):
    """``GET /api/v1/backups/status`` — configuration, schedule and recent attempts."""

    configured: bool
    enabled: bool
    bucket: str
    prefix: str
    interval_hours: int
    retention_days: int
    running: bool
    due_now: bool
    next_due_at: UtcDatetime | None = None
    latest: BackupRunRead | None = None
    last_success: BackupRunRead | None = None
    recent: list[BackupRunRead] = Field(default_factory=list)


class BackupRunResponse(BaseModel):
    """``POST /api/v1/backups/run`` — the finished attempt and any pruned keys."""

    run: BackupRunRead
    pruned: list[str] = Field(default_factory=list)
