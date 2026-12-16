"""Publishing runs and their per-product items (the bulk-offer workflow)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, utcnow
from app.db.enums import (
    PublishItemStatus,
    PublishRunMode,
    PublishRunStatus,
    PublishStage,
    enum_type,
)

if TYPE_CHECKING:
    from app.models.product import Product


class PublishRun(Base):
    """One click of "Publish N items".

    ``estimated_ebay_calls`` vs ``actual_ebay_calls`` makes the call-efficiency
    invariant (``3 × ceil(N / chunk_size)``) observable at runtime.
    """

    __tablename__ = "publish_runs"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    mode: Mapped[PublishRunMode] = mapped_column(
        enum_type(PublishRunMode, "ck_publish_runs_mode"),
        nullable=False,
        default=PublishRunMode.DRY_RUN,
        server_default=PublishRunMode.DRY_RUN.value,
    )
    status: Mapped[PublishRunStatus] = mapped_column(
        enum_type(PublishRunStatus, "ck_publish_runs_status"),
        nullable=False,
        default=PublishRunStatus.PENDING,
        server_default=PublishRunStatus.PENDING.value,
    )

    #: Serialised product-id filter the run was created with (column name: ``filter``).
    request_filter: Mapped[dict[str, Any] | None] = mapped_column("filter", sa.JSON)
    requested_product_count: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    chunk_size: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=25, server_default=sa.text("25")
    )
    estimated_ebay_calls: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )
    actual_ebay_calls: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=0, server_default=sa.text("0")
    )

    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    error_summary: Mapped[str | None] = mapped_column(sa.Text)
    #: What the non-fatal Promoted Listings post-publish stage did: status, campaign id,
    #: promoted/failed counts and each SKU's reason. ``NULL`` when the run had no ad stage.
    ad_summary: Mapped[dict[str, Any] | None] = mapped_column(sa.JSON)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime, nullable=False, default=utcnow)

    items: Mapped[list[PublishItem]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )

    __table_args__ = (
        sa.CheckConstraint("chunk_size > 0", name="ck_publish_runs_chunk_size_positive"),
        sa.CheckConstraint(
            "requested_product_count >= 0", name="ck_publish_runs_requested_count_non_negative"
        ),
        sa.Index("ix_publish_runs_status", "status"),
        sa.Index("ix_publish_runs_created_at", "created_at"),
    )


class PublishItem(Base):
    """One product inside a publish run, tracked per eBay stage."""

    __tablename__ = "publish_items"

    id: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    run_id: Mapped[int] = mapped_column(
        sa.ForeignKey("publish_runs.id", ondelete="CASCADE"), nullable=False
    )
    product_id: Mapped[int] = mapped_column(
        sa.ForeignKey("products.id", ondelete="CASCADE"), nullable=False
    )
    stage: Mapped[PublishStage] = mapped_column(
        enum_type(PublishStage, "ck_publish_items_stage"),
        nullable=False,
        default=PublishStage.INVENTORY_ITEM,
        server_default=PublishStage.INVENTORY_ITEM.value,
    )
    status: Mapped[PublishItemStatus] = mapped_column(
        enum_type(PublishItemStatus, "ck_publish_items_status"),
        nullable=False,
        default=PublishItemStatus.PENDING,
        server_default=PublishItemStatus.PENDING.value,
    )
    ebay_http_status: Mapped[int | None] = mapped_column(sa.Integer)
    ebay_errors: Mapped[list[dict[str, Any]] | None] = mapped_column(sa.JSON)
    offer_id: Mapped[str | None] = mapped_column(sa.String(64))
    listing_id: Mapped[str | None] = mapped_column(sa.String(64))
    attempts: Mapped[int] = mapped_column(
        sa.Integer, nullable=False, default=1, server_default=sa.text("1")
    )
    started_at: Mapped[datetime | None] = mapped_column(sa.DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(sa.DateTime)

    run: Mapped[PublishRun] = relationship(back_populates="items")
    product: Mapped[Product] = relationship(back_populates="publish_items")

    __table_args__ = (
        sa.UniqueConstraint("run_id", "product_id", name="uq_publish_items_run_product"),
        sa.CheckConstraint("attempts >= 1", name="ck_publish_items_attempts_positive"),
        sa.Index("ix_publish_items_status", "status"),
    )
