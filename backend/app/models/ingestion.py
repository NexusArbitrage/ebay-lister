"""Ingestion runs: one row per discovery pass of the inbox watcher."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base, utcnow
from app.db.enums import IngestionStatus, IngestionTrigger, enum_type


class IngestionRun(Base):
    """Bookkeeping for a watcher/manual pass over ``data/inbox``."""

    __tablename__ = "ingestion_runs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    trigger: Mapped[IngestionTrigger] = mapped_column(
        enum_type(IngestionTrigger, "ck_ingestion_runs_trigger"),
        nullable=False,
        default=IngestionTrigger.WATCH,
        server_default=IngestionTrigger.WATCH.value,
    )
    status: Mapped[IngestionStatus] = mapped_column(
        enum_type(IngestionStatus, "ck_ingestion_runs_status"),
        nullable=False,
        default=IngestionStatus.RUNNING,
        server_default=IngestionStatus.RUNNING.value,
    )
    started_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    files_seen: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    files_processed: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    #: Non-QR boundary photos attached to a product (``photos_linked`` in plan §3.3).
    photos_linked: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    photos_orphaned: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    duplicates_skipped: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    products_created: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    error_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    last_error: Mapped[str | None] = mapped_column(sa.Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)

    __table_args__ = (
        sa.CheckConstraint("error_count >= 0", name="ck_ingestion_runs_error_count_non_negative"),
        sa.Index("ix_ingestion_runs_started_at", "started_at"),
        sa.Index("ix_ingestion_runs_status", "status"),
    )
