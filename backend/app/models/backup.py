"""Database backup audit trail: one row per attempt to snapshot SQLite into R2.

The row is written **before** the snapshot starts (``RUNNING``) and updated in a separate
short transaction once the upload has finished, so the Settings card can show a backup in
progress and a failed attempt keeps its error message for inspection.
"""

from __future__ import annotations

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, utcnow
from app.db.enums import BackupStatus, BackupTrigger, enum_type


class BackupRun(Base):
    """One snapshot → integrity check → gzip → R2 upload attempt."""

    __tablename__ = "backup_runs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    trigger: Mapped[BackupTrigger] = mapped_column(
        enum_type(BackupTrigger, "ck_backup_runs_trigger"),
        nullable=False,
        default=BackupTrigger.MANUAL,
        server_default=BackupTrigger.MANUAL.value,
    )
    status: Mapped[BackupStatus] = mapped_column(
        enum_type(BackupStatus, "ck_backup_runs_status"),
        nullable=False,
        default=BackupStatus.RUNNING,
        server_default=BackupStatus.RUNNING.value,
    )
    #: The private backup bucket the archive was written to (recorded for the restore CLI).
    bucket: Mapped[str] = mapped_column(
        sa.String(128), nullable=False, default="", server_default=""
    )
    #: Full key inside ``bucket``, e.g. ``db/ebay-lister-20261219-031500.sqlite3.gz``.
    object_key: Mapped[str | None] = mapped_column(sa.String(512))
    #: Uncompressed snapshot size in bytes.
    size_bytes: Mapped[int | None] = mapped_column(sa.Integer)
    #: Size of the uploaded gzip archive in bytes.
    compressed_bytes: Mapped[int | None] = mapped_column(sa.Integer)
    #: SHA-256 of the **compressed** archive (also stored as R2 object metadata).
    sha256: Mapped[str | None] = mapped_column(sa.String(64))
    #: How many tables the snapshot contained (``sqlite_master`` count).
    table_count: Mapped[int | None] = mapped_column(sa.Integer)
    #: Snapshot + integrity check + upload, in milliseconds.
    duration_ms: Mapped[int | None] = mapped_column(sa.Integer)
    error: Mapped[str | None] = mapped_column(sa.Text)
    started_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    __table_args__ = (
        sa.CheckConstraint(
            "size_bytes IS NULL OR size_bytes >= 0", name="ck_backup_runs_size_bytes_non_negative"
        ),
        sa.CheckConstraint(
            "compressed_bytes IS NULL OR compressed_bytes >= 0",
            name="ck_backup_runs_compressed_bytes_non_negative",
        ),
        sa.CheckConstraint(
            "duration_ms IS NULL OR duration_ms >= 0",
            name="ck_backup_runs_duration_ms_non_negative",
        ),
        sa.Index("ix_backup_runs_started_at", "started_at"),
        sa.Index("ix_backup_runs_status", "status"),
    )
